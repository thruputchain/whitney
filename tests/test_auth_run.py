"""One auth point: servers and loads as transient systemd units, on FakeExec hosts."""
import json
import shlex
import threading
from datetime import datetime, timezone

import pytest

from fakes import AUTH_SCENARIO, NIC, AuthHosts, Clock, Reply, auth_cluster, host, status
from whitney.auth_run import ClusterDirty, auth_once, checkout_state
from whitney.config import AuthPoint, load_scenario
from whitney.run import new_run_dir

STAMP = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr("whitney.auth_run._clock", c.now)
    monkeypatch.setattr("whitney.auth_run._sleep", c.sleep)
    monkeypatch.setattr("whitney.auth_run._wall", c.wall)
    return c


@pytest.fixture
def auth(tmp_path):
    def make(*overrides: str):
        p = tmp_path / "auth.toml"
        p.write_text(AUTH_SCENARIO)
        return load_scenario(p, list(overrides))
    return make


def point_dir(tmp_path, s, p: AuthPoint, rep: int = 1, minute: int = 0):
    return new_run_dir(tmp_path / "results", s, p.n, rep, now=STAMP.replace(minute=minute),
                       cores=p.k, m=p.m)


def ssh_cmds(fx, ip: str, start: int = 0) -> list[str]:
    return [c.argv[-1] for c in fx.calls[start:]
            if c.argv[0] == "ssh" and c.argv[-2] == f"ubuntu@{ip}"]


def starts(fx, start: int = 0) -> list[tuple[str, list[str]]]:
    """(host IP, systemd-run argv) of each unit start."""
    return [(c.argv[-2].split("@")[1], shlex.split(c.argv[-1])) for c in fx.calls[start:]
            if c.argv[0] == "ssh" and c.argv[-1].startswith("sudo systemd-run ")]


def ip(i: int) -> str:
    return host(i)["public_ip"]


def priv(i: int) -> str:
    return host(i)["private_ip"]


# ---- run dir ------------------------------------------------------------------


def test_run_dir_name_has_m(tmp_path, auth, scenario):
    d = point_dir(tmp_path, auth(), AuthPoint(4, 64, 8), rep=2)
    assert d.name == "20261218-1200-auth-ec2-mldsa65-v0.1.31-n4-c64-m8-r2"
    with pytest.raises(ValueError, match="K and M"):
        new_run_dir(tmp_path, auth(), 4, 1, cores=64)
    with pytest.raises(ValueError, match="M"):
        new_run_dir(tmp_path, scenario(), 1, 1, m=8)
    # exec run dirs are unchanged
    assert new_run_dir(tmp_path, scenario(), 3, 1, now=STAMP).name == \
        "20261218-1200-exec-scaling-v0.1.31-n3-r1"


# ---- one point ----------------------------------------------------------------


