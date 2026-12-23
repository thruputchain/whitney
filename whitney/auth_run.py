"""One auth point on a live auth cluster: whitney-auth-server on N hosts,
whitney-auth-load on M hosts, as transient systemd units.

One controller on the main thread drives a point over ssh (no worker
threads), so Ctrl-C always lands here and the cleanup runs from here. Each
step runs its per-host calls at once (proc.run_parallel: child processes,
waited for on this thread) over one reused ssh connection per host
(remote.open_ssh_control, opened by the sweep):

1. remote._RESTART on every host in use (empty sar.bin, sar restarted).
2. The point id is the run dir name; each host writes to
   /mnt/whitney/tmp/auth/<point id>/, new per point, so no stale lines.
   The same call reads each host's clock (its offset from ours).
3. Each server starts as a unit (systemd-run without --collect: a failed
   unit's Result stays readable until reset-failed).
4. Wait until every server has printed ready and its unit is active
   (READY_TIMEOUT); a failed or inactive unit fails the point at once.
5. ENA counters on every host in use.
6. Each load starts as a unit, against all N servers, all at once, with one
   --start-at (LOAD_START_MARGIN_S from now on the load hosts' clock), so
   their windows line up (auth_summary fails a point whose load windows
   start more than LOAD_START_SKEW_LIMIT_S apart).
7. Poll until every load unit is inactive, with one deadline.
8. ENA counters again; stop the servers; every unit's Result and
   ExecMainStatus into units.json; reset-failed.
9. Stop sar, sadf on each host, scp the files, point_failures,
   summarize_point, summary.json and status.json.

Then, also after a failure or an interrupt: every whitney-auth-<point id>-*
unit is stopped and checked, bounded to CLEANUP_SECONDS. A unit that cannot
be confirmed stopped raises ClusterDirty: the cluster must not be used again.
timings.json records each phase's wall time and ssh/scp calls.
"""
from __future__ import annotations

import json
import math
import os
import shlex
import statistics
import subprocess
import time
from pathlib import Path
from subprocess import CompletedProcess
from typing import Literal

from whitney.auth_summary import (ENA_KEYS, SADF_DEV, ena_delta, lscpu_cpus, measurement_window,
                                  parse_sadf_dev, point_failures, summarize_point)
from whitney.config import AuthPoint, Scenario
from whitney.infra import Cluster
from whitney.proc import Exec, redact, run_parallel, tail
from whitney.remote import (HOST_FACTS, STATE, USER, restart_command, scp_from_argv,
                            ssh_argv)
from whitney.run import BIN_DIR, RunResult, _log, _now, interrupt_reason, write_status

AUTH_PORT = 7700
LOAD_CPUS = "0-63"
REMOTE_ROOT = "/mnt/whitney/tmp/auth"
SAR_BIN = f"{STATE}/sar.bin"
READY_TIMEOUT = 600  # seconds from the server starts until every server is ready
# whitney-auth-load's --drain default (LoadOptions::drain_s, runner/auth/auth_load.h):
# how long it waits for calls still pending after its window.
LOAD_DRAIN_S = 10
# The loads get --start-at this long after the controller sends their
# systemd-run calls (all at once, over open ssh connections: about a second):
# room for those calls, the load's start, its signing (under 1 s) and its
# connects, so every load is waiting when start_at comes.
LOAD_START_MARGIN_S = 10
LOAD_SLACK_S = 60  # load RuntimeMaxSec = margin + warmup + seconds + drain + this
LOAD_WAIT_SLACK_S = 30  # the controller waits RuntimeMaxSec + this for the loads
STOP_TIMEOUT_S = 30  # TimeoutStopSec: SIGTERM, then SIGKILL after this
POLL_SECONDS = 2.0
# Each phase of a point has one deadline (_Deadline): every ssh and scp in
# it gets the time left, at most a per-call cap, and none starts after it.
#   setup: the restart, host facts and mkdir on every host in use.
SETUP_SECONDS = 300
#   ready: the server starts and the ready wait (READY_TIMEOUT).
#   ENA: one read of the counters on every host in use (diagnostics).
ENA_SECONDS = 60
#   loads: the load starts and the load wait (load_limit + LOAD_WAIT_SLACK_S).
#   collection: ENA, server stops (TimeoutStopSec each, then SIGKILL), unit
#   results, sar stop, sadf and copies of a few MB per host. Each is normally a
#   second or two; this allows 4 slow server stops and slow copies, and stops
#   a stalled host from holding the cluster (and the bill) for long.
COLLECT_SECONDS = 300
#   cleanup: stop and check every unit of the point.
CLEANUP_SECONDS = 60
POLL_CALL_SECONDS = 30  # cap of one poll or ENA read
CALL_SECONDS = 120  # cap of any other call (the longest: a server stop)
# Server RuntimeMaxSec: the ready wait, the load wait, and this for the two
# ENA reads and the stop.
SERVER_SLACK_S = 2 * ENA_SECONDS + 60
WHITNEY_REPO = Path(__file__).resolve().parents[1]
# Set by git hooks; they would point git at another repo.
_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY")

