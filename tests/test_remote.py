"""The host scripts (exec setup, restart, L3 read) run for real in bash, in a
sandbox: the host paths point into tmp_path, and sudo, systemctl, install, and
ss are stubs that log their arguments. A stub sed gives BSD sed GNU's -i."""
import subprocess

import pytest

from whitney import remote
from whitney.cpus import l3_groups

_STUBS = {
    "sudo": 'exec "$@"\n',
    "systemctl": 'echo "systemctl $*" >>"$LOG"\n',
    "install": 'echo "install $*" >>"$LOG"\nfor a; do d=$a; done\nmkdir -p "$d"\n',
    "ss": 'echo "ss $*" >>"$LOG"\necho "LISTEN 0 128 *:x *:*"\n',
    "sed": ('if [ "$1" = -i ] && ! /usr/bin/sed --version >/dev/null 2>&1; then\n'
            "  shift; exec /usr/bin/sed -i '' \"$@\"\nfi\nexec /usr/bin/sed \"$@\"\n"),
}


def _sandbox(tmp_path):
    root = tmp_path / "host"
    stubs = root / "stubs"
    stubs.mkdir(parents=True)
    for name, body in _STUBS.items():
        (stubs / name).write_text("#!/bin/bash\n" + body)
        (stubs / name).chmod(0o755)
    for d in ("etc", "mnt/work/exec2", "mnt/tmp", "run", "var"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "run" / "ready").write_text("")
    (root / "libjemalloc.so.2").write_text("")
    (root / "etc" / "control-11111.env").write_text(
        f"ROLE=exec2\nWORK_DIR={root}/mnt/work/exec2\n")
    return root


def _run_on(root, script: str) -> list[str]:
    """Run script in the sandbox; return the stub log lines it added."""
    for host_path, local in (("/etc/whitney", "etc"), ("/mnt/whitney", "mnt"),
                             ("/run/whitney", "run"), ("/var/lib/whitney", "var"),
                             (remote.JEMALLOC, "libjemalloc.so.2")):
        script = script.replace(host_path, f"{root}/{local}")
    log = root / "log"
    before = log.read_text().splitlines() if log.exists() else []
    env = {"PATH": f"{root / 'stubs'}:/usr/bin:/bin", "LOG": str(log)}
    cp = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    return log.read_text().splitlines()[len(before):]


def _env_files(root) -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted((root / "etc").glob("control-*.env"))}


def test_exec_setup_runs_adds_and_removes_units(tmp_path):
    root = _sandbox(tmp_path)
    work, lib = root / "mnt" / "work", root / "libjemalloc.so.2"
    # Left from an earlier run with 8 hog-execs: units 11112 and 11118.
    (root / "etc" / "control-11112.env").write_text("ROLE=exec2-1\nWORK_DIR=x\n")
    (root / "etc" / "control-11118.env").write_text("ROLE=exec2-7\nWORK_DIR=x\n")
    (work / "exec2-7").mkdir()
    log = _run_on(root, remote._exec_setup(["0-7", "8-15", "16-23", "24-31"], "jemalloc"))
    assert _env_files(root) == {
        "control-11111.env": f"ROLE=exec2\nWORK_DIR={work}/exec2\nLD_PRELOAD={lib}\n",
        **{f"control-{11111 + i}.env":
           f"ROLE=exec2-{i}\nWORK_DIR={work}/exec2-{i}\nLD_PRELOAD={lib}\n" for i in (1, 2, 3)}}
    assert sorted(p.name for p in work.iterdir()) == ["exec2", "exec2-1", "exec2-2", "exec2-3"]
    assert log == [
        "systemctl stop whitney-control@11118.service",
        *(f"install -d -o ubuntu -g ubuntu {work}/exec2-{i}" for i in (1, 2, 3)),
        *(f"systemctl set-property --runtime whitney-control@{11111 + i}.service "
          f"AllowedCPUs={c}" for i, c in enumerate(("0-7", "8-15", "16-23", "24-31")))]
    # The restart restarts, and waits for, every unit of this run.
    log = _run_on(root, remote._RESTART)
    ports = [str(11111 + i) for i in range(4)]
    assert [x for x in log if "restart" in x] == \
        [f"systemctl restart whitney-control@{p}.service" for p in ports]
    assert [x for x in log if x.startswith("ss ")] == [f"ss -Hltn sport = :{p}" for p in ports]
    # A rerun with one hog-exec and glibc removes the extra units and every preload.
    log = _run_on(root, remote._exec_setup(["0-3"], "system"))
    assert _env_files(root) == {"control-11111.env": f"ROLE=exec2\nWORK_DIR={work}/exec2\n"}
    assert sorted(p.name for p in work.iterdir()) == ["exec2"]
    assert log == [*(f"systemctl stop whitney-control@{p}.service" for p in ports[1:]),
                   "systemctl set-property --runtime whitney-control@11111.service "
                   "AllowedCPUs=0-3"]
    log = _run_on(root, remote._RESTART)
    assert [x for x in log if "restart" in x] == ["systemctl restart whitney-control@11111.service"]