def test_auth_once_ok(tmp_path, fx, auth):
    s = auth("auth_accounts=20000")
    c = auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    p = AuthPoint(2, 16, 4)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert (r.status, r.error) == ("ok", None), r.error
    assert status(d)["status"] == "ok"
    pid, rdir = d.name, f"/mnt/whitney/tmp/auth/{d.name}"

    # Start order: servers, then every server ready, then ENA, then the loads.
    what = [w for w, _, _ in hosts.calls]
    first = {w: what.index(w) for w in set(what)}
    last = {w: len(what) - 1 - what[::-1].index(w) for w in set(what)}
    server_starts = [i for i, (w, role, _) in enumerate(hosts.calls)
                     if w == "start" and not role.startswith("authload")]
    load_starts = [i for i, (w, role, _) in enumerate(hosts.calls)
                   if w == "start" and role.startswith("authload")]
    assert max(server_starts) < first["ready check"] < last["ready check"] < first["ena"]
    ena_before = [i for i, (w, _, _) in enumerate(hosts.calls) if w == "ena"][:6]
    assert max(ena_before) < min(load_starts) < first["load poll"]
    assert {r for w, r, _ in hosts.calls if w == "ena"} == \
        {"auth0", "auth1", "authload0", "authload1", "authload2", "authload3"}

    # Exact argv: ML-DSA, the scenario's accounts, all N servers, C/M and F/M.
    units = starts(fx)
    assert [h for h, _ in units] == [ip(200), ip(201), ip(230), ip(231), ip(232), ip(233)]

    def systemd_run(role, limit, out, err):
        return ["sudo", "systemd-run", f"--unit=whitney-auth-{pid}-{role}", "-p", "User=ubuntu",
                "-p", "KillMode=control-group", "-p", "TimeoutStopSec=30",
                "-p", f"RuntimeMaxSec={limit}", "-p", f"StandardOutput={out}",
                "-p", f"StandardError={err}", "--"]
    # Server limit: 600 s ready wait + load limit (10 + 5 + 30 + 10 + 60) + 30 + 2 x 60 s
    # ENA reads + 60 s for the stop.
    assert units[0][1] == [
        *systemd_run("auth0", 925, f"file:{rdir}/server.jsonl", f"file:{rdir}/server.err"),
        "taskset", "-c", "0-15", "/opt/whitney/bin/whitney-auth-server",
        "--bind", f"{priv(200)}:7700", "--scheme", "mldsa65", "--accounts", "20000"]
    assert units[1][1][-6:] == ["--bind", f"{priv(201)}:7700", "--scheme", "mldsa65",
                                "--accounts", "20000"]
    for i, (_, argv) in enumerate(units[2:]):
        assert argv == [
            *systemd_run(f"authload{i}", 115, f"file:{rdir}/load.err", "inherit"),
            "taskset", "-c", "0-63", "/opt/whitney/bin/whitney-auth-load",
            "--servers", f"{priv(200)}:7700,{priv(201)}:7700",
            "--connections", "4", "--in-flight", "256", "--batch", "64", "--pattern", "cycle",
            "--warmup", "5", "--seconds", "30", "--scheme", "mldsa65", "--accounts", "20000",
            "--json-out", f"{rdir}/load.json", "--start-at", argv[-1]]
    assert "--collect" not in " ".join(" ".join(a) for _, a in units)
    # Hosts outside the point are not touched.
    for unused in (202, 203, 234, 237):
        assert ssh_cmds(fx, ip(unused)) == []

    # Files, keyed by role, never by IP.
    roles = ["auth0", "auth1", "authload0", "authload1", "authload2", "authload3"]
    for role in roles:
        assert json.loads((d / "host-facts" / f"{role}.json").read_text())["nic"] == NIC
        assert (d / "sar" / f"{role}.bin").is_file() and (d / "sar" / f"{role}.csv").is_file()
    for role in roles[:2]:
        assert (d / f"server-{role}.jsonl").is_file() and (d / f"server-{role}.err").is_file()
    for role in roles[2:]:
        assert (d / f"load-{role}.json").is_file() and (d / f"load-{role}.err").is_file()
    assert json.loads((d / "units.json").read_text()) == {
        r: {"Result": "success", "ExecMainStatus": 0} for r in roles}
    ena = json.loads((d / "ena.json").read_text())
    assert ena["delta"]["auth0"] == {"bw_in_allowance_exceeded": 5, "bw_out_allowance_exceeded": 0,
                                     "pps_allowance_exceeded": 10,
                                     "conntrack_allowance_exceeded": 0}
    summary = json.loads((d / "summary.json").read_text())
    assert set(summary["per_server"]) == {"auth0", "auth1"}
    assert set(summary["loads"]) == {"authload0", "authload1", "authload2", "authload3"}
    assert summary["txs_per_s"] == 4_000_000
    assert summary["per_server"]["auth0"]["busy_cores"] == pytest.approx(8.0)
    assert summary["per_server"]["auth0"]["txs_per_s"] == 2_000_000
    assert summary["ena"]["authload3"]["pps_allowance_exceeded"] == 10
    assert summary["point"] == {"n": 2, "k": 16, "m": 4}
    assert "10.42" not in json.dumps(list(summary["per_server"]) + list(summary["loads"]))
    # sadf runs on the sar file; sar stops first.
    cmds = ssh_cmds(fx, ip(200))
    assert cmds.index("sudo systemctl stop whitney-sar.service") < \
        cmds.index("sadf -d -U /var/lib/whitney/sar.bin -- -n DEV")

    # Cleanup: stop and check every unit of the point on each host that ran one.
    for i in (200, 201, 230, 231, 232, 233):
        cmds = ssh_cmds(fx, ip(i))
        assert f"sudo systemctl stop --no-block 'whitney-auth-{pid}-*'" in cmds
        assert any("systemctl list-units" in x and f"'whitney-auth-{pid}-*'" in x for x in cmds)

    # A second point on the same cluster writes to its own dir.
    mark = len(fx.calls)
    d2 = point_dir(tmp_path, s, AuthPoint(1, 8, 2), minute=1)
    assert auth_once(s, c, AuthPoint(1, 8, 2), 1, d2, fx).status == "ok"
    later = " ".join(c.line for c in fx.calls[mark:])
    assert f"/mnt/whitney/tmp/auth/{d2.name}/" in later and rdir not in later
    assert (f"mkdir -p /mnt/whitney/tmp/auth/{d2.name} && date +%s.%N && chronyc -c tracking"
            in ssh_cmds(fx, ip(230), mark))


