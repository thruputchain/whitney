"""Test helpers: a fake Exec and archive and cluster builders."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import shlex
import tarfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import CompletedProcess
from typing import Callable

from whitney.infra import Cluster
from whitney.proc import CommandError, CommandTimeout
from whitney.run import RunOptions

SIGNATURE = "X-Amz-Signature=deadbeefsecret"
PRESIGNED = f"https://bkt.s3.amazonaws.com/whitney/a.tar.gz?X-Amz-Expires=43200&{SIGNATURE}"

CALLER_ARN = "arn:aws:sts::123456789012:assumed-role/WhitneyOps/alice@example.com"
# What `aws configure export-credentials --format process` prints. Fake values.
PROCESS_CREDS = json.dumps({"Version": 1, "AccessKeyId": "ASIAFAKEFAKEFAKE",
                            "SecretAccessKey": "fake-secret", "SessionToken": "fake-token",
                            "Expiration": "2099-01-01T00:00:00Z"})

# The cache key of the fake prebuilt archive.
KEY = "v0.1.31-0123456789ab-znver5"

SCENARIO = """
name = "exec-scaling"
hogd_ref = "v0.1.31"
region = "us-east-1"
availability_zone = "us-east-1a"
ami_id = "ami-0123456789abcdef0"
n_list = [1, 2, 3]
"""


@dataclass
class Call:
    argv: list[str]
    cwd: Path | None
    env: dict | None = None
    secret: bool = False
    timeout: float | None = None

    @property
    def line(self) -> str:
        return " ".join(self.argv)


@dataclass
class Reply:
    rc: int = 0
    stdout: str = ""
    stderr: str = ""
    effect: Callable[[list[str]], str | None] | None = None  # a str replaces stdout
    hang: bool = False  # never exits: the call's timeout stops it (CommandTimeout)


@dataclass
class _Rule:
    pattern: str
    replies: list[Reply]


@dataclass
class FakeExec:
    """Records argv and returns canned replies.

    Rules match when their pattern is a substring of the joined argv. The
    newest matching rule wins. A rule's replies are used in order, and the
    last one repeats. An effect runs on each matching call. scp calls with
    no rule create the local target. --print-key gives the key of
    make_archive(out, KEY) for its ref and arch. describe-instances finds nothing. The AWS credential check (credential
    process, sts get-caller-identity) passes when no rule matches.
    """

    calls: list[Call] = field(default_factory=list)
    rules: list[_Rule] = field(default_factory=list)
    events: list[tuple[str, int]] = field(default_factory=list)

    def on(self, pattern: str, *replies: Reply) -> None:
        self.rules.append(_Rule(pattern, list(replies) or [Reply()]))

    def __call__(self, argv, *, cwd=None, check=True, env=None, secret=False, timeout=None):
        argv = [str(a) for a in argv]
        self.calls.append(Call(argv, Path(cwd) if cwd else None,
                               dict(env) if env is not None else None, secret, timeout))
        reply = self._reply(argv)
        stdout = reply.stdout
        if reply.effect:
            out = reply.effect(argv)
            if isinstance(out, str):
                stdout = out
        if reply.hang:
            if timeout is None:
                raise AssertionError(f"{' '.join(argv)} hangs and has no timeout")
            raise CommandTimeout(CompletedProcess(argv, -15, stdout, reply.stderr), timeout)
        cp = CompletedProcess(argv, reply.rc, stdout, reply.stderr)
        if check and reply.rc != 0:
            raise CommandError(cp)
        return cp

    def start(self, argv, **kw):
        """As __call__, run at once (effects happen at the start); wait()
        returns or raises its result. events records ("start"|"wait", call
        index), so tests can see which calls overlapped."""
        i = len(self.calls)
        self.events.append(("start", i))
        try:
            r = self(argv, **kw)
        except Exception as e:  # noqa: BLE001 - raised by wait()
            r = e
        return _Started(self, i, r)

    def _reply(self, argv: list[str]) -> Reply:
        line = " ".join(argv)
        for rule in reversed(self.rules):
            if rule.pattern in line:
                return rule.replies.pop(0) if len(rule.replies) > 1 else rule.replies[0]
        if argv[0] == "scp":
            return Reply(effect=fake_scp)
        if "--print-key" in argv:  # the key of make_archive(out, KEY) for this ref and arch
            ref, arch = argv[argv.index("--hogd-ref") + 1], argv[argv.index("--arch") + 1]
            return Reply(stdout=f"{ref}-{KEY.split('-')[-2]}-{arch}\n")
        if "export-credentials --format process" in line:
            return Reply(stdout=PROCESS_CREDS + "\n")
        if "ec2 describe-instances" in line:  # no orphaned instances
            return Reply(stdout="[]\n")
        if "sts get-caller-identity" in line:
            return Reply(stdout=CALLER_ARN + "\n")
        return Reply()

    def find(self, pattern: str) -> list[int]:
        return [i for i, c in enumerate(self.calls) if pattern in c.line]


@dataclass
class _Started:
    fx: FakeExec
    i: int
    result: object

    def wait(self):
        self.fx.events.append(("wait", self.i))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def fake_scp(argv: list[str]) -> None:
    dest = Path(argv[-1])
    if ":" in argv[-1]:  # upload to a host
        return
    if "-r" in argv:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "hog-exec.stdout.abc123").write_text("daemon log\n")
    elif dest.name.endswith(".ndjson.gz"):
        dest.write_bytes(gzip.compress(b'{"name":"cpu_seconds_total"}\n'))
    elif dest.name == "trials.jsonl":
        dest.write_text(json.dumps({"nexec": 1, "batch_size": 1, "tps": 1.0}) + "\n")
    else:
        dest.write_text("{}\n")


def make_archive(out: Path, key: str, hogd_ref: str = "v0.1.31", arch: str | None = None,
                 build_flags: list[str] | None = None) -> Path:
    """Write whitney-<key>.tar.gz and its .sha256 the way build/package.sh does."""
    out.mkdir(parents=True, exist_ok=True)
    name = f"whitney-{key}"
    manifest = {"hogd_ref": hogd_ref, "hogd_commit": "c0ffee", "whitney_commit": "beefcafe",
                "arch": arch or key.rsplit("-", 1)[-1],
                "whitney_src_hash": key.split("-")[-2].ljust(64, "0"),
                "build_flags": build_flags or ["-t", "Release", "-c", "gcc"]}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = json.dumps(manifest).encode()
        info = tarfile.TarInfo(f"{name}/manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo(f"{name}/bin")
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    path = out / f"{name}.tar.gz"
    path.write_bytes(buf.getvalue())
    digest = hashlib.sha256(buf.getvalue()).hexdigest()
    (out / f"{name}.tar.gz.sha256").write_text(f"{digest}  {name}.tar.gz\n")
    return path


def host(i: int) -> dict:
    return {"id": f"i-{i:04d}", "private_ip": f"10.42.1.{10 + i}",
            "public_ip": f"203.0.113.{10 + i}", "instance_type": "r8a.16xlarge"}


def roles_output(n_execs: int, indexer: bool = False, auths: int = 0, authloads: int = 0) -> dict:
    if auths or authloads:  # auth layout: no exec roles
        return {"runner": None, "event": None, "db": None, "indexer": None, "execs": [],
                "auths": [host(200 + i) for i in range(auths)],
                "authloads": [host(230 + i) for i in range(authloads)]}
    return {
        "runner": host(0),
        "event": host(1),
        "db": host(2),
        "indexer": host(3) if indexer else None,
        "execs": [host(100 + i) for i in range(n_execs)],
    }


def install_cluster(fx: FakeExec, n_execs: int, auths: int = 0, authloads: int = 0) -> None:
    """Rules for a happy-path upload, apply, ready check, run, and destroy."""
    fx.on("aws s3 presign", Reply(stdout=PRESIGNED + "\n"))
    out = {"roles": {"value": roles_output(n_execs, auths=auths, authloads=authloads)},
           "placement_group": {"value": "pg-1"}, "subnet_az": {"value": "us-east-1a"}}
    fx.on("tofu output -json", Reply(stdout=json.dumps(out)))
    fx.on("then echo ready", Reply(stdout="ready\n"))
    # Exec state after the restart: one control unit, all 64 CPUs, glibc malloc.
    fx.on("cpuset.cpus.effective", Reply(stdout="11111 0-63 0\n"))
    fx.on("whitney-runner", Reply(stdout="role=exec0 stop\nrole=exec0 wait\n"))


def opts(tmp_path: Path, **kw) -> RunOptions:
    """RunOptions for a run or sweep under tmp_path, with a prebuilt archive."""
    kw.setdefault("archive", make_archive(tmp_path / "prebuilt", KEY))
    return RunOptions(bucket="bkt", ssh_key_name="me", operator_cidrs=("198.51.100.7/32",),
                      results_root=tmp_path / "results", cache=tmp_path / "cache", **kw)


def status(run_dir: Path) -> dict:
    return json.loads((run_dir / "status.json").read_text())


def cluster(tmp_path: Path, n_execs: int = 2) -> Cluster:
    """A multi-host cluster with n_execs execs and a tofu workdir under tmp_path."""
    c = Cluster(roles=roles_output(n_execs), workdir=tmp_path / "wd")
    c.workdir.mkdir(exist_ok=True)
    return c


# A single-host scenario for four execs, and a cluster to run it on.
LAYOUT = ("cpu_layout={runner='0-15', event='16-23', db='24-39', exec0='40-77', "
          "exec1='78-115', exec2='116-153', exec3='154-191'}")
SINGLE = ("single_host=true", "storage='tmpfs'", "n_list=[4]", LAYOUT)


def single_cluster(workdir: Path, n: int = 4) -> Cluster:
    h = host(0)
    return Cluster(roles={"runner": h, "event": h, "db": h, "indexer": None,
                          "execs": [h] * n}, workdir=workdir)


def interrupt(exc: BaseException, partial: str = ""):
    """Reply effect: the interrupt arrives while the call runs."""
    def effect(argv):
        if partial:
            exc.partial_output = partial
        raise exc
    return effect


# What tofu apply prints when EC2 has no capacity for a host.
ICE = """
Error: creating EC2 Instance: operation error EC2: RunInstances, https response error \
StatusCode: 500, RequestID: 0f1e, api error InsufficientInstanceCapacity: We currently do not \
have sufficient r8a.16xlarge capacity in the Availability Zone you requested (us-west-2b). Our \
system will be working on provisioning additional capacity. You can currently get r8a.16xlarge \
capacity by not specifying an Availability Zone in your request or choosing us-west-2a, us-west-2c.

  with aws_instance.host["runner"],
  on main.tf line 108, in resource "aws_instance" "host":
 108: resource "aws_instance" "host" {

Error: creating EC2 Instance: api error InsufficientInstanceCapacity: We currently do not have \
sufficient r8a.16xlarge capacity in the Availability Zone you requested (us-west-2b).

  with aws_instance.host["exec0"],
"""
WEST = ("region='us-west-2'", "availability_zone='us-west-2b'")

# What tofu apply -no-color prints on stdout while it creates hosts.
PROGRESS = """aws_instance.host["db"]: Creating...
aws_instance.host["event"]: Creating...
aws_instance.host["runner"]: Creating...
aws_instance.host["exec0"]: Creating...
aws_instance.host["db"]: Creation complete after 13s [id=i-0aaa]
aws_instance.host["event"]: Creation complete after 14s [id=i-0bbb]
aws_instance.host["runner"]: Still creating... [5m50s elapsed]
aws_instance.host["exec0"]: Still creating... [5m50s elapsed]
"""


# ---- auth hosts ------------------------------------------------------------------

AUTH_SCENARIO = """
name = "auth-ec2-mldsa65"
kind = "auth"
hogd_ref = "v0.1.31"
region = "us-east-1"
availability_zone = "us-east-1a"
ami_id = "ami-0123456789abcdef0"
signature_scheme = "mldsa65"
"""

T0 = 1_766_000_000.0  # epoch second the fake servers start reporting
NIC = "ens5"


class Clock:
    """A fake monotonic clock: sleep advances it."""

    def __init__(self):
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def wall(self) -> float:
        """Epoch seconds: T0 at the start."""
        return T0 + self.t - 1000.0


def auth_cluster(tmp_path: Path, auths: int = 4, authloads: int = 8) -> Cluster:
    c = Cluster(roles=roles_output(0, auths=auths, authloads=authloads), workdir=tmp_path / "wd")
    c.workdir.mkdir(exist_ok=True)
    return c


class AuthHosts:
    """Fake auth hosts behind FakeExec: the systemd units the controller
    starts with systemd-run, and the files and answers they give.

    Behaviour per role (set before the point runs): never_ready (servers),
    dies (a server fails once the loads run), cache_miss (a server's final
    line on stop), load_fails (a load unit fails without a result), stick
    (role -> how many of its next units never stop), cpus (role -> CPU count
    in its host facts). on_load_poll(role) and
    on_ready_check(role) run on each load state poll and server ready check,
    on_start(role) on each unit start.
    calls records (what, role, thread name)."""

    def __init__(self, fx: FakeExec, auths: int = 4, authloads: int = 8):
        self.role_of = {host(200 + i)["public_ip"]: f"auth{i}" for i in range(auths)}
        self.role_of.update({host(230 + i)["public_ip"]: f"authload{i}" for i in range(authloads)})
        self.units: dict[str, dict] = {}
        self.never_ready: set[str] = set()
        self.dies: set[str] = set()
        self.cache_miss: set[str] = set()
        self.load_fails: set[str] = set()
        self.stick: dict[str, int] = {}
        self.cpus: dict[str, int] = {}  # role -> lscpu CPU(s) in its host facts (default 64)
        self.on_load_poll: Callable[[str], None] | None = None
        self.on_ready_check: Callable[[str], None] | None = None
        self.on_start: Callable[[str], None] | None = None
        # The hosts' clock (epoch seconds), as `date +%s.%N` prints it.
        self.remote_wall: Callable[[], float] = lambda: T0
        # Per role: (chrony leap status, system time offset in s[, reference
        # address]), as `chronyc -c tracking` prints them. Default:
        # synchronised to Amazon Time Sync, 20 us.
        self.chrony: dict[str, tuple] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.ena: dict[str, int] = {}
        fx.on("ubuntu@", Reply(effect=self))

    def _matching(self, cmd: str, ip: str) -> dict[str, dict]:
        """The units on host ip that the command's 'whitney-auth-<point>-*' matches."""
        prefix = re.search(r"'(whitney-auth-\S+-)\*'", cmd).group(1)
        return {n: u for n, u in self.units.items() if u["ip"] == ip and n.startswith(prefix)}

    def _unit(self, cmd: str) -> dict:
        return self.units[re.search(r"(whitney-auth-\S+?)\.service", cmd).group(1)]

    def __call__(self, argv: list[str]) -> str | None:
        if argv[0] == "scp":
            return self._scp(argv)
        ip, cmd = argv[-2].split("@", 1)[1], argv[-1]
        role = self.role_of.get(ip, "?")

        def note(what: str) -> None:
            self.calls.append((what, role, threading.current_thread().name))

        if "then echo ready" in cmd:  # wait_ready after the apply
            return "ready\n"
        if cmd.startswith("sudo systemd-run "):
            a = shlex.split(cmd)
            unit = a[2].removeprefix("--unit=")
            stuck = self.stick.get(role, 0) > 0
            if stuck:
                self.stick[role] -= 1
            self.units[unit] = {"role": role, "ip": ip, "state": "active", "result": "success",
                                "status": 0, "polls": 0, "argv": a, "stuck": stuck,
                                "lines": "ready"}
            note("start")
            if self.on_start:
                self.on_start(role)
            return ""
        if cmd.startswith("s=$(systemctl show -p ActiveState"):  # server ready check
            note("ready check")
            if self.on_ready_check:
                self.on_ready_check(role)
            u = self._unit(cmd)
            return f"{u['state']} {'waiting' if role in self.never_ready else 'ready'}\n"
        if cmd.startswith("systemctl show -p ActiveState --value"):  # load poll
            note("load poll")
            if self.on_load_poll:
                self.on_load_poll(role)
            u = self._unit(cmd)
            u["polls"] += 1
            for s in self.units.values():
                if s["role"] in self.dies and s["state"] == "active":
                    s.update(state="failed", result="exit-code", status=134, lines="died")
            if u["polls"] >= 2 and u["state"] == "active" and not u["stuck"]:
                if role in self.load_fails:
                    u.update(state="failed", result="exit-code", status=1)
                else:
                    u.update(state="inactive")
            return u["state"] + "\n"
        if cmd.startswith("sudo systemctl stop whitney-auth-"):  # step 8: one server
            note("stop")
            u = self._unit(cmd)
            if u["state"] == "active" and not u["stuck"]:
                if role in self.cache_miss:
                    u.update(state="failed", result="exit-code", status=1, lines="cache_miss")
                else:
                    u.update(state="inactive", lines="stop")
            return ""
        if cmd.startswith("systemctl show -p Result"):
            note("result")
            u = self._unit(cmd)
            return f"Result={u['result']}\nExecMainStatus={u['status']}\n"
        if cmd.startswith("sudo systemctl stop --no-block"):  # cleanup
            note("cleanup stop")
            for u in self._matching(cmd, ip).values():
                if u["state"] == "active" and not u["stuck"]:
                    u.update(state="inactive", lines="stop" if u["lines"] == "ready"
                             else u["lines"])
            return ""
        if "systemctl list-units" in cmd:
            note("cleanup check")
            return "".join(f"{name}.service\n" for name, u in self._matching(cmd, ip).items()
                           if u["state"] == "active")
        if cmd.startswith("ethtool -S"):
            note("ena")
            n = self.ena[role] = self.ena.get(role, 0) + 5
            return ("NIC statistics:\n     tx_timeout: 0\n"
                    f"     bw_in_allowance_exceeded: {n}\n     bw_out_allowance_exceeded: 0\n"
                    f"     pps_allowance_exceeded: {n * 2}\n"
                    "     conntrack_allowance_exceeded: 0\n")
        if cmd.startswith("sadf "):
            note("sadf")
            return "".join(f"fakehost;1;{T0 + t:.0f};{NIC};1;1;1000000;500000;0;0;0;0\n"
                           for t in range(45))
        if "/run/whitney/ready" in cmd:
            note("restart")
        elif cmd.startswith("mkdir -p"):
            note("mkdir")
            out = f"{self.remote_wall():.9f}\n" if "date +%s.%N" in cmd else ""
            if "chronyc -c tracking" in cmd:
                leap, off, *ref = self.chrony.get(self.role_of.get(ip, ""), ("Normal", 0.00002))
                ref = ref[0] if ref else "169.254.169.123"
                out += (f"A9FEA97B,{ref},3,{T0:.9f},{off:.9f},0.000001,0.000002,"
                        f"-1.5,0.001,0.02,0.0003,0.0002,64.5,{leap}\n")
            return out
        elif "reset-failed" in cmd:
            note("reset-failed")
        return ""

    def _owner(self, ip: str, path: str) -> dict:
        """The unit of the point dir in path on host ip."""
        point = path.split("/")[-2]
        role = self.role_of[ip]
        return self.units[f"whitney-auth-{point}-{role}"]

    def _scp(self, argv: list[str]) -> None:
        src, dest = argv[-2], Path(argv[-1])
        if ":" in argv[-1]:
            return None
        ip, path = src.split("@", 1)[1].split(":", 1)
        role = self.role_of[ip]
        name = path.rsplit("/", 1)[1]
        if name == "host-facts.json":
            dest.write_text(json.dumps({"nic": NIC, "ethtool_l": "unavailable", "lscpu": {
                "lscpu": [{"field": "CPU(s):", "data": str(self.cpus.get(role, 64))}]}}))
        elif name == "sar.bin":
            dest.write_bytes(b"sar")
        elif name == "server.jsonl":
            dest.write_text(self._server_lines(self._owner(ip, path)))
        elif name == "server.err":
            u = self._owner(ip, path)
            dest.write_text({"died": "panic: auth server: boom\n",
                             "cache_miss": "cache miss: account 17 not warmed\n"}.get(
                u["lines"], "warming 20000 accounts\n" if role in self.never_ready else ""))
        elif name == "load.json":
            u = self._owner(ip, path)
            if role in self.load_fails:
                raise CommandError(CompletedProcess(argv, 1, "", "scp: No such file or directory"))
            dest.write_text(self._load_json(u))
        elif name == "load.err":
            dest.write_text("connect failed: 10.42.1.210:7700\n" if role in self.load_fails
                            else "")
        else:
            dest.write_text("{}\n")
        return None

    def _server_lines(self, u: dict) -> str:
        if u["role"] in self.never_ready:
            return ""
        lines = [{"event": "ready", "port": 7700, "scheme": "mldsa65", "accounts": 20000,
                  "warm_s": 1.0, "unix_s": T0}]
        for t in range(1, 41):
            lines.append({"event": "report", "wall_s": float(t), "cpu_s": 8.0 * t,
                          "db_lookups": 64, "threads": 70, "unix_s": T0 + t})
        last = {"stop": "stop", "cache_miss": "cache_miss"}.get(u["lines"])
        if last:
            lines.append({"event": last, "wall_s": 41.0, "cpu_s": 328.0, "db_lookups": 64,
                          "threads": 70, "unix_s": T0 + 41})
        return "".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines)

    @staticmethod
    def _load_json(u: dict) -> str:
        a = u["argv"]
        servers = a[a.index("--servers") + 1].split(",")
        txs = 30_000_000
        return json.dumps({
            "servers": servers, "txs": txs, "failed_txs": 0, "seconds": 30.0,
            "txs_per_s": txs / 30, "p50_us": 300.0, "p99_us": 900.0, "load_cpu_s": 120.0,
            "abandoned": False, "error": "",
            "window_start_unix": T0 + 5, "window_end_unix": T0 + 35,
            "per_server": [{"server": s, "txs": txs // len(servers),
                            "txs_per_s": txs / 30 / len(servers)} for s in servers]})