# Indirection for tests (a fake clock).
_clock = time.monotonic
_sleep = time.sleep
_wall = time.time


class ClusterDirty(RuntimeError):
    """Units of a point could not be confirmed stopped (still active, or the
    host could not be reached): the sweep must stop using the cluster."""


class _Deadline:
    """One phase of a point: each remote call in it gets the time left (at
    most its own cap), and none starts once the phase is over."""

    def __init__(self, seconds: float, what: str):
        self.seconds, self.what = seconds, what
        self.end = _clock() + seconds

    def passed(self) -> bool:
        return _clock() >= self.end

    def timeout(self, cap: float) -> float:
        left = self.end - _clock()
        if left <= 0:
            raise _Expired(f"the {self.what} deadline passed ({self.seconds:g} s)")
        return min(left, cap)


# The skew check (auth_summary.LOAD_START_SKEW_LIMIT_S) reads each load's
# own clock, so it holds only when the host clocks agree: before any load
# starts, every host's chrony must be synchronised and its system time
# within this of the reference.
CLOCK_OFFSET_LIMIT_S = 0.010
# The Amazon Time Sync Service (link-local on every EC2 host): host setup makes
# it chrony's only source on auth hosts, and a point needs it selected.
AMAZON_TIME_SYNC = "169.254.169.123"
# chrony leap status values of a synchronised clock (the other: "Not synchronised").
CHRONY_SYNCED = ("Normal", "Insert second", "Delete second")


def _chrony_tracking(line: str) -> dict | None:
    """{"leap", "offset_s", "amazon_time_sync_selected"} from a `chronyc -c
    tracking` line (field 2: the selected reference's address, numeric with
    -c; field 5: the system time offset in s; field 14: the leap status), or
    None. The address itself is never kept: only whether it is Amazon's."""
    f = line.strip().split(",")
    if len(f) < 14:
        return None
    try:
        off = float(f[4])
    except ValueError:
        return None
    leap = f[13] if f[13] in (*CHRONY_SYNCED, "Not synchronised") else "unknown"
    if not math.isfinite(off):
        return None
    return {"leap": leap, "offset_s": off, "amazon_time_sync_selected": f[1] == AMAZON_TIME_SYNC}


class _Expired(Exception):
    pass


class _Failed(Exception):
    """A point step failed; lines are the point's error lines."""

    def __init__(self, *lines: str):
        super().__init__("\n".join(lines))
        self.lines = list(lines)


# ---- commands --------------------------------------------------------------------


def load_limit(s: Scenario) -> int:
    """RuntimeMaxSec of a load unit."""
    return LOAD_START_MARGIN_S + s.auth_warmup + s.auth_seconds + LOAD_DRAIN_S + LOAD_SLACK_S


def server_limit(s: Scenario) -> int:
    """RuntimeMaxSec of a server unit."""
    return READY_TIMEOUT + load_limit(s) + LOAD_WAIT_SLACK_S + SERVER_SLACK_S


def unit_name(point_id: str, role: str) -> str:
    return f"whitney-auth-{point_id}-{role}"


def _systemd_run(point_id: str, role: str, limit: int, out: str, err: str) -> list[str]:
    # No --collect: a failed unit stays loaded, with its Result, until reset-failed.
    return ["sudo", "systemd-run", f"--unit={unit_name(point_id, role)}",
            "-p", f"User={USER}", "-p", "KillMode=control-group",
            "-p", f"TimeoutStopSec={STOP_TIMEOUT_S}", "-p", f"RuntimeMaxSec={limit}",
            "-p", f"StandardOutput={out}", "-p", f"StandardError={err}", "--"]


def server_argv(s: Scenario, p: AuthPoint, point_id: str, role: str, private_ip: str) -> list[str]:
    d = f"{REMOTE_ROOT}/{point_id}"
    return [*_systemd_run(point_id, role, server_limit(s), f"file:{d}/server.jsonl",
                          f"file:{d}/server.err"),
            "taskset", "-c", f"0-{p.k - 1}", f"{BIN_DIR}/whitney-auth-server",
            "--bind", f"{private_ip}:{AUTH_PORT}", "--scheme", s.signature_scheme,
            "--accounts", str(s.auth_accounts)]