def test_exec_setup_needs_the_base_unit(tmp_path):
    root = _sandbox(tmp_path)
    (root / "etc" / "control-11111.env").write_text("WORK_DIR=x\n")
    with pytest.raises(AssertionError, match="no ROLE in"):
        _run_on(root, remote._exec_setup(["0-7", "8-15"], "system"))
    (root / "etc" / "control-11111.env").unlink()
    with pytest.raises(AssertionError, match="no .*/etc/control-11111.env"):
        _run_on(root, remote._exec_setup(["0-7", "8-15"], "system"))


def test_restart_refuses_a_host_without_the_ready_marker(tmp_path):
    """The ready marker is on /run (tmpfs): a rebooted host has lost it, with
    its mount and control units, and must not run again."""
    assert remote.READY_DIR == "/run/whitney"
    root = _sandbox(tmp_path)
    assert any("restart" in x for x in _run_on(root, remote._RESTART))
    (root / "run" / "ready").unlink()
    with pytest.raises(AssertionError, match="host is not ready"):
        _run_on(root, remote._RESTART)


def test_l3_topology_runs(tmp_path):
    """The L3 read on a fake sysfs: offline CPUs and caches of another level
    are skipped."""
    sysfs = tmp_path / "cpu"
    for c in range(8):
        d = sysfs / f"cpu{c}"
        (d / "cache" / "index3").mkdir(parents=True)
        (d / "cache" / "index3" / "shared_cpu_list").write_text("0-3\n" if c < 4 else "4-7\n")
        (d / "cache" / "index3" / "level").write_text("3\n")
        if c:
            (d / "online").write_text("1\n")
    (sysfs / "cpu7" / "online").write_text("0\n")
    (sysfs / "cpu8" / "cache" / "index3").mkdir(parents=True)  # level 2 only: skipped
    (sysfs / "cpu8" / "cache" / "index3" / "shared_cpu_list").write_text("8-9\n")
    (sysfs / "cpu8" / "cache" / "index3" / "level").write_text("2\n")
    (sysfs / "cpufreq").mkdir()
    script = remote._L3_TOPOLOGY.replace("/sys/devices/system/cpu", str(sysfs))
    cp = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
    assert cp.stdout == "0-3\n4-7\n"
    assert l3_groups(cp.stdout.splitlines()) == [[0, 1, 2, 3], [4, 5, 6, 7]]


@pytest.mark.parametrize("rc", [5, 1])
def test_restart_on_an_auth_host_without_vector(tmp_path, rc):
    """Auth hosts have no control units and no whitney-vector unit, so its stop
    exits 5 (not loaded): the restart goes on. Any other failure still stops it."""
    root = _sandbox(tmp_path)
    (root / "etc" / "control-11111.env").unlink()
    (root / "stubs" / "systemctl").write_text(
        '#!/bin/bash\necho "systemctl $*" >>"$LOG"\n'
        f'case "$*" in *whitney-vector*) echo "Unit whitney-vector.service not loaded." >&2; '
        f'exit {rc};; esac\n')
    if rc != 5:  # the error still shows
        with pytest.raises(AssertionError, match="Unit whitney-vector.service not loaded"):
            _run_on(root, remote._RESTART)
        return
    assert _run_on(root, remote._RESTART) == [
        "systemctl stop --no-block whitney-vector.service",
        "systemctl stop whitney-sar.service",
        "systemctl start whitney-sar.service"]


# ---- ssh connection reuse ------------------------------------------------------


def test_ssh_control_reuses_one_connection_per_host(tmp_path):
    from fakes import FakeExec, auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=1)
    plain = remote.ssh_argv(c, "203.0.113.9", "true")
    assert not any("Control" in a for a in plain)  # off unless opened (exec runs)
    d = remote.open_ssh_control(c)
    assert c.ssh_control == d and d.is_dir() and oct(d.stat().st_mode & 0o777) == "0o700"
    # The socket path must fit sun_path (104 on macOS) with ssh's temp suffix.
    assert len(f"{d}/{'0' * 40}") + 17 < 104
    argv = remote.ssh_argv(c, "203.0.113.9", "true")
    assert ["-o", "ControlMaster=auto"] == argv[argv.index("ControlMaster=auto") - 1:][:2]
    assert f"ControlPath={d}/%C" in argv
    assert any(a.startswith("ControlPersist=") for a in argv)
    assert f"ControlPath={d}/%C" in remote.scp_from_argv(c, "203.0.113.9", "/x", tmp_path / "x")
    (d / "abc").write_text("")  # a master's socket
    fx = FakeExec()
    remote.close_ssh_control(c, fx)
    assert [x.argv for x in fx.calls] == [
        ["ssh", "-o", f"ControlPath={d}/abc", "-O", "exit", "whitney-control"]]
    assert fx.calls[0].timeout is not None
    assert not d.exists() and c.ssh_control is None
    remote.close_ssh_control(c, fx)  # again: nothing to do
    assert len(fx.calls) == 1