def _then_next_point_runs(tmp_path, fx, s, c, hosts: AuthHosts) -> None:
    for attr in ("never_ready", "dies", "cache_miss", "load_fails"):
        getattr(hosts, attr).clear()
    d = point_dir(tmp_path, s, AuthPoint(1, 8, 1), minute=7)
    r = auth_once(s, c, AuthPoint(1, 8, 1), 1, d, fx)
    assert r.status == "ok", r.error


def _no_unit_left(hosts: AuthHosts) -> None:
    assert [u for u in hosts.units.values() if u["state"] == "active"] == []


def test_server_never_ready(tmp_path, fx, auth, clock):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.never_ready.add("auth1")
    p = AuthPoint(2, 8, 1)
    d = point_dir(tmp_path, s, p)
    t0 = clock.t
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth1: server not ready after 600 s (unit active, no ready line)" in r.error
    assert "auth1 stderr: warming 20000 accounts" in r.error
    assert "auth0:" not in r.error
    assert clock.t - t0 >= 600
    assert [role for w, role, _ in hosts.calls if w == "start"] == ["auth0", "auth1"]  # no load
    assert not (d / "summary.json").exists()
    assert status(d)["error"] == r.error
    # The servers were stopped and their results read.
    assert [role for w, role, _ in hosts.calls if w == "stop"] == ["auth0", "auth1"]
    assert set(json.loads((d / "units.json").read_text())) == {"auth0", "auth1"}
    _no_unit_left(hosts)
    _then_next_point_runs(tmp_path, fx, s, c, hosts)