def load_argv(s: Scenario, p: AuthPoint, point_id: str, role: str,
              servers: list[str], start_at: float) -> list[str]:
    """servers: every server's private IP; start_at: when every load of the
    point begins its warm-up (epoch seconds). The load writes its result with
    --json-out and prints nothing else to stdout, so stdout and stderr both
    go to load.err (StandardError=inherit duplicates stdout)."""
    d = f"{REMOTE_ROOT}/{point_id}"
    return [*_systemd_run(point_id, role, load_limit(s), f"file:{d}/load.err", "inherit"),
            "taskset", "-c", LOAD_CPUS, f"{BIN_DIR}/whitney-auth-load",
            "--servers", ",".join(f"{ip}:{AUTH_PORT}" for ip in servers),
            "--connections", str(s.auth_connections // p.m),
            "--in-flight", str(s.auth_in_flight // p.m),
            "--batch", str(s.auth_batch), "--pattern", s.auth_pattern,
            "--warmup", str(s.auth_warmup), "--seconds", str(s.auth_seconds),
            "--scheme", s.signature_scheme, "--accounts", str(s.auth_accounts),
            "--json-out", f"{d}/load.json", "--start-at", f"{start_at:.3f}"]


def _ready_check(unit: str, path: str) -> str:
    """Prints "<ActiveState> ready" once the server printed its ready line,
    "<ActiveState> waiting" before."""
    return (f"s=$(systemctl show -p ActiveState --value {unit}.service)\n"
            f"if grep -qF '\"event\":\"ready\"' {path} 2>/dev/null; "
            'then echo "$s ready"; else echo "$s waiting"; fi\n')


def _active_state(unit: str) -> str:
    return f"systemctl show -p ActiveState --value {unit}.service"


def _unit_result(unit: str) -> str:
    return f"systemctl show -p Result -p ExecMainStatus {unit}.service"


def _stop_all(point_id: str) -> str:
    return f"sudo systemctl stop --no-block {shlex.quote(unit_name(point_id, '*'))}"


def _still_active(point_id: str) -> str:
    """Prints the point's units that are neither inactive nor failed."""
    pattern = shlex.quote(unit_name(point_id, "*"))
    return (f"out=$(systemctl list-units --all --plain --no-legend {pattern}) || exit 1\n"
            'printf \'%s\\n\' "$out" | awk \'NF && $3 != "inactive" && $3 != "failed" '
            "{print $1}'\n")


def parse_ethtool_stats(text: str) -> dict[str, int]:
    """The ENA allowance counters from `ethtool -S <nic>`."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep and key in ENA_KEYS:
            try:
                out[key] = int(value.strip())
            except ValueError:
                pass
    return out


def _parse_show(text: str) -> dict:
    kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    status = kv.get("ExecMainStatus", "")
    return {"Result": kv.get("Result") or "unknown",
            "ExecMainStatus": int(status) if status.lstrip("-").isdigit() else None}


def _jsonl(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def checkout_state(root: Path = WHITNEY_REPO) -> dict:
    """The Whitney checkout running the sweep: HEAD and whether it has
    changes, untracked files included. None where
    git cannot say."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}

    def git(*args: str) -> str | None:
        try:
            cp = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                text=True, timeout=30, env=env)
        except (OSError, subprocess.SubprocessError):
            return None
        return cp.stdout if cp.returncode == 0 else None

    head = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    return {"commit": head.strip() if head else None,
            "dirty": None if status is None else bool(status.strip())}


# ---- one point ---------------------------------------------------------------------


def _why(e: BaseException) -> str:
    return redact(str(e) or type(e).__name__)


class _Point:
    def __init__(self, s: Scenario, c: Cluster, p: AuthPoint, out: Path, ex: Exec):
        self.s, self.c, self.p, self.out, self.ex = s, c, p, out, ex
        self.id = out.name
        self.dir = f"{REMOTE_ROOT}/{self.id}"
        self.servers = {f"auth{i}": c.roles["auths"][i] for i in range(p.n)}
        self.loads = {f"authload{i}": c.roles["authloads"][i] for i in range(p.m)}
        self.ips = {r: h["public_ip"] for r, h in {**self.servers, **self.loads}.items()}
        self.nics: dict[str, str] = {}
        self.attempted: list[str] = []  # roles whose systemd-run was sent
        self.started: list[str] = []  # roles whose systemd-run succeeded
        self.loads_started = False
        self.ena: dict[str, dict] = {}
        self.clocks: dict[str, dict] = {}  # role -> chrony leap status and offset
        self.units: dict[str, dict] = {}
        self.exc: Exception | None = None
        # role -> its clock minus ours (seconds), read in the setup.
        self.offsets: dict[str, float] = {}
        # timings.json: wall seconds and ssh/scp calls per phase.
        self.phases: dict[str, dict] = {}
        self._phase: str | None = None
        self._phase_t0 = 0.0
        self.start_lead_s: float | None = None

    # -- calls --

    def phase(self, name: str | None) -> None:
        """Close the current phase's time and start name (None: stop)."""
        now = _clock()
        if self._phase is not None:
            self.phases[self._phase]["seconds"] += now - self._phase_t0
        self._phase, self._phase_t0 = name, now
        if name is not None:
            self.phases.setdefault(name, {"seconds": 0.0, "calls": 0})

    def _count(self, n: int) -> None:
        if self._phase is not None:
            self.phases[self._phase]["calls"] += n

    def sh(self, role: str, command: str, dl: _Deadline, cap: float = CALL_SECONDS):
        """ssh to role, within the phase deadline dl (_Expired once it passed)."""
        timeout = dl.timeout(cap)
        self._count(1)
        return self.ex(ssh_argv(self.c, self.ips[role], command), check=False, timeout=timeout)

    def fan(self, jobs: list[tuple[str, list[str]]], dl: _Deadline, cap: float = CALL_SECONDS
            ) -> dict[str, tuple[CompletedProcess[str] | Exception, bool]]:
        """Run jobs ((key, argv), one per host) at once, each within dl (at
        most cap, read when its wave starts: run_parallel). key -> (result
        or exception, whether it came after the deadline). A job with no
        time left gets _Expired and is not run."""
        done = run_parallel(self.ex, [(argv, {"check": False,
                                              "timeout": lambda: dl.timeout(cap)})
                                      for _, argv in jobs], clock=_clock,
                            on_start=lambda: self._count(1))  # counted also if interrupted
        return {key: (d.result, False if isinstance(d.result, _Expired) else d.at >= dl.end)
                for (key, _), d in zip(jobs, done)}

    def fan_ssh(self, commands: dict[str, str], dl: _Deadline, cap: float = CALL_SECONDS):
        """fan of one ssh per role (role -> command)."""
        return self.fan([(r, ssh_argv(self.c, self.ips[r], cmd)) for r, cmd in commands.items()],
                        dl, cap)

    def polls(self, commands: dict[str, str], dl: _Deadline,
              why: dict[str, str]) -> dict[str, CompletedProcess[str]]:
        """One round of poll calls, at once, bounded by the deadline: role ->
        answer, for the roles that answered in time with exit 0 (why[role]
        says why not for the others). A late answer does not count."""
        out = {}
        for role, (r, late) in self.fan_ssh(commands, dl, POLL_CALL_SECONDS).items():
            if isinstance(r, _Expired):
                why.setdefault(role, "no time left")
            elif isinstance(r, Exception):
                why[role] = _why(r)
            elif late:
                why[role] = "answered after the deadline"
            elif r.returncode != 0:
                why[role] = f"exited {r.returncode}: {tail(r.stdout + r.stderr, 3)}"
            else:
                out[role] = r
        return out

    @staticmethod
    def _failure(what: str, r: CompletedProcess[str] | Exception) -> str | None:
        """Why one fanned call failed, or None."""
        if isinstance(r, _Expired):
            return f"{what}: {r}"
        if isinstance(r, Exception):
            return f"{what}: {_why(r)}"
        if r.returncode != 0:
            return f"{what} exited {r.returncode}: {tail(r.stdout + r.stderr)}"
        return None

    # -- steps 1-7 --

    def drive(self) -> None:
        self.phase("setup")
        dl = _Deadline(SETUP_SECONDS, "setup")
        (self.out / "host-facts").mkdir(exist_ok=True)
        restart = restart_command()
        lines = [f for role, (r, _) in self.fan_ssh({r: restart for r in self.ips}, dl).items()
                 if (f := self._failure(f"restart on {role}", r))]
        if lines:
            raise _Failed(*lines)
        jobs = [(role, scp_from_argv(self.c, ip, HOST_FACTS,
                                     self.out / "host-facts" / f"{role}.json"))
                for role, ip in self.ips.items()]
        lines = [f for role, (r, _) in self.fan(jobs, dl).items()
                 if (f := self._failure(f"{role}: host facts", r))]
        if lines:
            raise _Failed(*lines)
        lines = []
        for role in self.ips:
            facts = json.loads((self.out / "host-facts" / f"{role}.json").read_text())
            nic = facts.get("nic")
            if isinstance(nic, str) and nic:
                self.nics[role] = nic
            # taskset -c 0-(K-1) silently uses the CPUs a host has: a point
            # on a smaller host would be charted as K cores it never had.
            cpus = lscpu_cpus(facts.get("lscpu"))
            if role in self.servers and (cpus is None or cpus < self.p.k):
                lines.append(f"{role}: K = {self.p.k} needs {self.p.k} CPUs; the host has "
                             f"{cpus if cpus is not None else 'an unknown number of'} (lscpu)")
        if lines:
            raise _Failed(*lines)
        sent = _wall()
        res = self.fan_ssh({r: f"mkdir -p {self.dir} && date +%s.%N && chronyc -c tracking"
                            for r in self.ips}, dl)
        got = _wall()
        lines = []
        for role, (r, _) in res.items():
            if (f := self._failure(f"{role}: mkdir {self.dir}", r)):
                lines.append(f)
                continue
            out = r.stdout.strip().splitlines()
            try:  # the host's clock, against the middle of our call
                self.offsets[role] = float(out[0]) - (sent + got) / 2
            except (IndexError, ValueError):
                lines.append(f"{role}: cannot read its clock: {tail(r.stdout, 3)!r}")
                continue
            sync = _chrony_tracking(out[1] if len(out) > 1 else "")
            if sync is None:
                lines.append(f"{role}: cannot read its clock sync (chronyc -c tracking)")
                continue
            self.clocks[role] = sync
            leap, off = sync["leap"], sync["offset_s"]
            if leap not in CHRONY_SYNCED:
                lines.append(f"{role}: clock not synchronised (chrony: {leap})")
            elif not sync["amazon_time_sync_selected"]:
                lines.append(f"{role}: clock source is not Amazon Time Sync")
            elif abs(off) > CLOCK_OFFSET_LIMIT_S:
                lines.append(f"{role}: clock offset {off * 1000:.1f} ms is outside "
                             f"±{CLOCK_OFFSET_LIMIT_S * 1000:g} ms")
        if lines:
            raise _Failed(*lines)

        self.phase("ready")
        dl = _Deadline(READY_TIMEOUT, "ready")
        self._start({role: server_argv(self.s, self.p, self.id, role, h["private_ip"])
                     for role, h in self.servers.items()}, dl)
        self._wait_ready(dl)
        self.phase("ena")
        self.ena["before"] = self._read_ena(_Deadline(ENA_SECONDS, "ENA"))
        self.phase("loads")
        dl = _Deadline(load_limit(self.s) + LOAD_WAIT_SLACK_S, "load")
        addrs = [h["private_ip"] for h in self.servers.values()]
        self.loads_started = True
        # Every load begins its warm-up at start_at (on the load hosts' clock),
        # so the M windows line up: the starts below run at once and take
        # far less than LOAD_START_MARGIN_S.
        offset = statistics.median(self.offsets[r] for r in self.loads)
        start_at = round(_wall() + offset + LOAD_START_MARGIN_S, 3)
        self._start({role: load_argv(self.s, self.p, self.id, role, addrs, start_at)
                     for role in self.loads}, dl)
        self.start_lead_s = round(start_at - (_wall() + offset), 3)
        self._wait_loads(dl)

    def _start(self, argvs: dict[str, list[str]], dl: _Deadline) -> None:
        """Start the units (role -> systemd-run argv) at once."""
        if dl.passed():
            raise _Failed(*(f"{role}: not started: the {dl.what} deadline passed"
                            for role in argvs))
        self.attempted += list(argvs)
        lines = []
        for role, (r, _) in self.fan_ssh({r: shlex.join(a) for r, a in argvs.items()},
                                         dl).items():
            if isinstance(r, _Expired):
                lines.append(f"{role}: not started: the {dl.what} deadline passed")
            elif (f := self._failure(f"{role}: systemd-run", r)):
                lines.append(f)
            else:
                self.started.append(role)
        if lines:
            raise _Failed(*lines)

    def _wait_ready(self, dl: _Deadline) -> None:
        """Poll every server each round until one round in which every
        server answered in time, active and with its ready line. A failed or
        inactive unit, in any round, fails the point at once."""
        why: dict[str, str] = {}
        while True:
            confirmed = set()
            answers = self.polls({role: _ready_check(unit_name(self.id, role),
                                                     f"{self.dir}/server.jsonl")
                                  for role in self.servers}, dl, why)
            for role, cp in answers.items():
                state, _, flag = cp.stdout.strip().partition(" ")
                if state in ("failed", "inactive"):
                    raise _Failed(f"{role}: server unit {state} during the ready wait")
                if state == "active" and flag == "ready":
                    confirmed.add(role)
                else:
                    why[role] = f"unit {state or 'unknown'}, no ready line"
            if len(confirmed) == len(self.servers):
                return
            if not dl.passed():
                _sleep(min(POLL_SECONDS, max(0.0, dl.end - _clock())))
            if dl.passed():  # the servers this last round did not confirm
                raise _Failed(*(f"{role}: server not ready after {READY_TIMEOUT} s "
                                f"({why.get(role, 'no answer')})"
                                for role in self.servers if role not in confirmed))

    def _wait_loads(self, dl: _Deadline) -> None:
        pending = list(self.loads)
        why: dict[str, str] = {}
        while True:
            answers = self.polls({role: _active_state(unit_name(self.id, role))
                                  for role in pending}, dl, why)
            for role, cp in answers.items():
                state = cp.stdout.strip()
                if state in ("inactive", "failed"):
                    pending.remove(role)
                else:
                    why[role] = state or "unknown"
            if not pending:
                return
            if dl.passed():
                raise _Failed(*(f"{role}: load unit still running at the deadline "
                                f"({why.get(role, 'no answer')})" for role in pending))
            _sleep(min(POLL_SECONDS, max(0.0, dl.end - _clock())))

    def _read_ena(self, dl: _Deadline) -> dict[str, dict]:
        out: dict[str, dict] = {r: {"error": "no nic in host facts"} for r in self.ips
                                if not self.nics.get(r)}
        res = self.fan_ssh({r: f"ethtool -S {shlex.quote(self.nics[r])}" for r in self.ips
                            if self.nics.get(r)}, dl, POLL_CALL_SECONDS)
        for role, (r, _) in res.items():  # diagnostics only: never fails the point
            if isinstance(r, Exception):
                out[role] = {"error": _why(r)}
            else:
                out[role] = (parse_ethtool_stats(r.stdout) if r.returncode == 0 else
                             {"error": f"ethtool exited {r.returncode}: "
                                       f"{tail(r.stdout + r.stderr, 3)}"})
        return {r: out[r] for r in self.ips}

    # -- steps 8-9 --

    def collect(self, errors: list[str]) -> None:
        """Steps 8-9, all within COLLECT_SECONDS, each step at once on every
        host. A call that would start after it is recorded as skipped; the
        local steps (ena.json, summary) always run."""
        self.phase("collect")
        dl = _Deadline(COLLECT_SECONDS, "collection")
        skipped = "skipped: the collection deadline passed"

        def step(what: str, fn) -> None:
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - recorded; the point fails
                errors.append(f"collect {what}: {_why(e)}")

        def fanned(what: str, jobs: list[tuple[str, list[str]]], ok=None) -> set[str]:
            """Run jobs ((role, argv)); record each failure as "collect
            <role> <what>"; ok(role, cp) checks an answer (raise to fail).
            The roles that succeeded."""
            good = set()
            for role, (r, _) in self.fan(jobs, dl).items():
                if isinstance(r, _Expired):
                    errors.append(f"collect {role} {what}: {skipped}")
                elif isinstance(r, Exception):
                    errors.append(f"collect {role} {what}: {_why(r)}")
                else:
                    try:
                        if ok is not None:
                            ok(role, r)
                        good.add(role)
                    except Exception as e:  # noqa: BLE001 - recorded
                        errors.append(f"collect {role} {what}: {_why(e)}")
            return good

        def ssh_jobs(commands: dict[str, str]) -> list[tuple[str, list[str]]]:
            return [(r, ssh_argv(self.c, self.ips[r], cmd)) for r, cmd in commands.items()]

        def rc_ok(*codes: int):
            def check(role, cp):
                if cp.returncode not in codes:
                    raise RuntimeError(f"exited {cp.returncode}: {tail(cp.stdout + cp.stderr)}")
            return check

        if self.loads_started:
            if dl.passed():
                errors.append(f"collect ena: {skipped}")
            else:
                step("ena", lambda: self.ena.__setitem__("after", self._read_ena(dl)))
        # 5: the unit is gone (exited and unloaded)
        fanned("stop", ssh_jobs({r: f"sudo systemctl stop {unit_name(self.id, r)}.service"
                                 for r in self.started if r in self.servers}), rc_ok(0, 5))
        try:
            def unit(role, cp):
                self.units[role] = (_parse_show(cp.stdout) if cp.returncode == 0 else
                                    {"Result": "unknown", "ExecMainStatus": None})
            fanned("units", ssh_jobs({r: _unit_result(unit_name(self.id, r))
                                      for r in self.started}), unit)
        finally:
            step("units.json", lambda: (self.out / "units.json").write_text(
                json.dumps(self.units, indent=2) + "\n"))
        reset = f"sudo systemctl reset-failed {shlex.quote(unit_name(self.id, '*'))}"
        fanned("reset-failed", ssh_jobs({r: reset for r in dict.fromkeys(self.attempted)}))
        (self.out / "sar").mkdir(exist_ok=True)
        roles = fanned("sar", ssh_jobs({r: "sudo systemctl stop whitney-sar.service"
                                        for r in self.ips}), rc_ok(0))

        def sadf(role, cp):
            rc_ok(0)(role, cp)
            (self.out / "sar" / f"{role}.csv").write_text(cp.stdout)
        roles = fanned("sar", ssh_jobs({r: SADF_DEV.format(path=SAR_BIN) for r in roles}), sadf)
        fanned("sar", [(r, scp_from_argv(self.c, self.ips[r], SAR_BIN,
                                         self.out / "sar" / f"{r}.bin")) for r in roles],
               rc_ok(0))
        files = [(role, remote, local) for role in self.started
                 for remote, local in self._files(role)]
        for (role, remote, _), (r, _) in zip(files, self.fan(
                [(f"{role} {remote}", scp_from_argv(self.c, self.ips[role],
                                                    f"{self.dir}/{remote}", self.out / local))
                 for role, remote, local in files], dl).values()):
            if isinstance(r, _Expired):
                errors.append(f"collect {role} {remote}: {skipped}")
            elif (f := self._failure(f"collect {role} {remote}", r)):
                errors.append(f)
        if self.ena:
            step("ena.json", self._write_ena)
        if self.loads_started:
            step("summary", lambda: self._summary(errors))

    def _files(self, role: str) -> list[tuple[str, str]]:
        if role in self.servers:
            return [("server.jsonl", f"server-{role}.jsonl"), ("server.err", f"server-{role}.err")]
        return [("load.json", f"load-{role}.json"), ("load.err", f"load-{role}.err")]

    def _write_ena(self) -> None:
        before, after = self.ena.get("before", {}), self.ena.get("after", {})
        doc = {"before": before, "after": after,
               "delta": {r: ena_delta(before.get(r, {}), after.get(r, {})) for r in self.ips}}
        (self.out / "ena.json").write_text(json.dumps(doc, indent=2) + "\n")

    def _read(self, name: str) -> str | None:
        f = self.out / name
        return f.read_text() if f.is_file() else None

    def _summary(self, errors: list[str]) -> None:
        servers = {r: _jsonl(t) for r in self.started if r in self.servers
                   if (t := self._read(f"server-{r}.jsonl")) is not None}
        loads = {r: json.loads(t) for r in self.started if r in self.loads
                 if (t := self._read(f"load-{r}.json")) and t.strip()}
        sar = {r: parse_sadf_dev(t) for r in self.ips
               if (t := self._read(f"sar/{r}.csv")) is not None}
        results = {r: self.units.get(r, {}).get("Result", "unknown") for r in self.started}
        errors += point_failures(servers, loads, results, sar, self.nics)
        window = measurement_window(loads)
        addrs = {r: f"{h['private_ip']}:{AUTH_PORT}" for r, h in self.servers.items()}
        before, after = self.ena.get("before", {}), self.ena.get("after", {})
        ena = {r: ena_delta(before.get(r, {}), after.get(r, {})) for r in self.ips}
        doc = {"point": self.p._asdict(), "window": list(window) if window else None,
               **summarize_point(servers, loads, sar, self.nics, addrs, window, ena=ena)}
        (self.out / "summary.json").write_text(json.dumps(doc, indent=2) + "\n")

    def stderr_tails(self, errors: list[str]) -> list[str]:
        """The stderr tail of each started role an error names."""
        out = []
        for role in self.started:
            if not any(e.startswith(f"{role}: ") for e in errors):
                continue
            kind = "server" if role in self.servers else "load"
            text = self._read(f"{kind}-{role}.err")
            if text and text.strip():
                out.append(f"{role} stderr: {tail(text, 10)}")
        return out

    def write_timings(self) -> None:
        """timings.json: per phase, wall seconds and ssh/scp calls (numbers
        and phase names only)."""
        self.phase(None)
        doc = {"phases": {k: {"seconds": round(v["seconds"], 3), "calls": v["calls"]}
                          for k, v in self.phases.items()},
               "calls": sum(v["calls"] for v in self.phases.values()),
               "load_start_margin_s": LOAD_START_MARGIN_S,
               "load_start_lead_s": self.start_lead_s,
               "clock_offset_limit_s": CLOCK_OFFSET_LIMIT_S,
               "clocks": self.clocks}
        (self.out / "timings.json").write_text(json.dumps(doc, indent=2) + "\n")

    # -- cleanup --

    def cleanup(self) -> str | None:
        """Stop every unit of the point on every host where one was started
        (systemd-run sent), then check that none is still active, within
        CLEANUP_SECONDS in all; each step at once on every host. Returns why
        the units are not confirmed stopped, or None."""
        roles = list(dict.fromkeys(self.attempted))
        if not roles:
            return None
        self.phase("cleanup")
        dl = _Deadline(CLEANUP_SECONDS, "cleanup")
        problem: dict[str, str] = {}

        def calls(command: str, on: list[str]) -> dict[str, CompletedProcess[str]]:
            out = {}
            for role, (r, _) in self.fan_ssh({r: command for r in on}, dl,
                                             CLEANUP_SECONDS).items():
                if isinstance(r, _Expired):
                    problem.setdefault(role, f"no time left ({CLEANUP_SECONDS} s)")
                elif isinstance(r, Exception):
                    problem[role] = _why(r)
                else:
                    out[role] = r
            return out

        calls(_stop_all(self.id), roles)
        pending = list(roles)
        while True:
            for role, cp in calls(_still_active(self.id), pending).items():
                active = cp.stdout.split()
                if cp.returncode != 0:
                    problem[role] = (f"unit check exited {cp.returncode}: "
                                     f"{tail(cp.stdout + cp.stderr, 3)}")
                elif active:
                    problem[role] = f"still active: {', '.join(active)}"
                else:
                    pending.remove(role)
            if not pending or dl.passed():
                break
            _sleep(min(POLL_SECONDS, max(0.0, dl.end - _clock())))
        if not pending:
            return None
        return ("cluster dirty: units not confirmed stopped: "
                + "; ".join(f"{r}: {problem.get(r, 'unconfirmed')}" for r in pending))


def auth_once(s: Scenario, cluster: Cluster, p: AuthPoint, rep: int, out_dir: Path,
              ex: Exec) -> RunResult:
    """Run one auth point on the cluster's first N auth and M authload hosts
    and fill out_dir (the run dir; its name is the point id).

    A point failure (a server that never gets ready or dies, a failed load
    unit, an invalid measurement, an exception while summarizing) is a failed
    run: the result and status.json say "failed" with the error, and the
    units are stopped. ClusterDirty, after status.json is written, when the
    units cannot be confirmed stopped. An interrupt (Ctrl-C, SIGTERM, SIGHUP)
    writes a failed status with the reason, stops the units, and is raised
    again.
    """
    started = _now()
    out_dir.mkdir(parents=True, exist_ok=True)
    _log(f"auth point n={p.n} k={p.k} m={p.m} rep={rep} -> {out_dir}")
    pt = _Point(s, cluster, p, out_dir, ex)
    errors: list[str] = []
    interrupt: BaseException | None = None
    dirty: str | None = None
    try:
        try:
            pt.drive()
        except _Failed as e:
            pt.exc = e
            errors += e.lines
        except Exception as e:  # noqa: BLE001 - any failure is a failed point
            pt.exc = e
            errors.append(redact(str(e) or type(e).__name__))
        try:
            pt.collect(errors)
            errors += pt.stderr_tails(errors)
        except Exception as e:  # noqa: BLE001 - collect catches per step; never lose a point
            errors.append(f"collect: {redact(str(e) or type(e).__name__)}")
    except BaseException as e:  # Ctrl-C, SIGTERM, SIGHUP
        interrupt = e
        _log(f"auth point {out_dir.name}: {interrupt_reason(e)}; stopping its units")
        _write_status_safely(out_dir, "failed", interrupt_reason(e), started)
        raise
    finally:
        # Always, and before any later point: stop and check the units.
        try:
            dirty = pt.cleanup()
        except Exception as e:  # noqa: BLE001 - an unconfirmed cleanup is a dirty cluster
            dirty = f"cluster dirty: cleanup failed: {redact(str(e) or type(e).__name__)}"
        except BaseException:
            if interrupt is None:  # a first interrupt, during the cleanup
                raise
            dirty = "cluster dirty: cleanup skipped: interrupted again"
        if interrupt is not None and dirty:
            _write_status_safely(out_dir, "failed", f"{interrupt_reason(interrupt)}\n{dirty}",
                                 started)
        try:
            pt.write_timings()
        except Exception as e:  # noqa: BLE001 - diagnostics only
            _log(f"cannot write {out_dir / 'timings.json'}: {e}")
    if dirty:
        errors.append(dirty)
    error = redact("\n".join(errors)) if errors else None
    status: Literal["ok", "failed"] = "failed" if errors else "ok"
    _log(f"auth point n={p.n} k={p.k} m={p.m} rep={rep}: {status}")
    if dirty:
        _write_status_safely(out_dir, "failed", error, started)
        raise ClusterDirty(dirty) from pt.exc
    write_status(out_dir, status, error, started, _now())
    return RunResult(out_dir, status, error)


def _write_status_safely(out_dir: Path, status: str, error: str | None, started: str) -> None:
    """write_status for the interrupt and ClusterDirty paths: a failed write
    is logged and never replaces the exception on its way out."""
    try:
        write_status(out_dir, status, error, started, _now())
    except Exception as e:  # noqa: BLE001 - keep the interrupt or ClusterDirty
        _log(f"cannot write {out_dir / 'status.json'}: {e}")
