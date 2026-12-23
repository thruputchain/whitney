"""Sweeps: repetitions of a fresh max-size cluster, every N (and exec core
count) in random order. For kind auth, every [N, K, M] point in random order.

Also the single-host layout: all roles on one host, pinned by cpu_layout.
"""
from __future__ import annotations

import json
import math
import random
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from whitney.auth_run import ClusterDirty, auth_once, checkout_state
from whitney.awscreds import prepare_aws
from whitney.build import ensure_build, load_archive, upload_archive
from whitney.config import AuthPoint, Scenario, ScenarioError, auth_cluster_size, auth_points
from whitney.metrics import metrics_port
from whitney.remote import close_ssh_control, open_ssh_control
from whitney.infra import (CapacityError, DestroyError, LaunchTimeout, apply_cluster,
                           destroy_cluster, destroy_command, new_tofu_workdir,
                           require_placement)
from whitney.proc import Exec, redact
from whitney.run import (BIN_DIR, CONTROL_PORT, WORK_ROOT, RunOptions, RunResult, _log, _now,
                         add_cleanup, interrupt_reason, new_run_dir, read_status, run_once,
                         write_run_inputs, write_status, write_text_atomic)

# vCPU count per single-host instance type (AWS instance type docs). Add a
# row to support another type.
INSTANCE_CPUS = {
    "m8a.large": 2, "m8a.xlarge": 4, "m8a.2xlarge": 8, "m8a.48xlarge": 192,
    "r8a.large": 2, "r8a.xlarge": 4, "r8a.16xlarge": 64,
    "x8aedz.large": 2, "x8aedz.xlarge": 4, "x8aedz.12xlarge": 48,
}


def parse_cpus(value: str) -> set[int]:
    """Parse a comma list of `a-b` or `a` into a set of CPU numbers."""
    cpus: set[int] = set()
    for part in value.split(","):
        lo, sep, hi = part.strip().partition("-")
        try:
            a = int(lo)
            b = int(hi) if sep else a
        except ValueError:
            raise ScenarioError(f"cpu_layout: bad CPU range {value!r}") from None
        if a < 0 or b < a:
            raise ScenarioError(f"cpu_layout: bad CPU range {value!r}")
        cpus.update(range(a, b + 1))
    return cpus


def _role_names(s: Scenario, n: int) -> list[str]:
    """Control-port order: event, db, indexer (if on), exec0..exec{n-1}."""
    return ["event", "db", *(["indexer"] if s.indexer else []), *(f"exec{i}" for i in range(n))]


def validate_cpu_layout(s: Scenario, n: int) -> dict[str, set[int]]:
    """Check cpu_layout for a run with n execs. Returns role -> CPU set."""
    inst = s.instance_types["single"]
    if inst not in INSTANCE_CPUS:
        raise ScenarioError(f"cpu_layout: unknown CPU count for instance type {inst}")
    top = INSTANCE_CPUS[inst] - 1
    cpus: dict[str, set[int]] = {}
    for role in ["runner", *_role_names(s, n)]:
        if role not in s.cpu_layout:
            raise ScenarioError(f"cpu_layout needs {role}")
        cpus[role] = parse_cpus(s.cpu_layout[role])
        if max(cpus[role]) > top:
            raise ScenarioError(f"cpu_layout {role} is outside 0-{top}: {s.cpu_layout[role]}")
    seen: dict[int, str] = {}
    for role, cs in cpus.items():
        for c in sorted(cs):
            if c in seen:
                raise ScenarioError(f"cpu_layout overlaps: {seen[c]} and {role} both use CPU {c}")
            seen[c] = role
    return cpus


def single_host_roles(s: Scenario, ip: str, n: int | None = None) -> dict:
    """roles.json document with every role on one host (n defaults to max(n_list))."""
    n = max(s.n_list) if n is None else n
    validate_cpu_layout(s, n)

    def role(i: int, name: str) -> dict:
        return {"host": ip, "control_port": CONTROL_PORT + i,
                "metrics_port": metrics_port(name, single_host=True),
                "work_dir": f"{WORK_ROOT}/{name}", "cpu_affinity": s.cpu_layout[name]}

    named = {name: role(i, name) for i, name in enumerate(_role_names(s, n))}
    return {
        "bin_dir": BIN_DIR,
        "runner_bind_ip": ip,
        "event": named["event"],
        "db": named["db"],
        "indexer": named.get("indexer"),
        "execs": [named[f"exec{i}"] for i in range(n)],
    }


def runner_cpus(s: Scenario) -> str | None:
    return s.cpu_layout["runner"] if s.single_host else None


