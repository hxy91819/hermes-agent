"""ControlMaster listeners must fit even when profile scratch or XDG roots are long.

Related: #133436, salvage of #133444 (5d615ce). Tests only remove their own directories.
"""

import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from hermes_constants import socket_safe_tmpdir
from tools.environments import ssh as ssh_env
from tools.environments.base import EnvironmentConnectionError


@pytest.fixture
def short_root(monkeypatch):
    # tmp_path itself can be too long for a real AF_UNIX listener.
    with tempfile.TemporaryDirectory(prefix="hssh-", dir=socket_safe_tmpdir()) as root:
        root = Path(root)
        monkeypatch.setattr(ssh_env, "_CONTROL_FALLBACK_ROOT", root, raising=False)
        monkeypatch.delenv("HERMES_SSH_CONTROL_DIR", raising=False)
        monkeypatch.delenv("HERMES_SCRATCH_DIR", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        yield root


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("candidate", ["scratch", "xdg", "unicode"])
def test_long_root_falls_back_to_bindable_listener(monkeypatch, tmp_path, short_root, candidate):
    long_root = short_root / ("界" * 15) if candidate == "unicode" else tmp_path / ("x" * 100)
    long_root.mkdir()
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(long_root))
    if candidate == "xdg":
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(long_root))
    control_dir = ssh_env._open_control_dir()
    listener = control_dir / ("a" * 16 + ".sock." + "b" * 16)
    assert len(os.fsencode(listener)) <= 103
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(listener))
    assert stat.S_IMODE(control_dir.stat().st_mode) == 0o700


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("candidate", ["scratch", "xdg"])
def test_short_root_is_reused(monkeypatch, short_root, candidate):
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(short_root))
    if candidate == "xdg":
        xdg = short_root / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        expected = xdg / "hermes-ssh"
    else:
        expected = short_root / "hermes-ssh"
    assert ssh_env._open_control_dir() == expected
    assert ssh_env._open_control_dir() == expected


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("shape", ["symlink", "file", "foreign", "owned"])
def test_control_dir_ownership(monkeypatch, tmp_path, shape):
    target = tmp_path / "control"
    if shape == "symlink":
        real = tmp_path / "other"
        real.mkdir()
        target.symlink_to(real)
    elif shape == "file":
        target.write_text("placeholder")
    else:
        target.mkdir(mode=0o755)
        if shape == "foreign":
            monkeypatch.setattr(ssh_env.os, "geteuid", lambda: target.stat().st_uid + 1)
    if shape == "owned":
        assert ssh_env._ensure_owned_dir(target) == target
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
    else:
        with pytest.raises(OSError):
            ssh_env._ensure_owned_dir(target)


@pytest.mark.platforms("posix")
def test_unusable_roots_report_connection_error(monkeypatch, tmp_path):
    deep = tmp_path / ("x" * 100)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(deep))
    monkeypatch.setattr(ssh_env, "_CONTROL_FALLBACK_ROOT", deep)
    with pytest.raises(EnvironmentConnectionError, match="No usable SSH control-socket directory"):
        ssh_env._open_control_dir()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("deep", [False, True])
def test_real_ssh_with_short_and_long_temp_roots(monkeypatch, tmp_path, short_root, deep):
    host = os.getenv("HERMES_TEST_SSH_HOST")
    user = os.getenv("HERMES_TEST_SSH_USER")
    if not host or not user:
        pytest.skip("requires the disposable sshd from scripts/ci/start_test_sshd.sh")
    root = tmp_path / ("x" * 100) if deep else short_root
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(root))
    env = ssh_env.SSHEnvironment(
        host=host, user=user, port=int(os.getenv("HERMES_TEST_SSH_PORT", "22")),
        key_path=os.getenv("HERMES_TEST_SSH_KEY", ""), probe_only=True,
    )
    try:
        first = env._run_ssh("printf socket-ok", timeout=10)
        second = env._run_ssh("printf reused-ok", timeout=10)
        assert first.returncode == second.returncode == 0
        assert (first.stdout, second.stdout) == ("socket-ok", "reused-ok")
        assert env.control_socket.is_socket()
    finally:
        env.cleanup()
    assert not env.control_socket.exists()


@pytest.mark.platforms("posix")
def test_explicit_control_dir_env_wins_over_xdg_and_temp(monkeypatch, short_root):
    explicit = short_root / "ssh-ctrl"
    xdg = short_root / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(short_root))

    chosen = ssh_env._open_control_dir()
    assert chosen == explicit
    assert stat.S_IMODE(chosen.stat().st_mode) == 0o700


@pytest.mark.platforms("posix")
def test_scratch_tmpdir_is_skipped_in_favor_of_per_uid_fallback(monkeypatch, short_root):
    scratch = short_root / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HERMES_SCRATCH_DIR", str(scratch))
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(scratch))

    chosen = ssh_env._open_control_dir()
    assert chosen == short_root / f"hermes-ssh-{os.geteuid()}"
    assert not (scratch / "hermes-ssh").exists()