def test_close_ssh_control_survives_an_unlistable_dir(tmp_path, monkeypatch):
    """Residual 2, I2: listing the sockets is best effort too."""
    from pathlib import Path
    from whitney.remote import close_ssh_control, open_ssh_control
    c = type("C", (), {"ssh_control": None})()
    d = open_ssh_control(c)
    real = Path.iterdir

    def boom(self):
        if self == d:
            raise PermissionError("denied")
        return real(self)
    monkeypatch.setattr(Path, "iterdir", boom)
    close_ssh_control(c, lambda *a, **k: None)
    assert c.ssh_control is None and not d.exists()


# ---- hosts that take no ssh ---------------------------------------------------


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def _ready_exec(clock: _Clock, dead: set[str] = frozenset(),
                ready_at: dict[str, float] | None = None, step: float = 0.0,
                dead_between: dict[str, tuple[float, float]] | None = None):
    """An exec for wait_ready: hosts in dead never take ssh (rc 255), and a
    host in dead_between takes none in that time span; a host in ready_at
    answers "not ready" until then. Each call takes step s."""
    from subprocess import CompletedProcess

    def ex(argv, *, check=True, timeout=None, **_):
        clock.t += step
        ip = argv[-2].split("@", 1)[1]
        lo, hi = (dead_between or {}).get(ip, (0, 0))
        if ip in dead or lo <= clock.t < hi:
            return CompletedProcess(argv, 255, "", f"ssh: connect to host {ip} port 22: "
                                                   "Connection timed out\n")
        if clock.t < (ready_at or {}).get(ip, 0):
            return CompletedProcess(argv, 0, "", "")
        return CompletedProcess(argv, 0, "ready\n", "")
    return ex


def test_wait_ready_fails_fast_on_a_host_that_never_takes_ssh(tmp_path):
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=2)
    clock = _Clock()
    ex = _ready_exec(clock, dead={"203.0.113.241"},
                     ready_at={"203.0.113.210": 200, "203.0.113.240": 250})
    with pytest.raises(TimeoutError) as e:
        remote.wait_ready(c, ex, timeout=1800, clock=clock, sleep=clock.sleep)
    msg = str(e.value)
    # Counted from the first ready host (200 s), not from the start.
    assert 200 + remote.NO_SSH_AFTER <= clock.t < 200 + remote.NO_SSH_AFTER + 30
    assert "authload1 (203.0.113.241) took no ssh" in msg
    assert "after auth0, of the same instance type, was ready" in msg
    assert "Connection timed out" in msg  # ssh's own error
    assert "--operator-cidr" in msg  # the likely fix: another outbound IP


def test_wait_ready_waits_for_a_host_that_answers_but_is_still_booting(tmp_path):
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=2)
    clock = _Clock()
    ex = _ready_exec(clock, ready_at={"203.0.113.241": 1200})
    remote.wait_ready(c, ex, clock=clock, sleep=clock.sleep)
    assert clock.t >= 1200


def test_wait_ready_does_not_fail_fast_while_no_host_is_ready(tmp_path):
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=2)
    clock = _Clock()
    ex = _ready_exec(clock, dead={"203.0.113.210", "203.0.113.240", "203.0.113.241"})
    with pytest.raises(TimeoutError, match="hosts not ready after 1800 s: auth0, authload0, "
                                           "authload1") as e:
        remote.wait_ready(c, ex, timeout=1800, clock=clock, sleep=clock.sleep)
    assert clock.t > 1800 and "Connection timed out" in str(e.value)
    assert "auth0, authload0, authload1 never took ssh" in str(e.value)
    assert "--operator-cidr" in str(e.value)  # one wrong CIDR blocks every host


def test_wait_ready_counts_slow_probes_against_the_limit(tmp_path):
    """Probes that hit ssh's ConnectTimeout take time too: the limit holds
    within one polling pass."""
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=4)
    clock = _Clock()
    ex = _ready_exec(clock, dead={"203.0.113.241", "203.0.113.242"}, step=10)
    with pytest.raises(TimeoutError, match="authload1"):
        remote.wait_ready(c, ex, timeout=1800, clock=clock, sleep=clock.sleep)
    assert clock.t < 10 + remote.NO_SSH_AFTER + 60


def test_wait_ready_keeps_the_full_timeout_for_a_host_that_answered_once(tmp_path):
    """A host that took ssh once is not blocked: it may be rebooting in setup."""
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=2)
    clock = _Clock()
    ex = _ready_exec(clock, ready_at={"203.0.113.241": 1300},
                     dead_between={"203.0.113.241": (20, 1200)})
    remote.wait_ready(c, ex, clock=clock, sleep=clock.sleep)
    assert clock.t >= 1300


def test_wait_ready_waits_for_a_host_of_another_instance_type(tmp_path):
    """A .metal host boots for longer: it keeps the full timeout until a host
    of its own type is ready."""
    from fakes import auth_cluster
    c = auth_cluster(tmp_path, auths=1, authloads=2)
    c.roles["authloads"][1]["instance_type"] = "r8a.metal-48xl"
    clock = _Clock()
    ex = _ready_exec(clock, dead_between={"203.0.113.241": (0, 1200)})
    remote.wait_ready(c, ex, clock=clock, sleep=clock.sleep)
    assert clock.t >= 1200
