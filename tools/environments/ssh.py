"""SSH remote execution environment with ControlMaster connection persistence."""

import contextlib
import hashlib
import logging
import os
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable

from hermes_constants import (
    SCRATCH_DIR_MARKER_ENV, get_hermes_home, set_hermes_home_override, reset_hermes_home_override)
from tools.credential_files import ssh_profile_sync_base

from tools.environments.base import BaseEnvironment, EnvironmentConnectionError
from tools.environments.base_output import _popen_bash
from tools.environments.file_sync import (
    FileSyncManager, iter_sync_files, quoted_mkdir_command, quoted_rm_command, unique_parent_dirs)
from tools.environments.remote_common import (
    bash_argv, client_env_with, load_hermes_env_vars, prepend_unset, resolve_passthrough_env, run_capture)

logger = logging.getLogger(__name__)

# Windows OpenSSH has no Unix-socket ControlMaster: ControlPath/ControlMaster options
# fail the connection outright ('getsockname failed: Not a socket'). Skip multiplexing there.
# Skip multiplexing there; each command pays a fresh connection but the backend works. See #73927.
_SSH_MULTIPLEX = os.name != "nt"

# 103 usable bytes on macOS, less /<16 hex>.sock and OpenSSH's .<16 random> listener suffix.
_CONTROL_DIR_MAX_BYTES = 103 - 22 - 17
_CONTROL_DIR_ENV = "HERMES_SSH_CONTROL_DIR"
_CONTROL_FALLBACK_ROOT = Path("/tmp")  # no-tmp: ok — short per-uid AF_UNIX fallback
_SSH_CONTROL_BIND_ERROR = "unix_listener: cannot bind to path"

# Module-level binding: tests patch ``ssh._load_hermes_env_vars`` to fake the .env file.
_load_hermes_env_vars = load_hermes_env_vars


def _ensure_ssh_available() -> None:
    """Fail fast with a clear error when the SSH client is unavailable."""
    for tool in ("ssh", "scp"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool.upper()} is not installed or not in PATH. "
                               "Install OpenSSH client: apt install openssh-client")


def _sync_error(reason: str, subject: str, what: str = "the SSH connection") -> EnvironmentConnectionError:
    return EnvironmentConnectionError(
        reason, retry_hint=f"{subject} failed — verify {what} is healthy, then retry.")


def _ensure_owned_dir(path: Path) -> Path:
    """Create *path* 0700, or adopt an existing one only if it is a real directory owned by
    this uid — fail closed.

    ``lstat`` never dereferences, so a symlink planted at the predictable name is refused
    instead of adopted or written through (#80284, #127862)."""
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    euid = os.geteuid()  # windows-footgun: ok — called only by the POSIX ControlMaster path
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid:
        raise PermissionError(
            f"{path} exists but is not a directory owned by uid {euid}"
        )
    # A reused directory must be private before a master can listen there.
    os.chmod(path, 0o700)
    return path


def _is_scratch_dir(path: Path) -> bool:
    """True when *path* sits inside Hermes' auto-pruned cache/scratch directory."""
    roots: list[Path] = []
    marker = os.environ.get(SCRATCH_DIR_MARKER_ENV, "").strip()
    if marker:
        roots.append(Path(marker))
    with contextlib.suppress(RuntimeError, OSError):
        roots.append(get_hermes_home() / "cache" / "scratch")
    if not roots:
        return False
    try:
        resolved = path.resolve()
    except OSError:
        resolved = None
    norm_path = os.path.normpath(os.fspath(path))
    for root in roots:
        if resolved is not None:
            try:
                resolved_root = root.resolve()
                if resolved == resolved_root or resolved_root in resolved.parents:
                    return True
                continue
            except OSError:
                pass
        norm_root = os.path.normpath(os.fspath(root))
        if norm_path == norm_root or norm_path.startswith(norm_root + os.sep):
            return True
    return False