@pytest.mark.platforms("posix")
def test_explicit_control_dir_inside_scratch_is_rejected(monkeypatch, short_root):
    scratch = short_root / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HERMES_SCRATCH_DIR", str(scratch))
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(scratch / "ssh-ctrl"))
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(scratch))

    chosen = ssh_env._open_control_dir()
    assert chosen == short_root / f"hermes-ssh-{os.geteuid()}"


@pytest.mark.platforms("posix")
def test_removed_control_dir_is_recreated_before_ssh_and_scp(monkeypatch, short_root):
    import shutil
    import subprocess
    from unittest.mock import MagicMock

    explicit = short_root / "ctrl"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/root")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)

    env = ssh_env.SSHEnvironment(host="127.0.0.1", user="root", sync_files=False)
    assert env.control_dir == explicit and explicit.is_dir()

    # Simulate external deletion of the control directory while the env stays cached.
    shutil.rmtree(explicit)
    assert not explicit.exists()

    cmd = env._build_ssh_command()
    assert explicit.is_dir()
    assert stat.S_IMODE(explicit.stat().st_mode) == 0o700
    assert f"ControlPath={env.control_socket}" in cmd

    # If the original parent itself becomes unusable, fall back to a fresh control dir.
    shutil.rmtree(explicit)
    explicit.write_text("squatted")
    monkeypatch.delenv("HERMES_SSH_CONTROL_DIR", raising=False)
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(short_root / "missing-parent" / "nope"))
    env._build_ssh_command()
    assert env.control_dir == short_root / f"hermes-ssh-{os.geteuid()}"
    assert env.control_socket.parent == env.control_dir
    assert env.control_dir.is_dir()

    # Also verify _scp_upload ensures the directory exists after removal.
    shutil.rmtree(env.control_dir)
    monkeypatch.setattr(ssh_env, "run_capture", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    env._scp_upload("/tmp/a", "/root/a")
    assert env.control_dir.is_dir()


@pytest.mark.platforms("posix")
def test_xdg_runtime_dir_inside_scratch_is_skipped(monkeypatch, short_root):
    scratch = short_root / "scratch"
    nested = scratch / "run"
    nested.mkdir(parents=True)
    monkeypatch.delenv("HERMES_SSH_CONTROL_DIR", raising=False)
    monkeypatch.setenv("HERMES_SCRATCH_DIR", str(scratch))
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(scratch))
    monkeypatch.setattr(ssh_env, "_CONTROL_FALLBACK_ROOT", short_root)

    for xdg in (scratch, nested):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        chosen = ssh_env._open_control_dir()
        assert chosen == short_root / f"hermes-ssh-{os.geteuid()}"
        assert not (xdg / "hermes-ssh").exists()