def test_server_dies_after_ready(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.dies.add("auth0")
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth0: unit failed (exit-code)" in r.error
    assert "auth0: no final stop line" in r.error
    assert "auth0 stderr: panic: auth server: boom" in r.error
    assert json.loads((d / "units.json").read_text())["auth0"] == \
        {"Result": "exit-code", "ExecMainStatus": 134}
    assert (d / "summary.json").is_file()  # kept for diagnosis
    _no_unit_left(hosts)
    _then_next_point_runs(tmp_path, fx, s, c, hosts)


def test_server_cache_miss_on_stop(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.cache_miss.add("auth0")
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth0: cache_miss" in r.error
    assert "auth0: unit failed (exit-code)" in r.error
    assert "auth0 stderr: cache miss: account 17 not warmed" in r.error
    assert json.loads((d / "server-auth0.jsonl").read_text().splitlines()[-1])["event"] == \
        "cache_miss"
    _no_unit_left(hosts)
    _then_next_point_runs(tmp_path, fx, s, c, hosts)


def test_load_unit_failed(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.load_fails.add("authload1")
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "authload1: unit failed (exit-code)" in r.error
    assert "authload1: no output" in r.error
    assert "authload1 stderr: connect failed: 10.42.1.210:7700" in r.error
    assert "authload0:" not in r.error
    # The server was still stopped from step 8, and every unit checked.
    assert [role for w, role, _ in hosts.calls if w == "stop"] == ["auth0"]
    assert {role for w, role, _ in hosts.calls if w == "cleanup check"} == \
        {"auth0", "authload0", "authload1"}
    _no_unit_left(hosts)
    _then_next_point_runs(tmp_path, fx, s, c, hosts)


def test_summary_exception_fails_the_point_and_still_cleans_up(tmp_path, fx, auth,
                                                                monkeypatch):
    def boom(*a, **kw):
        raise KeyError("txs_per_s")
    monkeypatch.setattr("whitney.auth_run.summarize_point", boom)
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed" and "collect summary: 'txs_per_s'" in r.error
    assert status(d)["status"] == "failed"
    assert {role for w, role, _ in hosts.calls if w == "cleanup check"} == {"auth0", "authload0"}
    monkeypatch.undo()
    _then_next_point_runs(tmp_path, fx, s, c, hosts)


def test_interrupt_stops_units_from_main_thread(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)

    def ctrl_c(role):
        raise KeyboardInterrupt
    hosts.on_load_poll = ctrl_c
    p = AuthPoint(2, 64, 2)
    d = point_dir(tmp_path, s, p)
    with pytest.raises(KeyboardInterrupt):
        auth_once(s, c, p, 1, d, fx)
    st = status(d)
    assert st["status"] == "failed" and st["error"] == "interrupted: KeyboardInterrupt"
    i = [w for w, _, _ in hosts.calls].index("load poll")
    after = hosts.calls[i + 1:]
    assert {role for w, role, _ in after if w == "cleanup stop"} == \
        {"auth0", "auth1", "authload0", "authload1"}
    assert {role for w, role, _ in after if w == "cleanup check"} == \
        {"auth0", "auth1", "authload0", "authload1"}
    # Only the cleanup ran after the interrupt (no collect), all on the main thread.
    assert {w for w, _, _ in after} == {"cleanup stop", "cleanup check"}
    poll = next(i for i, c in enumerate(fx.calls)
                if c.argv[-1].startswith("systemctl show -p ActiveState --value"))
    assert not any(c.argv[0] == "scp" for c in fx.calls[poll:])
    main = threading.main_thread().name
    assert {t for _, _, t in hosts.calls} == {main}
    assert threading.active_count() == 1
    _no_unit_left(hosts)


@pytest.mark.parametrize("how, role, i", [("stuck", "auth0", 200),
                                           ("unreachable", "authload0", 230)])
def test_cleanup_unconfirmed_raises_cluster_dirty(tmp_path, fx, auth, clock, how, role, i):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    if how == "stuck":
        hosts.stick[role] = 1  # ignores every stop
    else:
        fx.on(f"ubuntu@{ip(i)} out=$(systemctl list-units",
              Reply(rc=255, stderr="ssh: connect to host: Connection timed out"))
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    t0 = clock.t
    with pytest.raises(ClusterDirty) as e:
        auth_once(s, c, p, 1, d, fx)
    assert f"cluster dirty: units not confirmed stopped: {role}: " in str(e.value)
    assert ("still active: whitney-auth-" if how == "stuck" else
            "unit check exited 255: ssh: connect to host") in str(e.value)
    st = status(d)
    assert st["status"] == "failed" and str(e.value) in st["error"]
    # Bounded: the cleanup gave up after its 60 s (the point itself took one
    # 2 s load poll), having checked more than once.
    assert 60 <= clock.t - t0 <= 60 + 6
    checks = [w for w, r, _ in hosts.calls if w == "cleanup check" and r == role]
    assert len(checks) > 1 or how == "unreachable"
    assert len(fx.find(f"ubuntu@{ip(i)} out=$(systemctl list-units")) > 1


def test_restart_failure_starts_nothing(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    fx.on(f"ubuntu@{ip(230)} set -eu\ntest -f /run/whitney/ready",
          Reply(rc=1, stdout="host is not ready (rebooted?): no /run/whitney/ready\n"))
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed" and "restart on authload0" in r.error
    assert hosts.units == {}
    assert not any(w.startswith("cleanup") for w, _, _ in hosts.calls)  # nothing to stop


def test_k_above_the_auth_host_cpus_fails_before_any_unit(tmp_path, fx, auth):
    """taskset -c 0-(K-1) would use only the CPUs the host has, and the
    point would be charted as K cores."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.cpus = {"auth1": 2}
    p = AuthPoint(2, 8, 1)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth1: K = 8 needs 8 CPUs; the host has 2 (lscpu)" in r.error
    assert "auth0" not in r.error
    assert hosts.units == {}


def test_load_host_cpus_are_not_checked_against_k(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.cpus = {"authload0": 2}  # loads use taskset 0-63 whatever K is
    p = AuthPoint(1, 8, 1)
    r = auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)
    assert (r.status, r.error) == ("ok", None)


# ---- fix round 1 ------------------------------------------------------------------


def test_every_remote_call_has_a_timeout(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    AuthHosts(fx)
    p = AuthPoint(2, 8, 2)
    assert auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx).status == "ok"
    remote = [x for x in fx.calls if x.argv[0] in ("ssh", "scp")]
    assert remote and [x.line for x in remote if x.timeout is None] == []
    assert max(x.timeout for x in remote) <= 300


def test_server_dies_while_another_warms(tmp_path, fx, auth, clock):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.never_ready.add("auth1")
    checks: list[str] = []

    def die(role):
        checks.append(role)
        if checks.count("auth1") == 2:  # auth0 is ready by now; it dies
            [u] = [u for u in hosts.units.values() if u["role"] == "auth0"]
            u.update(state="failed", result="exit-code", status=139, lines="died")
    hosts.on_ready_check = die
    p = AuthPoint(2, 8, 1)
    d = point_dir(tmp_path, s, p)
    t0 = clock.t
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth0: server unit failed during the ready wait" in r.error
    assert "auth0 stderr: panic: auth server: boom" in r.error
    assert clock.t - t0 < 60  # at once, not after the 600 s ready timeout
    assert [role for w, role, _ in hosts.calls if w == "start"] == ["auth0", "auth1"]  # no load
    _no_unit_left(hosts)


@pytest.mark.parametrize("which", ["ready", "load"])
def test_poll_answer_after_the_deadline_fails_the_point(tmp_path, fx, auth, clock, which):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    late = {"ready": (f"ubuntu@{ip(200)} s=$(systemctl show", 700, "active ready\n"),
            "load": (f"ubuntu@{ip(230)} systemctl show -p ActiveState", 200, "inactive\n")}
    pattern, secs, answer = late[which]

    def slow(argv):
        clock.sleep(secs)  # the call blocks past the deadline, then answers "done"
        return answer
    fx.on(pattern, Reply(effect=slow))
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    want = {"ready": "auth0: server not ready after 600 s",
            "load": "authload0: load unit still running at the deadline"}[which]
    assert want in r.error
    assert {role for w, role, _ in hosts.calls if w == "cleanup check"} >= {"auth0"}
    _no_unit_left(hosts)


def test_hanging_poll_is_cut_at_the_deadline(tmp_path, fx, auth, clock):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    pattern = f"ubuntu@{ip(230)} systemctl show -p ActiveState"
    fx.on(pattern, Reply(hang=True))
    p = AuthPoint(1, 8, 1)
    d = point_dir(tmp_path, s, p)
    t0 = clock.t
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "authload0: load unit still running at the deadline" in r.error
    polls = [x for x in fx.calls if pattern in x.line]
    assert polls and all(0 < x.timeout <= 30 for x in polls)
    # Load deadline 105 + 30 s; the cleanup still ran after it.
    assert clock.t - t0 < 135 + 60 + 10
    assert {role for w, role, _ in hosts.calls if w == "cleanup check"} == {"auth0", "authload0"}


def test_status_write_error_keeps_the_interrupt_and_stops_units(tmp_path, fx, auth,
                                                                 monkeypatch):
    def broken(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("whitney.auth_run.write_status", broken)
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)

    def ctrl_c(role):
        raise KeyboardInterrupt
    hosts.on_load_poll = ctrl_c
    p = AuthPoint(2, 8, 2)
    with pytest.raises(KeyboardInterrupt):
        auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)
    assert {role for w, role, _ in hosts.calls if w == "cleanup stop"} == \
        {"auth0", "auth1", "authload0", "authload1"}
    _no_unit_left(hosts)


def test_status_write_error_keeps_cluster_dirty(tmp_path, fx, auth, monkeypatch):
    def broken(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("whitney.auth_run.write_status", broken)
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.stick["auth0"] = 1
    p = AuthPoint(1, 8, 1)
    with pytest.raises(ClusterDirty):
        auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)


def test_checkout_state_counts_untracked_files(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "a.py"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "a"], check=True)
    st = checkout_state(repo)
    assert len(st["commit"]) == 40 and st["dirty"] is False
    (repo / "new.py").write_text("y = 2\n")
    assert checkout_state(repo)["dirty"] is True


# ---- fix round 2 ------------------------------------------------------------------


def test_loads_need_one_round_with_every_server_ready(tmp_path, fx, auth, clock):
    """auth1 is ready early; auth0 gets ready only in the last round, where
    auth1's answer (failed) arrives after the deadline."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.never_ready.add("auth0")
    t0 = clock.t

    def late(role):
        if clock.t - t0 >= 598:
            if role == "auth0":
                hosts.never_ready.discard("auth0")
            else:
                clock.sleep(5)
                [u] = [u for u in hosts.units.values() if u["role"] == "auth1"]
                u.update(state="failed", result="exit-code", status=139, lines="died")
    hosts.on_ready_check = late
    p = AuthPoint(2, 8, 1)
    r = auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)
    assert r.status == "failed" and "auth1: server not ready after 600 s" in r.error
    assert [role for w, role, _ in hosts.calls if w == "start"] == ["auth0", "auth1"]  # no load


def test_ready_round_with_a_failed_poll_does_not_start_loads(tmp_path, fx, auth):
    """auth0 is ready in round 1; in round 2 its poll fails while auth1 gets
    ready: the loads wait for round 3, where both answer ready."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.never_ready.add("auth1")
    rounds = {"auth1": 0}

    def ready_in_round_2(role):
        if role == "auth1":
            rounds["auth1"] += 1
            if rounds["auth1"] == 2:
                hosts.never_ready.discard("auth1")
    hosts.on_ready_check = ready_in_round_2
    fx.on(f"ubuntu@{ip(200)} s=$(systemctl show",
          Reply(effect=hosts), Reply(rc=255, stderr="ssh: connection reset"), Reply(effect=hosts))
    p = AuthPoint(2, 8, 1)
    r = auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)
    assert r.status == "ok", r.error
    checks = [i for i, x in enumerate(fx.calls) if "s=$(systemctl show" in x.line]
    [first_load] = [i for i, x in enumerate(fx.calls) if "whitney-auth-load" in x.line]
    assert len([i for i in checks if i < first_load]) == 6  # three full rounds


def test_loads_start_at_once_with_one_start_at(tmp_path, fx, auth, clock):
    """Final review A/B: the M loads are started together (no start waits
    for another) and all get one --start-at: our clock at the start, plus
    the load hosts' clock offset, plus LOAD_START_MARGIN_S."""
    from whitney.auth_run import LOAD_START_MARGIN_S
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.remote_wall = lambda: clock.wall() + 3.25  # the hosts' clock is ahead of ours
    at = []
    hosts.on_start = lambda role: at.append(clock.wall()) if role.startswith("authload") else None
    p = AuthPoint(1, 8, 4)
    d = point_dir(tmp_path, s, p)
    assert auth_once(s, c, p, 1, d, fx).status == "ok"
    idx = [i for i, x in enumerate(fx.calls) if "whitney-auth-load" in x.line]
    assert len(idx) == 4
    order = [e for e in fx.events if e[1] in idx]
    assert [w for w, _ in order] == ["start"] * 4 + ["wait"] * 4
    start_at = {shlex.split(fx.calls[i].argv[-1])[-1] for i in idx}
    assert start_at == {f"{at[0] + 3.25 + LOAD_START_MARGIN_S:.3f}"}
    t = json.loads((d / "timings.json").read_text())
    assert t["load_start_margin_s"] == LOAD_START_MARGIN_S
    assert t["load_start_lead_s"] == pytest.approx(LOAD_START_MARGIN_S, abs=0.01)


def test_calls_of_a_phase_run_at_once_and_are_counted(tmp_path, fx, auth):
    """Final review B: within a step every host's call is started before any
    is waited for; timings.json has wall seconds and calls per phase."""
    s, c = auth(), auth_cluster(tmp_path)
    AuthHosts(fx)
    p = AuthPoint(2, 8, 4)
    d = point_dir(tmp_path, s, p)
    mark = len(fx.events)
    assert auth_once(s, c, p, 1, d, fx).status == "ok"
    restarts = [i for i, x in enumerate(fx.calls) if "/run/whitney/ready ||" in x.line]
    assert len(restarts) == 6
    assert [w for w, i in fx.events if i in restarts] == ["start"] * 6 + ["wait"] * 6
    t = json.loads((d / "timings.json").read_text())
    assert list(t["phases"]) == ["setup", "ready", "ena", "loads", "collect", "cleanup"]
    remote = [x for x in fx.calls if x.argv[0] in ("ssh", "scp")]
    assert t["calls"] == sum(v["calls"] for v in t["phases"].values()) == len(remote)
    assert t["phases"]["setup"]["calls"] == 3 * 6
    assert all(v["seconds"] >= 0 for v in t["phases"].values())


def test_collection_has_one_deadline(tmp_path, fx, auth, clock):
    """Each collection step runs at once on every host, so one stalled host
    costs a step its call cap; three stalled steps use up COLLECT_SECONDS and
    the rest is skipped, not run late."""
    from subprocess import CompletedProcess
    from whitney.auth_run import COLLECT_SECONDS
    from whitney.proc import CommandTimeout
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)

    def stall(argv):
        t = fx.calls[-1].timeout
        clock.sleep(t)
        raise CommandTimeout(CompletedProcess(argv, -15, "", ""), t)
    for cmd in ("sudo systemctl stop whitney-auth-", "systemctl show -p Result",
                "sudo systemctl reset-failed", "sudo systemctl stop whitney-sar"):
        fx.on(f"ubuntu@{ip(230)} {cmd}", Reply(effect=stall))
    p = AuthPoint(1, 8, 8)
    stops = []
    hosts.on_load_poll = lambda role: stops.append(clock.t)
    r = auth_once(s, c, p, 1, point_dir(tmp_path, s, p), fx)
    assert r.status == "failed"
    assert "collect authload0 units: " in r.error
    assert "skipped: the collection deadline passed" in r.error
    copies = [x for x in fx.calls if ":/var/lib/whitney/sar.bin" in x.line]
    assert copies == []
    cleanup = next(i for i, x in enumerate(fx.calls) if "stop --no-block 'whitney-auth-" in x.line)
    assert not any(x.argv[0] == "scp" and "load.json" in x.line for x in fx.calls[:cleanup])
    # Collection began after the last load poll; it stopped at its deadline.
    assert clock.t - stops[-1] <= COLLECT_SECONDS + 10
    _no_unit_left(hosts)



# ---- residual I3: host clocks must be synchronised ----------------------------------


def test_host_clocks_are_recorded(tmp_path, fx, auth):
    from whitney.auth_run import CLOCK_OFFSET_LIMIT_S
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.chrony["authload1"] = ("Normal", -0.0042)
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    assert auth_once(s, c, p, 1, d, fx).status == "ok"
    t = json.loads((d / "timings.json").read_text())
    assert t["clock_offset_limit_s"] == CLOCK_OFFSET_LIMIT_S == 0.01
    assert t["clocks"]["authload1"] == {"leap": "Normal", "offset_s": -0.0042,
                                        "amazon_time_sync_selected": True}
    assert set(t["clocks"]) == {"auth0", "authload0", "authload1"}
    assert "169.254" not in (d / "timings.json").read_text()  # no reference address


@pytest.mark.parametrize("chrony,why", [
    (("Not synchronised", 0.0), "authload0: clock not synchronised (chrony: Not synchronised)"),
    (("Normal", 0.0125), "authload0: clock offset 12.5 ms is outside ±10 ms"),
    (("Normal", -0.0125), "authload0: clock offset -12.5 ms is outside ±10 ms"),
])
def test_an_unsynchronised_host_fails_the_point_before_loads(tmp_path, fx, auth, chrony, why):
    """Codex I3: the 0.1 s skew check reads each load's own clock, so it
    holds only when the host clocks agree: chrony must say so first."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.chrony["authload0"] = chrony
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed" and why in r.error
    assert not [x for x in fx.calls if "whitney-auth-load" in x.line]  # no load started


def test_a_host_without_chrony_fails_the_point(tmp_path, fx, auth):
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.chrony["auth0"] = ("Normal", 0.0)
    real = hosts.__call__

    def no_chrony(argv):
        out = real(argv)
        return out.split("\n")[0] + "\n" if "chronyc" in argv[-1] and \
            hosts.role_of.get(argv[-2].split("@")[1]) == "auth0" else out
    fx.rules.clear()
    fx.on("ubuntu@", Reply(effect=no_chrony))
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed" and "auth0: cannot read its clock sync" in r.error



def test_a_host_not_on_amazon_time_sync_fails_the_point(tmp_path, fx, auth):
    """Residual 2, I1: the selected reference must be Amazon Time Sync."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)
    hosts.chrony["auth0"] = ("Normal", 0.0001, "2620:2d:4000:1::40")
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    r = auth_once(s, c, p, 1, d, fx)
    assert r.status == "failed"
    assert "auth0: clock source is not Amazon Time Sync" in r.error
    assert not [x for x in fx.calls if "whitney-auth-load" in x.line]
    t = json.loads((d / "timings.json").read_text())
    assert t["clocks"]["auth0"]["amazon_time_sync_selected"] is False
    assert "2620:2d" not in (d / "timings.json").read_text()


def test_timings_count_calls_before_an_interrupt(tmp_path, fx, auth):
    """Residual 2, M3: calls that ran before an interrupt are counted."""
    s, c = auth(), auth_cluster(tmp_path)
    hosts = AuthHosts(fx)

    def ctrl_c(role):
        if role == "authload1":
            raise KeyboardInterrupt
    hosts.on_load_poll = ctrl_c
    p = AuthPoint(1, 8, 2)
    d = point_dir(tmp_path, s, p)
    with pytest.raises(KeyboardInterrupt):
        auth_once(s, c, p, 1, d, fx)
    t = json.loads((d / "timings.json").read_text())
    assert t["phases"]["loads"]["calls"] == 2 + 1  # two starts, authload0's poll