def _is_control_socket_bind_error(
    returncode: int | None,
    output: str | None,
    socket_path: Path | None = None,
) -> bool:
    """True when OpenSSH exited 255 with a ControlMaster unix_listener bind diagnostic."""
    if returncode != 255 or not output:
        return False
    target = os.fspath(socket_path) if socket_path is not None else None
    for line in output.splitlines():
        if _SSH_CONTROL_BIND_ERROR not in line:
            continue
        if target is None or target in line:
            return True
    return False


def _local_control_bind_is_broken(socket_path: Path) -> bool:
    """Return True only when local OS checks prove OpenSSH could not bind *socket_path*.

    Called only on the rare ``returncode == 255`` + ``unix_listener`` path when the
    ControlMaster is not alive, so we never re-run a remote command unless local binding
    is provably broken (missing/unwritable/symlinked dir, path budget, or failed bind).
    """
    control_dir = socket_path.parent
    try:
        st = control_dir.lstat()
    except OSError:
        return True
    euid = os.geteuid()  # windows-footgun: ok — POSIX only (_SSH_MULTIPLEX)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid or (st.st_mode & 0o077):
        return True
    if len(os.fsencode(control_dir)) > _CONTROL_DIR_MAX_BYTES:
        return True
    try:
        sock_st = socket_path.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return True
    else:
        if not stat.S_ISSOCK(sock_st.st_mode):
            return True
    probe = Path(f"{socket_path}.{os.urandom(8).hex()}")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(os.fspath(probe))
    except OSError:
        return True
    finally:
        sock.close()
        with contextlib.suppress(OSError):
            probe.unlink()
    return False


def _open_control_dir(*, exclude: Iterable[Path] = ()) -> Path:
    """Short, per-user directory for ControlMaster sockets (#133436).

    A named profile re-homes the scratch TMPDIR to ``~/.hermes/profiles/<name>/cache/scratch``,
    which both blows the AF_UNIX ``sun_path`` cap (108 bytes Linux / 104 macOS) once
    ``hermes-ssh/`` + the 16-hex socket name + OpenSSH's 17-byte ControlMaster suffix are
    appended AND is periodically pruned after 24h idle. Prefer an explicit
    ``HERMES_SSH_CONTROL_DIR``, then a non-scratch ``XDG_RUNTIME_DIR``, then a non-scratch
    ``TMPDIR``, then a per-uid /tmp directory. Every candidate must fit the complete listener
    path in bytes and be owned by this uid. Never adopt a shared /tmp/hermes-ssh directory
    another uid could pre-create."""
    # No ControlMaster/AF_UNIX on Windows; %TEMP% is already per-user.
    if os.name == "nt":
        control_dir = Path(tempfile.gettempdir()) / "hermes-ssh"
        control_dir.mkdir(parents=True, exist_ok=True)
        return control_dir
    euid = os.geteuid()  # windows-footgun: ok — Windows returns above
    excluded = {os.path.normpath(os.fspath(p)) for p in exclude}
    candidates: list[Path] = []
    explicit = os.environ.get(_CONTROL_DIR_ENV, "").strip()
    if explicit:
        explicit_path = Path(explicit)
        if explicit_path.is_absolute() and not _is_scratch_dir(explicit_path):
            candidates.append(explicit_path)
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        xdg_path = Path(xdg)
        if xdg_path.is_absolute() and not _is_scratch_dir(xdg_path):
            candidates.append(xdg_path / "hermes-ssh")
    temp_root = Path(tempfile.gettempdir())
    if not _is_scratch_dir(temp_root):
        candidates.append(temp_root / "hermes-ssh")
    candidates.append(_CONTROL_FALLBACK_ROOT / f"hermes-ssh-{euid}")

    failure: OSError | None = None
    for control_dir in candidates:
        if os.path.normpath(os.fspath(control_dir)) in excluded:
            continue
        if not control_dir.is_absolute() or len(os.fsencode(control_dir)) > _CONTROL_DIR_MAX_BYTES:
            continue
        try:
            return _ensure_owned_dir(control_dir)
        except OSError as exc:
            failure = exc
    raise EnvironmentConnectionError(
        f"No usable SSH control-socket directory: {failure or 'all paths exceed the socket limit'}",
        retry_hint="Provide a short, writable HERMES_SSH_CONTROL_DIR, XDG_RUNTIME_DIR, or temporary directory, then retry.",
    ) from failure