@pytest.mark.platforms("posix")
def test_execute_self_heals_once_on_control_socket_bind_error_and_evicts_if_persistent(monkeypatch, short_root):
    import shutil
    from tools.environments.base import BaseEnvironment

    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/root")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)

    explicit = short_root / "ctrl-retry"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(host="127.0.0.1", user="root", sync_files=False)
    bind_err = (
        f"unix_listener: cannot bind to path {env.control_socket}.abc123: "
        "No such file or directory\r\n"
    )

    # Case 1: confirmed local bind failure (control_dir missing, master not alive) retries once and succeeds.
    shutil.rmtree(explicit)
    outcomes = iter([
        {"output": bind_err, "returncode": 255},
        {"output": "recovered-ok\n", "returncode": 0},
    ])
    reopen_calls = []
    monkeypatch.setattr(BaseEnvironment, "execute", lambda self, *a, **k: next(outcomes))
    orig_reopen = env._reopen_control_dir
    monkeypatch.setattr(env, "_reopen_control_dir", lambda: (reopen_calls.append(1), orig_reopen())[1])

    res = env.execute("echo recovered-ok")
    assert res == {"output": "recovered-ok\n", "returncode": 0}
    assert len(reopen_calls) == 1
    assert explicit.is_dir()

    # Case 2: persistent local bind failure raises EnvironmentConnectionError so callers evict the backend.
    monkeypatch.setattr(ssh_env, "_local_control_bind_is_broken", lambda _sock: True)
    monkeypatch.setattr(
        BaseEnvironment, "execute",
        lambda self, *a, **k: {
            "output": f"unix_listener: cannot bind to path {self.control_socket}.abc123: No such file or directory\r\n",
            "returncode": 255,
        },
    )
    with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
        env.execute("echo still-broken")

    # Recompute bind_err for env's current control_socket (reopen may have switched dirs above).
    bind_err = (
        f"unix_listener: cannot bind to path {env.control_socket}.abc123: "
        "No such file or directory\r\n"
    )

    # Case 3: master is alive when remote prints identical unix_listener text + exits 255 -> NO retry, NO eviction.
    monkeypatch.setattr(ssh_env, "_local_control_bind_is_broken", lambda _sock: False)
    monkeypatch.setattr(env, "_control_master_is_alive", lambda _sock: True)
    spoof_calls = []
    def _spoof_alive(self, *a, **k):
        spoof_calls.append(1)
        return {"output": bind_err, "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _spoof_alive)
    spoof_res = env.execute("echo fake-bind && exit 255")
    assert spoof_res["returncode"] == 255
    assert len(spoof_calls) == 1

    # Case 4: ambiguous (master not alive, matching ControlPath text, but local dir is bindable) -> NO retry, evict only.
    monkeypatch.setattr(env, "_control_master_is_alive", lambda _sock: False)
    ambiguous_calls = []
    def _ambiguous(self, *a, **k):
        ambiguous_calls.append(1)
        return {"output": bind_err, "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _ambiguous)
    with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
        env.execute("echo ambiguous")
    assert len(ambiguous_calls) == 1

    # Case 5: remote prints unix_listener for an unrelated socket path + exits 255 -> NO retry, NO eviction.
    other_calls = []
    def _other_sock(self, *a, **k):
        other_calls.append(1)
        return {"output": "unix_listener: cannot bind to path /other/host.sock.abc: No such file\n", "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _other_sock)
    other_res = env.execute("ssh nested")
    assert other_res["returncode"] == 255
    assert len(other_calls) == 1

    # Case 6: ordinary remote command exit 255 does NOT retry or raise.
    calls = []
    def _normal_255(self, *a, **k):
        calls.append(1)
        return {"output": "remote command exited 255\n", "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _normal_255)
    normal = env.execute("exit 255")
    assert normal["returncode"] == 255
    assert len(calls) == 1


@pytest.mark.platforms("posix")
def test_real_ssh_recovers_after_control_dir_deleted(monkeypatch, short_root):
    import shutil

    host = os.getenv("HERMES_TEST_SSH_HOST")
    user = os.getenv("HERMES_TEST_SSH_USER")
    if not host or not user:
        pytest.skip("requires the disposable sshd from scripts/ci/start_test_sshd.sh")
    explicit = short_root / "live-ctrl"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(
        host=host, user=user, port=int(os.getenv("HERMES_TEST_SSH_PORT", "22")),
        key_path=os.getenv("HERMES_TEST_SSH_KEY", ""), sync_files=False,
    )
    try:
        first = env.execute("printf first-ok")
        assert first["returncode"] == 0 and "first-ok" in first["output"]
        assert env.control_dir == explicit and explicit.is_dir()

        # Close active mux master and delete the entire control directory (simulating scratch prune).
        env.cleanup()
        shutil.rmtree(explicit, ignore_errors=True)
        assert not explicit.exists()

        # Reusing the SAME SSHEnvironment instance must self-heal and succeed.
        second = env.execute("printf healed-ok")
        assert second["returncode"] == 0 and "healed-ok" in second["output"]
        assert explicit.is_dir()
    finally:
        env.cleanup()


@pytest.mark.platforms("posix")
def test_real_ssh_remote_unix_listener_output_255_runs_once_without_eviction(monkeypatch, short_root):
    host = os.getenv("HERMES_TEST_SSH_HOST")
    user = os.getenv("HERMES_TEST_SSH_USER")
    if not host or not user:
        pytest.skip("requires the disposable sshd from scripts/ci/start_test_sshd.sh")
    explicit = short_root / "live-spoof"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(
        host=host, user=user, port=int(os.getenv("HERMES_TEST_SSH_PORT", "22")),
        key_path=os.getenv("HERMES_TEST_SSH_KEY", ""), sync_files=False,
    )
    marker = short_root / "write-counter.txt"
    try:
        # Remote write command prints the exact ControlPath bind diagnostic and exits 255.
        # It must execute exactly ONCE and must NOT raise EnvironmentConnectionError.
        cmd = (
            f"echo run >> {marker}; "
            f"echo 'unix_listener: cannot bind to path {env.control_socket}.deadbeef01234567: No such file or directory' >&2; "
            "exit 255"
        )
        res = env.execute(cmd)
        assert res["returncode"] == 255
        assert marker.read_text().splitlines() == ["run"]

        # Same check via _run_ssh: write side-effect executes once.
        marker2 = short_root / "run-ssh-counter.txt"
        raw = env._run_ssh(
            f"echo run >> {marker2}; "
            f"echo 'unix_listener: cannot bind to path {env.control_socket}.deadbeef01234567: No such file or directory' >&2; "
            "exit 255",
            timeout=10,
        )
        assert raw.returncode == 255
        assert marker2.read_text().splitlines() == ["run"]

        # Backend remains healthy afterward.
        follow_up = env.execute("printf still-healthy")
        assert follow_up["returncode"] == 0 and "still-healthy" in follow_up["output"]
    finally:
        env.cleanup()