# Planning values for an auth cluster: 1.5 min create + 0.7 min destroy +
# 7 points x 1.25 min = about
# 11 min per cluster (the shipped 6 points take about 10 min; 11 is kept as a
# conservative budget guard). The budget never expects a rep to cost less than the
# cluster value, nor a point less than the point value (or the longest
# point so far in the sweep).
AUTH_PLAN_CLUSTER_MINUTES = 11
AUTH_PLAN_POINT_MINUTES = 1.25
AUTH_PLAN_DESTROY_MINUTES = 0.7  # reserved by each point check

# Spend is wall time: a cluster bills while this machine sleeps, and
# time.monotonic does not count a suspend. An indirection for tests.
_clock = time.time


class BudgetExceeded(RuntimeError):
    """The next repetition would take the sweep past --budget-usd."""


def plan_sweep(s: Scenario, seed: int) -> list[list]:
    """One shuffled copy of n_list per repetition. With exec_cores, one
    shuffled copy of every [N, K] pair of n_list × exec_cores instead. For
    kind auth, one shuffled copy of auth_points ([N, K, M] each)."""
    rng = random.Random(seed)
    plan = []
    for _ in range(s.repetitions):
        if s.kind == "auth":
            order: list = [list(p) for p in auth_points(s)]
        elif s.exec_cores:
            order = [[n, k] for n in s.n_list for k in s.exec_cores]
        else:
            order = list(s.n_list)
        rng.shuffle(order)
        plan.append(order)
    return plan


def _n_cores(item) -> tuple[int, int | None]:
    """A plan item (N, or [N, K]) as (N, K or None)."""
    return (item, None) if isinstance(item, int) else (item[0], item[1])


def _check_budget_args(budget_usd: float | None, usd_per_instance_hour: float | None) -> None:
    if (budget_usd is None) != (usd_per_instance_hour is None):
        raise ScenarioError("--budget-usd and --usd-per-instance-hour go together")
    for name, v in (("--budget-usd", budget_usd),
                    ("--usd-per-instance-hour", usd_per_instance_hour)):
        if v is not None and not (math.isfinite(v) and v > 0):
            raise ScenarioError(f"{name} must be a positive number, got {v}")


