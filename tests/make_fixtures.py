"""Helpers that write run dirs (used by tests and to regenerate tests/fixtures)."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from fakes import SCENARIO
from whitney.config import load_scenario


def scenario(tmp: Path, **kw):
    p = tmp / "s.toml"
    p.write_text(SCENARIO)
    return replace(load_scenario(p, []), **kw)


def trial(s, n: int, batch_size: int, block_index: int, tps: float,
          cores: int | None = None, procs: int = 1) -> dict:
    """One trials.jsonl row as whitney-runner writes it, consistent with s
    (procs hog-execs on each of the n exec hosts). The block's phases: 1%
    open, 4% close, the rest propose; the runner uses 10 cores."""
    txs = s.block_txs(n, cores)
    elapsed = round(txs * 1e9 / tps)
    open_ns, close_ns = elapsed // 100, elapsed // 25
    return {"nexec": n * procs, "batch_size": batch_size, "block_index": block_index,
            "warmup": block_index < s.warmup_blocks, "txs": txs,
            "elapsed_ns": elapsed, "tps": float(tps),
            "open_ns": open_ns, "exec_ns": elapsed - open_ns - close_ns, "close_ns": close_ns,
            "runner_cpu_ns": 10 * elapsed,
            "work_tx_hash": "00", "accounts": s.accounts, "experiment": s.experiment,
            "signature_scheme": s.signature_scheme}


def write_run(root: Path, name: str, s, *, status="ok", sha="a" * 64, tps=100.0,
              batch_size=1, warmup_tps=1.0, error=None, procs=1, l3=None) -> Path:
    """Write a run dir whose trials match s.

    procs: hog-execs per exec host (nexec = N × procs). l3: the L3 groups
    (cpuset lists) to record for each exec host in exec-setup.json; None
    writes no exec-setup.json.

    tps: the timed-block values for batch_size, one number (every timed
    block) or a list of s.timed_blocks values. Other batch sizes get 100.0
    per timed block. Warm-up blocks get warmup_tps.
    """
    d = root / name
    d.mkdir(parents=True)
    (d / "scenario.resolved.toml").write_text(s.to_toml())
    (d / "archive.sha256").write_text(sha + "\n")
    (d / "manifest.json").write_text("{}\n")
    (d / "command.txt").write_text("whitney: whitney run s.toml\n")
    m = re.search(r"-n(\d+)(?:-c(\d+))?-r\d+$", name)
    n, cores = int(m.group(1)), int(m.group(2)) if m.group(2) else None
    (d / "status.json").write_text(json.dumps(
        {"status": status, "error": error, "started_at": "2026-10-21T10:00:00Z",
         "finished_at": "2026-10-21T10:10:00Z"}))
    if l3 is not None:
        (d / "exec-setup.json").write_text(json.dumps(
            {f"exec{h}": {"l3": l3, "ports": {}} for h in range(n)}))
    if status == "ok":
        rows = []
        for b in s.batch_sizes:
            timed = tps if b == batch_size else 100.0
            if isinstance(timed, (int, float)):
                timed = [timed] * s.timed_blocks
            values = [warmup_tps] * s.warmup_blocks + list(timed)
            rows += [trial(s, n, b, i, t, cores, procs) for i, t in enumerate(values)]
        (d / "trials.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return d


# ---- auth run dirs ------------------------------------------------------------------

AUTH_T0 = 1_766_000_000  # epoch second of the first server report
AUTH_NIC = "ens5"
# Private details an EC2 auth run dir holds; none may reach a published file.
AUTH_ACCOUNT = "123456789012"
AUTH_BUCKET = f"whitney-runs-{AUTH_ACCOUNT}-us-west-2"
AUTH_PRIVATE = ("10.42.1.", "203.0.113.", "198.51.100.7", "ip-10-42-1-", AUTH_BUCKET,
                AUTH_ACCOUNT, "/home/alice", "alice-key")


def auth_scenario(tmp: Path, **kw):
    from fakes import AUTH_SCENARIO
    p = tmp / "auth.toml"
    p.write_text(AUTH_SCENARIO)
    return replace(load_scenario(p, []), **kw)


def _addr(role: str) -> tuple[str, str]:
    """(private IP, public IP) of a role: auth<i> and authload<j> never share one."""
    i = int(re.search(r"\d+$", role).group(0)) + (40 if role.startswith("authload") else 0)
    return f"10.42.1.{10 + i}", f"203.0.113.{10 + i}"


def write_auth_run(root: Path, name: str, s, *, status: str = "ok", tps: float = 1e6,
                   rx_bytes: float = 3660.0, us_per_tx: float = 30.0, load_cores: float = 10.0,
                   error: str | None = None, sha: str = "a" * 64, files: bool | None = None,
                   ena_out: int = 0) -> Path:
    """Write an auth run dir as auth_once and the sweep write it, with the
    private details of an EC2 run in it. tps: the point's total tx/s;
    rx_bytes: server rx bytes per tx (load tx bytes too); load_cores: CPU
    cores of each load host. files (default: status ok): write the hosts'
    files and summary.json (computed with summarize_point)."""
    from whitney.auth_summary import (ena_delta, measurement_window, parse_sadf_dev,
                                      summarize_point)
    from whitney.config import AuthPoint
    d = root / name
    d.mkdir(parents=True)
    n, k, m = (int(x) for x in re.search(r"-n(\d+)-c(\d+)-m(\d+)-r\d+$", name).groups())
    p = AuthPoint(n, k, m)
    (d / "scenario.resolved.toml").write_text(s.to_toml())
    (d / "archive.sha256").write_text(sha + "\n")
    (d / "manifest.json").write_text(json.dumps(
        {"hogd_ref": s.hogd_ref, "hogd_commit": "c" * 40, "whitney_commit": "d" * 40,
         "whitney_checkout": {"commit": "e" * 40, "dirty": False}}, indent=2) + "\n")
    (d / "command.txt").write_text(
        f"whitney: whitney sweep scenarios/{s.name}.toml --bucket {AUTH_BUCKET} "
        "--ssh-key-name alice-key --operator-cidr 198.51.100.7/32 "
        "--ssh-identity /home/alice/.ssh/id_ed25519\n")
    (d / "aws.json").write_text(json.dumps({"mode": "process", "caller": "user/alice"}) + "\n")
    (d / "status.json").write_text(json.dumps(
        {"status": status, "error": error, "started_at": "2026-12-18T10:00:00Z",
         "finished_at": "2026-12-18T10:01:00Z"}, indent=2) + "\n")
    if not (status == "ok" if files is None else files):
        return d
    servers = [f"auth{i}" for i in range(n)]
    loads = [f"authload{j}" for j in range(m)]
    (d / "host-facts").mkdir()
    (d / "sar").mkdir()
    gbps = tps * rx_bytes * 8 / 1e9  # all servers together; the loads send the same
    sar_text, server_lines, load_docs, ena = {}, {}, {}, {"before": {}, "after": {}}
    for role in servers + loads:
        private, public = _addr(role)
        host = "ip-" + private.replace(".", "-")
        (d / "host-facts" / f"{role}.json").write_text(json.dumps(
            {"role": role, "nic": AUTH_NIC, "public_ip": public,
             "uname": f"Linux {host} 7.0.0-1014-aws x86_64"}, indent=2) + "\n")
        rx = gbps / n if role in servers else 0.01
        tx = gbps / m if role in loads else 0.01
        kb = 1e9 / 8 / 1024
        sar_text[role] = "# hostname;interval;timestamp;IFACE;rxpck/s;txpck/s;rxkB/s;" \
            "txkB/s;rxcmp/s;txcmp/s;rxmcst/s;%ifutil\n" + "".join(
                f"{host};1;{AUTH_T0 + t};{AUTH_NIC};1;1;{rx * kb:.2f};{tx * kb:.2f};0;0;0;0\n"
                for t in range(45))
        (d / "sar" / f"{role}.csv").write_text(sar_text[role])
        (d / "sar" / f"{role}.bin").write_bytes(b"\x00sar " + host.encode())
        ena["before"][role] = {"bw_in_allowance_exceeded": 1, "bw_out_allowance_exceeded": 2,
                               "pps_allowance_exceeded": 3, "conntrack_allowance_exceeded": 0}
        ena["after"][role] = {**ena["before"][role],
                              "bw_out_allowance_exceeded": 2 + ena_out,
                              "pps_allowance_exceeded": 4}
    busy = tps / n * us_per_tx / 1e6
    for role in servers:
        lines = [{"event": "ready", "port": 7700, "unix_s": AUTH_T0}]
        lines += [{"event": "report", "wall_s": float(t), "cpu_s": busy * t,
                   "unix_s": AUTH_T0 + t} for t in range(1, 41)]
        lines.append({"event": "stop", "wall_s": 41.0, "cpu_s": busy * 41,
                      "unix_s": AUTH_T0 + 41})
        server_lines[role] = lines
        (d / f"server-{role}.jsonl").write_text(
            "".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))
        (d / f"server-{role}.err").write_text(f"listening on {_addr(role)[0]}:7700\n")
    addrs = {role: f"{_addr(role)[0]}:7700" for role in servers}
    for role in loads:
        doc = {"servers": list(addrs.values()), "txs": int(tps / m * 30), "failed_txs": 0,
               "seconds": 30.0, "txs_per_s": tps / m, "p50_us": 300.0, "p99_us": 900.0,
               "load_cpu_s": load_cores * 30, "abandoned": False, "error": "",
               "window_start_unix": AUTH_T0 + 5, "window_end_unix": AUTH_T0 + 35,
               "per_server": [{"server": a, "txs": int(tps / m / n * 30),
                               "txs_per_s": tps / m / n} for a in addrs.values()]}
        load_docs[role] = doc
        (d / f"load-{role}.json").write_text(json.dumps(doc) + "\n")
        (d / f"load-{role}.err").write_text("")
    (d / "units.json").write_text(json.dumps(
        {r: {"Result": "success", "ExecMainStatus": 0} for r in servers + loads},
        indent=2) + "\n")
    delta = {r: ena_delta(ena["before"][r], ena["after"][r]) for r in servers + loads}
    (d / "ena.json").write_text(json.dumps({**ena, "delta": delta}, indent=2) + "\n")
    sar = {r: parse_sadf_dev(t) for r, t in sar_text.items()}
    nics = {r: AUTH_NIC for r in servers + loads}
    window = measurement_window(load_docs)
    doc = {"point": p._asdict(), "window": list(window),
           **summarize_point(server_lines, load_docs, sar, nics, addrs, window, ena=delta)}
    (d / "summary.json").write_text(json.dumps(doc, indent=2) + "\n")
    return d


if __name__ == "__main__":
    import tempfile
    out = Path(__file__).parent / "fixtures"
    with tempfile.TemporaryDirectory() as t:
        x8 = {"runner": "r8a.16xlarge", "exec": "r8a.16xlarge", "db": "x8aedz.12xlarge",
              "event": "x8aedz.12xlarge", "indexer": "x8aedz.12xlarge",
              "single": "m8a.48xlarge"}
        s = scenario(Path(t), storage="nvme", instance_types=x8, warmup_blocks=1,
                     timed_blocks=10)
        write_run(out, "20261021-1000-exec-scaling-v0.1.31-n2-r1", s,
                  tps=[100 + i for i in range(10)])
        write_run(out, "20261021-1020-exec-scaling-v0.1.31-n2-r2", s, status="failed",
                  error="cluster apply failed: capacity")