class SSHEnvironment(BaseEnvironment):
    """Run commands on a remote machine over SSH.

    Spawn-per-call: every execute() spawns a fresh ``ssh ... bash -c`` process.
    Session snapshot preserves exported env vars across calls (unless
    ``persistent=False``); CWD persists via in-band
    stdout markers. Uses SSH ControlMaster for connection reuse.
    """

    # Passthrough values are re-forwarded on every command (see _run_bash), so like docker/local
    # they stay out of the remote snapshot under multiplex.
    _profile_scoped_passthrough = True
    _passwordless_sudo_probe_supported = True

    def __init__(self, host: str, user: str, cwd: str = "~",
                 timeout: int = 60, port: int = 22, key_path: str = "",
                 probe_only: bool = False, sync_files: bool = True, persistent: bool = True):
        super().__init__(cwd=cwd, timeout=timeout, persist_env=persistent)
        self.host, self.user, self.port, self.key_path = host, user, port, key_path
        self.control_dir = _open_control_dir()
        # Short, deterministic socket name: the path must stay under macOS's 104-byte sun_path
        # limit (raw user@host:port + SSH's 16-byte suffix under a deep $TMPDIR exceeds it), and
        # stability across reconnects keeps ControlMaster reuse working. A probe gets its own
        # per-instance socket so its cleanup() can never close the agent's shared master.
        socket_key = f"{user}@{host}:{port}"
        if probe_only:
            socket_key = f"{socket_key}:probe:{self._session_id}"
        _socket_id = hashlib.sha256(socket_key.encode()).hexdigest()[:16]
        self._socket_id = _socket_id
        self.control_socket = self.control_dir / f"{_socket_id}.sock"
        _ensure_ssh_available()
        self._establish_connection()
        if probe_only:
            self._sync_manager = None
            return
        self._remote_home_detected = False
        self._remote_home = self._detect_remote_home()
        self._hermes_home = get_hermes_home()
        self._sync_base = ssh_profile_sync_base(self._remote_home, self._hermes_home)
        self._sync_manager = None
        if sync_files:
            self._ensure_remote_dirs()
            self._sync_manager = FileSyncManager(
                get_files_fn=self._profile_sync_files,
                upload_fn=self._scp_upload, delete_fn=self._ssh_delete,
                bulk_upload_fn=self._ssh_bulk_upload, bulk_download_fn=self._ssh_bulk_download,
                upload_only_roots=tuple(f"{self._sync_base}/{name}" for name in
                                        ("skills", "external_skills", "project_skills")))
            self._sync_manager.sync(force=True)
        self.init_session()

    def _control_socket_for(self, send_env: tuple[str, ...]) -> Path:
        """One ControlMaster per SendEnv name-set, beside the plain target socket: a mux master only
        relays the env names it was itself started with and silently drops the rest, so a passthrough
        command must ride a master that knows its names. scp/sync/probes keep the plain socket."""
        plain = Path(self.control_socket)
        if not send_env:
            return plain
        # <target-id[:8]><names-hash[:8]>.sock: same length as the plain socket (macOS's 104-byte
        # sun_path cap) and prefix-globbable so cleanup() finds every sibling without extra state.
        digest = hashlib.sha256(" ".join(send_env).encode()).hexdigest()[:8]
        return plain.with_name(f"{plain.stem[:8]}{digest}.sock")

    def _control_sockets(self) -> list[Path]:
        """The plain socket plus every SendEnv-set sibling (shared 8-char target prefix)."""
        plain = Path(self.control_socket)
        siblings = sorted(plain.parent.glob(f"{plain.stem[:8]}*.sock")) if plain.parent.is_dir() else []
        return [plain, *(s for s in siblings if s != plain)]

    def _target_flags(self, port_flag: str) -> list:
        """Port/key flags shared by ssh (``-p``) and scp (``-P``)."""
        flags = [port_flag, str(self.port)] if self.port != 22 else []
        return flags + (["-i", self.key_path] if self.key_path else [])

    def _set_control_dir(self, control_dir: Path) -> Path:
        self.control_dir = control_dir
        socket_id = getattr(self, "_socket_id", None) or Path(self.control_socket).stem
        self.control_socket = control_dir / f"{socket_id}.sock"
        return control_dir

    def _ensure_control_dir(self) -> Path:
        """Ensure the ControlMaster socket directory exists before spawning ssh/scp."""
        if not _SSH_MULTIPLEX:
            return self.control_dir
        try:
            return _ensure_owned_dir(self.control_dir)
        except OSError:
            return self._set_control_dir(_open_control_dir())

    def _reopen_control_dir(self) -> Path:
        """Recreate or switch the ControlMaster directory after a listener bind failure."""
        if not _SSH_MULTIPLEX:
            return self.control_dir
        current = Path(self.control_dir)
        existed = current.exists()
        if not existed and not _is_scratch_dir(current):
            with contextlib.suppress(OSError):
                return _ensure_owned_dir(current)
        with contextlib.suppress(EnvironmentConnectionError):
            return self._set_control_dir(_open_control_dir(exclude=(current,) if existed else ()))
        return self._ensure_control_dir()

    def _control_master_is_alive(self, socket_path: Path) -> bool:
        """Return True when the ControlMaster at *socket_path* responds to ``ssh -O check``."""
        if not _SSH_MULTIPLEX:
            return False
        try:
            st = socket_path.lstat()
        except OSError:
            return False
        if not stat.S_ISSOCK(st.st_mode):
            return False
        cmd = ["ssh", "-o", f"ControlPath={socket_path}", "-O", "check"]
        cmd.extend(self._target_flags("-p"))
        cmd.append(f"{self.user}@{self.host}")
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=5, stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return res.returncode == 0

    def _classify_control_bind_failure(
        self,
        socket_path: Path,
        returncode: int | None,
        output: str | None,
    ) -> str:
        """Classify a potential ControlMaster bind error as ``none``, ``retry``, or ``evict``.

        - ``none``: not a bind error for our ControlPath, OR our ControlMaster is alive (so the
          remote command itself exited 255 and printed matching text — never retry or evict).
        - ``retry``: our ControlMaster is not alive AND local OS checks prove binding
          *socket_path* fails right now (remote command could not have started).
        - ``evict``: our ControlMaster is not alive and output matched our ControlPath bind
          error, but local binding looks healthy — remote command may have run, so do NOT retry.
        """
        if not (_SSH_MULTIPLEX and _is_control_socket_bind_error(returncode, output, socket_path)):
            return "none"
        if self._control_master_is_alive(socket_path):
            return "none"
        if _local_control_bind_is_broken(socket_path):
            return "retry"
        return "evict"

    def _build_ssh_command(self, extra_args: list | None = None, send_env: Iterable[str] = ()) -> list:
        send_env = tuple(sorted(send_env))
        cmd = ["ssh"]
        if _SSH_MULTIPLEX:
            self._ensure_control_dir()
            socket_path = self._control_socket_for(send_env)
            self._last_control_socket = socket_path
            cmd.extend(["-o", f"ControlPath={socket_path}",
                        "-o", "ControlMaster=auto", "-o", "ControlPersist=300"])
        cmd.extend(["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"])
        # Names only; values ride the ssh client's own environment (never the remote command text).
        cmd.extend(arg for name in send_env for arg in ("-o", f"SendEnv={name}"))
        cmd.extend(self._target_flags("-p"))
        cmd.extend(extra_args or [])
        cmd.append(f"{self.user}@{self.host}")
        return cmd

    def _run_ssh(self, remote_cmd: str, timeout: float) -> subprocess.CompletedProcess:
        """Run one remote shell command over the multiplexed connection, capturing output."""
        self._last_control_socket = None
        result = run_capture(self._build_ssh_command() + [remote_cmd], timeout=timeout)
        socket_path = self._last_control_socket or self.control_socket
        if self._classify_control_bind_failure(socket_path, result.returncode, result.stderr) == "retry":
            logger.warning("SSH control socket bind failed for %s; reopening control dir and retrying once",
                           self.control_dir)
            self._reopen_control_dir()
            result = run_capture(self._build_ssh_command() + [remote_cmd], timeout=timeout)
        return result

    def _run_ssh_checked(self, remote_cmd: str, timeout: float, reason: str, subject: str) -> None:
        result = self._run_ssh(remote_cmd, timeout=timeout)
        if result.returncode != 0:
            raise _sync_error(f"{reason}: {result.stderr.strip()}", subject)

    def _establish_connection(self):
        try:
            result = self._run_ssh("echo 'SSH connection established'", timeout=15)
        except subprocess.TimeoutExpired:
            raise EnvironmentConnectionError(
                f"SSH connection to {self.user}@{self.host} timed out",
                retry_hint=(f"Check that {self.host} is up and reachable on port {self.port} "
                            "and that sshd is running, then retry."))
        if result.returncode != 0:
            error_msg = result.stderr.strip() or result.stdout.strip()
            raise EnvironmentConnectionError(
                f"SSH connection failed: {error_msg}",
                retry_hint=(f"Check that {self.host} is up, sshd is running on port {self.port}, and "
                            f"{self.user} can log in with the configured key, then retry — "
                            "the connection is re-established automatically."))

    def _detect_remote_home(self) -> str:
        """Detect the remote user's home directory."""
        with contextlib.suppress(Exception):
            result = self._run_ssh("echo $HOME", timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                logger.debug("SSH: remote home = %s", result.stdout.strip())
                self._remote_home_detected = True
                return result.stdout.strip()
        return "/root" if self.user == "root" else f"/home/{self.user}"

    def agent_visible_cache_base(self) -> str:
        return self._sync_base

    def _additional_profile_scoped_passthrough_names(self) -> Iterable[str]:
        return ("HERMES_HOME",)

    def _profile_sync_files(self) -> list[tuple[str, str]]:
        # Eviction/cleanup may run after the caller's profile context has ended.
        token = set_hermes_home_override(self._hermes_home)
        try:
            return iter_sync_files(self._sync_base)
        finally:
            reset_hermes_home_override(token)

    def _ensure_remote_dirs(self) -> None:
        """Create base ~/.hermes directory tree on remote in one SSH call."""
        base = self._sync_base
        self._run_ssh(quoted_mkdir_command([base, f"{base}/skills", f"{base}/credentials", f"{base}/cache"]),
                      timeout=10)

    def _scp_upload(self, host_path: str, remote_path: str) -> None:
        """Upload a single file via scp over ControlMaster."""
        self._run_ssh(f"mkdir -p {shlex.quote(str(Path(remote_path).parent))}", timeout=10)
        if _SSH_MULTIPLEX:
            self._ensure_control_dir()
        scp_cmd = ["scp"] + (["-o", f"ControlPath={self.control_socket}"] if _SSH_MULTIPLEX else [])
        scp_cmd += self._target_flags("-P") + [host_path, f"{self.user}@{self.host}:{remote_path}"]
        result = run_capture(scp_cmd, timeout=30)
        if result.returncode != 0:
            raise _sync_error(f"scp failed: {result.stderr.strip()}", f"File sync to {self.user}@{self.host}")

    def _ssh_bulk_upload(self, files: list[tuple[str, str]]) -> None:
        """Upload many files in one tar-over-SSH stream: local ``tar c`` piped through one SSH
        connection to remote ``tar x``, after a single batched ``mkdir -p``."""
        if not files:
            return
        base = self._sync_base
        parents = unique_parent_dirs(files)
        if parents:
            self._run_ssh_checked(quoted_mkdir_command(parents), 30, "remote mkdir failed",
                                  f"Remote directory setup on {self.host}")

        # Symlink staging avoids fragile GNU tar --transform rules. On Windows
        # without Developer Mode symlink creation raises OSError winerror 1314;
        # only that case falls back to a plain copy, other OSErrors re-raise.
        with tempfile.TemporaryDirectory(prefix="hermes-ssh-bulk-") as staging:
            for host_path, remote_path in files:
                try:
                    rel_remote = os.path.relpath(remote_path, base)
                except ValueError as exc:
                    raise RuntimeError(f"remote path {remote_path!r} is not under sync base {base!r}") from exc
                if rel_remote == "." or rel_remote.startswith("../"):
                    raise RuntimeError(f"remote path {remote_path!r} escapes sync base {base!r}")
                staged = os.path.join(staging, rel_remote)
                os.makedirs(os.path.dirname(staged), exist_ok=True)
                try:
                    os.symlink(os.path.abspath(host_path), staged)
                except OSError as e:
                    if getattr(e, "winerror", None) != 1314:
                        raise
                    shutil.copy2(host_path, staged)

            # --no-overwrite-dir keeps tar from stamping the staging dir's mode onto
            # existing dirs (e.g. /home/<user>); a umask-002 0775 home breaks sshd StrictModes.
            ssh_cmd = self._build_ssh_command() + [f"tar xf - --no-overwrite-dir -C {shlex.quote(base)}"]
            tar_proc = subprocess.Popen(["tar", "-chf", "-", "-C", staging, "."], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                ssh_proc = subprocess.Popen(ssh_cmd, stdin=tar_proc.stdout,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception:
                tar_proc.kill()
                tar_proc.wait()
                raise
            tar_proc.stdout.close()  # let tar_proc receive SIGPIPE if ssh_proc exits early
            try:
                _, ssh_stderr = ssh_proc.communicate(timeout=120)
                # communicate() (not wait()) drains stderr so tar can't deadlock on >PIPE_BUF errors.
                if tar_proc.poll() is None:
                    _, tar_stderr_raw = tar_proc.communicate(timeout=10)
                else:
                    tar_stderr_raw = tar_proc.stderr.read() if tar_proc.stderr else b""
            except subprocess.TimeoutExpired:
                for proc in (tar_proc, ssh_proc):
                    proc.kill()
                for proc in (tar_proc, ssh_proc):
                    proc.wait()  # kill both first, then reap: never wait on one while the other blocks
                raise EnvironmentConnectionError(
                    "SSH bulk upload timed out",
                    retry_hint=f"Bulk file sync to {self.host} timed out — check the connection and retry.")
            if tar_proc.returncode != 0:
                raise RuntimeError(f"tar create failed (rc={tar_proc.returncode}): "
                                   f"{tar_stderr_raw.decode(errors='replace').strip()}")
            if ssh_proc.returncode != 0:
                raise _sync_error(f"tar extract over SSH failed (rc={ssh_proc.returncode}): "
                                  f"{ssh_stderr.decode(errors='replace').strip()}",
                                  f"File sync over SSH to {self.host}", what="the connection")
        logger.debug("SSH: bulk-uploaded %d file(s) via tar pipe", len(files))

    def _ssh_bulk_download(self, dest: Path) -> None:
        """Download remote .hermes/ as a tar archive."""
        # Tar from / with the full path so archive entries keep absolute paths
        # (home/user/.hermes/skills/f.py), matching _pushed_hashes keys.
        rel_base = self._sync_base.lstrip("/")
        # Live sockets inside .hermes (gateway.sock and friends) cannot be archived: tar prints
        # "socket ignored" and some builds exit 2, which failed every sync-back and left a
        # multi-GB temp tar behind on each retry. Exclude them up front.
        ssh_cmd = self._build_ssh_command() + [
            f"tar cf - --exclude='*.sock' -C / {shlex.quote(rel_base)}"]
        with open(dest, "wb") as f:
            result = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.PIPE, timeout=120, check=False)
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            # A socket not named *.sock is the only rc=2 we knowingly accept, and only when
            # nothing else was reported — anchored to the diagnostic suffix so a filename merely
            # containing "socket ignored" cannot sneak through. Every other status still fails.
            diagnostic_lines = [line for line in stderr.splitlines() if line.strip()]
            tolerated = result.returncode == 2 and bool(diagnostic_lines) and all(
                line.endswith(": socket ignored") for line in diagnostic_lines)
            if not tolerated:
                raise _sync_error(f"SSH bulk download failed: {stderr}",
                                  f"File sync from {self.host}")

    def _ssh_delete(self, remote_paths: list[str]) -> None:
        self._run_ssh_checked(quoted_rm_command(remote_paths), 10, "remote rm failed",
                              f"Remote file cleanup on {self.host}")

    def _before_execute(self) -> None:
        if self._sync_manager is not None:
            self._sync_manager.sync()  # rate-limited internally

    def execute(self, command: str, cwd: str = "", **kwargs) -> dict:
        self._last_control_socket = None
        result = super().execute(command, cwd=cwd, **kwargs)
        socket_path = self._last_control_socket or self.control_socket
        action = self._classify_control_bind_failure(
            socket_path, result.get("returncode"), result.get("output"),
        )
        if action == "none":
            return result
        if action == "evict":
            detail = (result.get("output") or "").strip()
            raise EnvironmentConnectionError(
                f"SSH control socket bind failed: {detail}",
                retry_hint="SSH control socket state is ambiguous; evicting backend without re-running the command.",
            )
        logger.warning("SSH control socket bind failed for %s; reopening control dir and retrying once",
                       self.control_dir)
        self._reopen_control_dir()
        self._last_control_socket = None
        retry = super().execute(command, cwd=cwd, **kwargs)
        retry_socket = self._last_control_socket or self.control_socket
        if self._classify_control_bind_failure(retry_socket, retry.get("returncode"), retry.get("output")) != "none":
            detail = (retry.get("output") or "").strip()
            raise EnvironmentConnectionError(
                f"SSH control socket bind failed: {detail}",
                retry_hint="SSH control socket directory could not be bound; the stale backend will be evicted — retry the command.",
            )
        return retry

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                  stdin_data: str | None = None) -> subprocess.Popen:
        """Forward the passthrough allowlist (skill ``required_environment_variables`` +
        ``terminal.env_passthrough``) the way docker does: ``SendEnv`` carries the names, the ssh
        client's env carries the values, so secrets never enter the remote ``bash -c`` argv. The
        remote sshd must ``AcceptEnv`` them (#14091). Profile-scoped names missing from the active
        scope are unset remotely so a shared host cannot serve another profile's value."""
        values, unset_names = resolve_passthrough_env(hermes_env_loader=_load_hermes_env_vars)
        if hasattr(self, "_sync_base"):
            cmd_string = f"export HERMES_HOME={shlex.quote(self._sync_base)}; " + cmd_string
        cmd = self._build_ssh_command(send_env=values) + bash_argv(shlex.quote(prepend_unset(cmd_string, unset_names)), login)
        client_env = client_env_with(values)
        return _popen_bash(cmd, stdin_data, env=client_env) if client_env is not None else _popen_bash(cmd, stdin_data)

    def cleanup(self):
        if self._sync_manager:
            logger.info("SSH: syncing files from sandbox...")
            self._sync_manager.sync_back(hermes_home=self._hermes_home)
        for socket in self._control_sockets():
            if not socket.exists():
                continue
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                cmd = ["ssh", "-o", f"ControlPath={socket}", "-O", "exit", f"{self.user}@{self.host}"]
                subprocess.run(cmd, capture_output=True, timeout=5, stdin=subprocess.DEVNULL, check=False)
            with contextlib.suppress(OSError):
                socket.unlink()