def sweep(s: Scenario, opts: RunOptions, ex: Exec, seed: int | None = None,
          command: list[str] | None = None, *, budget_usd: float | None = None,
          usd_per_instance_hour: float | None = None) -> list[RunResult]:
    """Run every repetition on its own fresh max-size cluster.

    Run dirs go under <opts.results_root>/<stamp>-<name>-<ref>-sweep/, with
    sweep.json beside them. A failed run is recorded and the sweep goes on.
    Each run is in sweep.json from its start ("running"). If the sweep stops
    early (interrupt, destroy failure), the run in progress is recorded as
    failed and sweep.json gets "aborted": true and the reason.

    kind auth: each point runs auth_once on a cluster sized by
    auth_cluster_size. ClusterDirty ends the repetition: its other points
    are recorded as failed, not run, the cluster is destroyed, and the sweep
    goes on with the next repetition.

    budget_usd (auth only, with usd_per_instance_hour; not with --keep):
    sweep.json records each cluster's hosts and create-to-destroy wall time.
    Before each repetition: the spend so far plus the larger of the last
    cluster's cost and the plan's (AUTH_PLAN_CLUSTER_MINUTES). Before each
    point on a live cluster: the spend so far, the cluster's cost so far,
    one more point (the longer of AUTH_PLAN_POINT_MINUTES and the longest
    point of the sweep) and its destroy (AUTH_PLAN_DESTROY_MINUTES). Either
    above budget_usd stops the sweep (the live cluster is destroyed):
    "aborted": true, reason "budget", and BudgetExceeded. Points of a rep
    whose apply failed are recorded failed without a budget check.
    An auth sweep keeps a cluster (--keep) only after a repetition that ended
    without an interrupt and without ClusterDirty: an interrupted or dirty
    auth cluster is always destroyed.
    """
    auth = s.kind == "auth"
    _check_budget_args(budget_usd, usd_per_instance_hour)
    if budget_usd is not None and not auth:
        raise ScenarioError("--budget-usd is for auth sweeps (kind = \"auth\")")
    if budget_usd is not None and opts.keep:
        raise ScenarioError("--keep cannot go with --budget-usd: a kept cluster goes on "
                            "costing after the sweep")
    if auth and opts.remote_write is not None:
        raise ScenarioError("remote-write metrics are not supported for kind auth "
                            "(no Vector on auth hosts)")
    require_placement(s)
    if s.single_host:
        validate_cpu_layout(s, max(s.n_list))
    seed = secrets.randbits(32) if seed is None else seed
    plan = plan_sweep(s, seed)
    creds = prepare_aws(opts.aws_creds, s.region, opts.cache, ex,
                        max_lifetime_minutes=opts.max_lifetime_minutes)
    archive = (load_archive(opts.archive, s, ex) if opts.archive
               else ensure_build(s, opts.cache, ex, arch=opts.arch))
    checkout = checkout_state() if auth else None
    now = datetime.now(timezone.utc)
    root = opts.results_root / f"{now:%Y%m%d-%H%M}-{s.name}-{s.hogd_ref}-sweep"
    root.mkdir(parents=True)
    doc = {"seed": seed, "order": plan, "scenario": s.name, "hogd_ref": s.hogd_ref,
           "archive_sha256": archive.sha256, "aborted": False, "abort_reason": None,
           "cleanup": [], "runs": []}
    hosts = sum(auth_cluster_size(s)) if auth else 0
    budget: dict | None = None
    rate = 0.0  # $ per second of one cluster
    spent = 0.0  # full precision; sweep.json gets it rounded
    last_cost: float | None = None
    point_s = AUTH_PLAN_POINT_MINUTES * 60
    if budget_usd is not None:
        budget = doc["budget"] = {"usd": budget_usd, "usd_per_instance_hour": usd_per_instance_hour,
                                  "spent_usd": 0.0, "clusters": []}
        rate = hosts * usd_per_instance_hour / 3600

    def save() -> None:
        write_text_atomic(root / "sweep.json", json.dumps(doc, indent=2) + "\n")

    save()
    results: list[RunResult] = []
    n_exec = 0 if auth else max(s.n_list)  # apply_cluster sizes an auth cluster itself
    command = command or ["whitney", "sweep"]
    try:
        for rep, order in enumerate(plan, start=1):
            if budget is not None:
                nxt = max(last_cost or 0.0, rate * AUTH_PLAN_CLUSTER_MINUTES * 60)
                if spent + nxt > budget_usd:
                    budget["stopped_before_rep"] = rep
                    raise BudgetExceeded(f"budget: stopped before rep {rep}: spent ${spent:.2f} "
                                         f"+ ${nxt:.2f} > ${budget_usd:.2f}")
            _log(f"repetition {rep}/{len(plan)}: order {order}")
            cluster = None
            workdir = new_tofu_workdir(opts.cache / "clusters", f"{root.name}-r{rep}")
            apply_error = None
            dirty = False
            ssh_cluster = None  # the cluster whose ssh masters to close
            created = _clock()
            try:
                try:
                    url = upload_archive(archive, opts.bucket, ex, region=s.region)
                    cluster = apply_cluster(
                        s, n_exec, url, archive.sha256, workdir, ex,
                        ssh_key_name=opts.ssh_key_name, operator_cidrs=opts.operator_cidrs,
                        max_lifetime_minutes=opts.max_lifetime_minutes,
                        ssh_identity=opts.ssh_identity, tofu_env=creds.tofu_env,
                        instance_create_timeout=opts.instance_create_timeout,
                        apply_timeout=opts.apply_timeout, remote_write=opts.remote_write)
                except Exception as e:  # noqa: BLE001 - recorded as failed runs
                    apply_error = redact(str(e) or type(e).__name__)
                    if not isinstance(e, (CapacityError, LaunchTimeout)):  # keep prefix
                        apply_error = f"cluster apply failed: {apply_error}"
                if auth and cluster is not None:
                    try:  # one ssh connection per host for the points' many calls
                        ssh_cluster = cluster
                        open_ssh_control(cluster)
                    except Exception as e:  # noqa: BLE001 - the points need it: not run
                        cluster = None
                        apply_error = f"ssh control failed: {redact(str(e) or type(e).__name__)}"
                for item in order:
                    if budget is not None and cluster is not None:
                        now_spent = spent + (_clock() - created) * rate
                        point, teardown = point_s * rate, AUTH_PLAN_DESTROY_MINUTES * 60 * rate
                        if now_spent + point + teardown > budget_usd:
                            budget.update(stopped_in_rep=rep, stopped_before_point=item)
                            raise BudgetExceeded(
                                f"budget: stopped in rep {rep} before point {item}: spent "
                                f"${now_spent:.2f} + ${point:.2f} + ${teardown:.2f} to destroy "
                                f"> ${budget_usd:.2f}")
                    if auth:
                        p = AuthPoint(*item)
                        run_dir = new_run_dir(root, s, p.n, rep, cores=p.k, m=p.m)
                        entry = {"run_dir": run_dir.name, "n": p.n, "cores": p.k, "m": p.m,
                                 "rep": rep, "status": "running"}
                        go = (lambda c, p=p, run_dir=run_dir:
                              auth_once(s, c, p, rep, run_dir, ex))
                    else:
                        n, cores = _n_cores(item)
                        run_dir = new_run_dir(root, s, n, rep, cores=cores)
                        entry = {"run_dir": run_dir.name, "n": n, "cores": cores, "rep": rep,
                                 "status": "running"}
                        go = (lambda c, n=n, cores=cores, run_dir=run_dir: run_once(
                            s, c, n, rep, run_dir, ex, runner_timeout=opts.runner_timeout,
                            remote_write=opts.remote_write, cores=cores))
                    doc["runs"].append(entry)
                    save()
                    point_start = _clock()
                    try:
                        results.append(_one(s, cluster, apply_error, run_dir, archive, command,
                                            creds.record(), go, checkout))
                    except ClusterDirty as e:  # auth_once wrote the failed status
                        results.append(RunResult(run_dir, "failed", redact(str(e))))
                        cluster, apply_error = None, f"not run: cluster dirty after {run_dir.name}"
                        dirty = True
                        _log(f"{e}: the rest of repetition {rep} is not run")
                    if budget is not None:
                        point_s = max(point_s, _clock() - point_start)
                    entry["status"] = results[-1].status
                    save()
            finally:
                # An interrupted auth repetition never keeps its cluster: its
                # units may still run, wherever the interrupt landed (closing
                # the masters included). Read before the cleanup, so that no
                # error in it can hide one.
                interrupted = auth and _unwinding_interrupt()
                try:
                    try:  # first, so an interrupt here still reaches the destroy below
                        if ssh_cluster is not None:
                            try:
                                close_ssh_control(ssh_cluster, ex)
                            except Exception as e:  # noqa: BLE001 - cleanup only
                                _log(f"cannot close the ssh masters: {e}")
                    finally:
                        interrupted = interrupted or (auth and _unwinding_interrupt())
                        if opts.keep and not dirty and not interrupted:
                            _log("--keep: cluster left up. Destroy it with: "
                                 f"{destroy_command(workdir, creds.tofu_env)}")
                        else:
                            notes: list[str] = []
                            try:
                                notes = destroy_cluster(workdir, ex, creds.tofu_env, region=s.region)
                            except DestroyError as e:
                                notes = e.notes
                                raise
                            finally:
                                doc["cleanup"] += [{"rep": rep, "note": redact(n)} for n in notes]
                                for entry in doc["runs"]:
                                    if entry["rep"] == rep:
                                        add_cleanup(root / entry["run_dir"], notes)
                                save()
                finally:
                    if budget is not None:
                        secs = _clock() - created
                        last_cost = secs * rate
                        spent += last_cost
                        budget["clusters"].append({"rep": rep, "hosts": hosts,
                                                   "seconds": round(secs, 1),
                                                   "usd": round(last_cost, 2)})
                        budget["spent_usd"] = round(spent, 2)
                        save()
    except BaseException as e:
        doc["aborted"] = True
        doc["abort_reason"] = ("budget" if isinstance(e, BudgetExceeded) else
                               interrupt_reason(e) if not isinstance(e, Exception)
                               else redact(str(e) or type(e).__name__))
        for entry in doc["runs"]:
            if entry["status"] == "running":
                entry["status"] = _status_of(root / entry["run_dir"])
        raise
    finally:
        save()
    return results


