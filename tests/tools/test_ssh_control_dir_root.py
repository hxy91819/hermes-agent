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
def test_execute_and_run_ssh_rebuild_and_evict_without_replay_on_bind_error(monkeypatch, short_root):
    import shutil
    import subprocess
    from tools.environments.base import BaseEnvironment

    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/root")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)

    explicit = short_root / "ctrl-evict"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(host="127.0.0.1", user="root", sync_files=False)
    bind_err = (
        f"unix_listener: cannot bind to path {env.control_socket}.abc123: "
        "No such file or directory\r\n"
    )

    # Case 1: dead master + control dir disappears mid-call -> NO replay (runs ONCE), rebuilds dir, raises EnvironmentConnectionError.
    exec_calls = []
    def _fail_once(self, *a, **k):
        exec_calls.append(1)
        shutil.rmtree(explicit, ignore_errors=True)
        return {"output": bind_err, "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _fail_once)
    with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
        env.execute("echo write-once")
    assert len(exec_calls) == 1
    assert env.control_dir == explicit and explicit.is_dir()

    # Next call succeeds after control dir was rebuilt.
    monkeypatch.setattr(BaseEnvironment, "execute", lambda self, *a, **k: {"output": "next-ok\n", "returncode": 0})
    assert env.execute("echo next-ok") == {"output": "next-ok\n", "returncode": 0}

    # Case 2: _run_ssh behaves consistently (NO replay, rebuilds dir, raises EnvironmentConnectionError).
    run_calls = []
    def _fake_run_capture(cmd, timeout=10):
        run_calls.append(cmd)
        shutil.rmtree(explicit, ignore_errors=True)
        return subprocess.CompletedProcess(cmd, 255, stdout="", stderr=bind_err)
    monkeypatch.setattr(ssh_env, "run_capture", _fake_run_capture)
    with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
        env._run_ssh("echo probe", timeout=5)
    assert len(run_calls) == 1
    assert env.control_dir == explicit and explicit.is_dir()

    # Case 3: live ControlMaster + identical unix_listener text + exit 255 -> NO replay, NO eviction.
    monkeypatch.setattr(env, "_control_master_is_alive", lambda _sock: True)
    spoof_calls = []
    def _spoof_alive(self, *a, **k):
        spoof_calls.append(1)
        return {"output": bind_err, "returncode": 255}
    monkeypatch.setattr(BaseEnvironment, "execute", _spoof_alive)
    spoof_res = env.execute("echo fake-bind && exit 255")
    assert spoof_res["returncode"] == 255
    assert len(spoof_calls) == 1

    # Case 4: prefix collision / nested path / unrelated path / text elsewhere on line do NOT match.
    monkeypatch.setattr(env, "_control_master_is_alive", lambda _sock: False)
    for fake_out in (
        f"unix_listener: cannot bind to path {env.control_socket}2.abc: No such file\n",
        f"unix_listener: cannot bind to path {env.control_socket}.abc/nested: No such file\n",
        f"unix_listener: cannot bind to path /other/host.sock.abc: {env.control_socket}\n",
        "unix_listener: cannot bind to path /other/host.sock.abc: No such file\n",
        "remote command exited 255\n",
    ):
        calls = []
        def _non_match(self, *a, _out=fake_out, **k):
            calls.append(1)
            return {"output": _out, "returncode": 255}
        monkeypatch.setattr(BaseEnvironment, "execute", _non_match)
        res = env.execute("exit 255")
        assert res["returncode"] == 255
        assert len(calls) == 1


@pytest.mark.platforms("posix")
def test_send_env_variant_bind_error_across_deadline_worker_rebuilds_and_evicts(monkeypatch, short_root):
    import shutil
    import subprocess
    import threading

    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/root")
    monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)

    explicit = short_root / "ctrl-sendenv"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(host="127.0.0.1", user="root", sync_files=False)

    send_env_values = {"CUSTOM_API_TOKEN": "secret-val"}
    monkeypatch.setattr(ssh_env, "resolve_passthrough_env", lambda **_k: (send_env_values, ()))
    expected_variant = env._control_socket_for(("CUSTOM_API_TOKEN",))
    assert expected_variant != env.control_socket

    caller_tid = threading.get_ident()
    observed = {"worker_tid": None, "spawn_count": 0, "control_path": None}

    def _fake_popen_bash(cmd, stdin_data=None, env=None):
        observed["worker_tid"] = threading.get_ident()
        observed["spawn_count"] += 1
        for arg in cmd:
            if arg.startswith("ControlPath="):
                observed["control_path"] = arg.split("=", 1)[1]
        # Simulate control dir gone right when ssh tries to bind its variant ControlPath.
        shutil.rmtree(explicit, ignore_errors=True)
        err = f"unix_listener: cannot bind to path {expected_variant}.deadbeef01234567: No such file or directory\n"
        return subprocess.Popen(
            ["/bin/sh", "-c", f"printf '%s' {ssh_env.shlex.quote(err)} >&2; exit 255"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    master_checks = []
    monkeypatch.setattr(ssh_env, "_popen_bash", _fake_popen_bash)
    monkeypatch.setattr(env, "_control_master_is_alive", lambda sock: (master_checks.append(sock), False)[1])

    with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
        env.execute("echo hi")

    assert observed["worker_tid"] != caller_tid, "BaseEnvironment.execute should run _run_bash on deadline worker"
    assert observed["spawn_count"] == 1
    assert observed["control_path"] == str(expected_variant)
    assert master_checks == [expected_variant]
    assert explicit.is_dir()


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
        # ControlMaster stays alive -> executes ONCE, returns 255 without eviction.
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


@pytest.mark.platforms("posix")
def test_real_ssh_remote_write_then_delete_control_dir_never_replays_and_next_call_succeeds(monkeypatch, short_root):
    host = os.getenv("HERMES_TEST_SSH_HOST")
    user = os.getenv("HERMES_TEST_SSH_USER")
    if not host or not user:
        pytest.skip("requires the disposable sshd from scripts/ci/start_test_sshd.sh")
    explicit = short_root / "live-del-after-write"
    monkeypatch.setenv("HERMES_SSH_CONTROL_DIR", str(explicit))
    env = ssh_env.SSHEnvironment(
        host=host, user=user, port=int(os.getenv("HERMES_TEST_SSH_PORT", "22")),
        key_path=os.getenv("HERMES_TEST_SSH_KEY", ""), sync_files=False,
    )
    marker = short_root / "write-then-del-counter.txt"
    try:
        # Remote write completes, deletes the local control dir (so master check fails after return),
        # prints the exact ControlPath bind diagnostic, and exits 255.
        # Must NEVER replay the write; must rebuild control dir and raise EnvironmentConnectionError;
        # the next call must succeed.
        cmd = (
            f"echo run >> {marker}; "
            f"rm -rf {explicit}; "
            f"echo 'unix_listener: cannot bind to path {env.control_socket}.deadbeef01234567: No such file or directory' >&2; "
            "exit 255"
        )
        with pytest.raises(EnvironmentConnectionError, match="SSH control socket bind failed"):
            env.execute(cmd)
        assert marker.read_text().splitlines() == ["run"]
        assert explicit.is_dir()

        # Next call (reusing rebuilt dir or after caller re-instantiates) succeeds cleanly.
        recovered = env.execute("printf next-call-ok")
        assert recovered["returncode"] == 0 and "next-call-ok" in recovered["output"]
    finally:
        env.cleanup()