def _unwinding_interrupt() -> bool:
    """In a finally: whether an interrupt (KeyboardInterrupt, Terminated: not
    an Exception) is on its way out."""
    e = sys.exception()
    return e is not None and not isinstance(e, Exception)


def _status_of(run_dir: Path) -> str:
    """The status a stopped run left in status.json, or failed without a good one."""
    return read_status(run_dir) or "failed"


def _one(s, cluster, apply_error, run_dir, archive, command, aws, go,
         checkout=None) -> RunResult:
    """One run of a sweep: write its inputs, then go(cluster) (run_once or
    auth_once), or a failed run when there is no cluster (apply_error)."""
    started = _now()
    try:
        write_run_inputs(run_dir, s, archive, command, aws=aws, checkout=checkout)
        if cluster is None:
            write_status(run_dir, "failed", apply_error, started, started)
            return RunResult(run_dir, "failed", apply_error)
        return go(cluster)
    except ClusterDirty:  # the sweep stops using the cluster
        raise
    except Exception as e:  # noqa: BLE001 - run_once should not raise, but never drop a run
        error = redact(str(e) or type(e).__name__)
        write_status(run_dir, "failed", error, started, _now())
        return RunResult(run_dir, "failed", error)
    except BaseException as e:  # Ctrl-C, SIGTERM, SIGHUP: record, then destroy
        try:
            if read_status(run_dir) is None:  # run_once writes its own; keep a good one
                write_status(run_dir, "failed", interrupt_reason(e), started, _now())
        except Exception as w:  # noqa: BLE001 - never replace the interrupt
            _log(f"cannot write {run_dir / 'status.json'}: {w}")
        raise
