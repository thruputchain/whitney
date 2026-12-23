import json
import re
from pathlib import Path

import pytest
from make_fixtures import scenario, write_run

import whitney.publish
from whitney.cli import main
from whitney.publish import PublishError, publish, redact, scan_leftovers

ACCOUNT = "123456789012"
BUCKET = f"whitney-runs-{ACCOUNT}-us-west-2"
SWEEP = "20261021-1000-exec-scaling-v0.1.31-sweep"
RUNS = ("20261021-1001-exec-scaling-v0.1.31-n1-r1", "20261021-1002-exec-scaling-v0.1.31-n2-r1")
# Every private string the fake run dirs hold. None may be in the output.
PRIVATE = ("10.42.1.85", "54.12.34.56", "198.51.100.7", "ip-10-42-1-85", BUCKET, ACCOUNT,
           "/Users/alice", "/home/alice", "arn:aws:iam::", "alice-key", "X-Amz-Signature")


def _plant(d: Path, ip_key: bool = False) -> None:
    """Add private details to a run dir, as a real EC2 run has them.
    ip_key: an IP address as a JSON key (publish never rewrites keys)."""
    by_ip = {"10.42.1.85": "runner"} if ip_key else {}
    (d / "roles.json").write_text(json.dumps(
        {"bin_dir": "/opt/whitney/bin", "runner_bind_ip": "10.42.1.85",
         "event": {"host": "10.42.1.86", "control_port": 11111},
         "loopback": "127.0.0.1", "any": "0.0.0.0",
         **({"hosts_by_ip": by_ip} if ip_key else {})}, indent=2) + "\n")
    (d / "runner.log").write_text(
        "\x1b[1mI\x1b[0m connecting to control server on 10.42.1.85:11111\n"
        "local 127.0.0.1:9100 and 0.0.0.0:22\n"
        "host ip-10-42-1-85.us-west-2.compute.internal and ip-10-42-1-86\n"
        "version 1.2.3.4.5 stays\n")
    (d / "host-facts").mkdir()
    (d / "host-facts" / "exec0.json").write_text(json.dumps(
        {"role": "exec0", "uname": "Linux ip-10-42-1-85 7.0.0-1014-aws x86_64",
         "public_ip": "54.12.34.56", "meminfo": {"MemTotal": 518470972}}, indent=2) + "\n")
    (d / "host-facts" / "notes.txt").write_text("not json\n")
    (d / "command.txt").write_text(
        f"whitney: whitney sweep s.toml --bucket {BUCKET} --ssh-key-name alice-key "
        "--operator-cidr 198.51.100.7/32 --ssh-identity /Users/alice/.ssh/id_ed25519 "
        f"--archive s3://{BUCKET}/archives/a.tar.gz\n"
        "runner: timeout 3600 /opt/whitney/bin/whitney-runner\n")
    (d / "aws.json").write_text(json.dumps({"mode": "process", "caller": "user/alice"}))
    (d / "metrics.json").write_text(json.dumps({"remote_write": False}, indent=2) + "\n")
    for sub in ("sar", "daemon-logs/exec0", "metrics"):
        (d / sub).mkdir(parents=True)
    (d / "sar" / "exec0.bin").write_bytes(b"\x00 10.42.1.85")
    (d / "daemon-logs" / "exec0" / "hog-exec.log").write_text("listening on 10.42.1.85\n")
    (d / "metrics" / "exec0.ndjson.gz").write_bytes(b"\x1f\x8b")
    (d / "stray.txt").write_text("not on the allowlist\n")


def _sweep(tmp: Path, batch_sizes=(5,), ip_key=False) -> Path:
    s = scenario(tmp, batch_sizes=list(batch_sizes), n_list=[1, 2], storage="tmpfs")
    root = tmp / "results" / SWEEP
    for name in RUNS:
        _plant(write_run(root, name, s, batch_size=batch_sizes[0],
                         tps=[100.0 + i for i in range(5)]), ip_key)
    st = root / RUNS[1] / "status.json"
    st.write_text(json.dumps({"status": "ok", "error": None,
                              "note": f"https://{BUCKET}.s3.us-west-2.amazonaws.com/x?<redacted>",
                              "arn": "arn:aws:iam::123456789012:user/alice"}, indent=2) + "\n")
    (root / "sweep.json").write_text(json.dumps(
        {"seed": 1, "order": [[1, 2]], "aborted": True,
         "abort_reason": f"tofu -chdir=/home/alice/whitney destroy; bucket {BUCKET}"},
        indent=2) + "\n")
    (root / "summary-b5.md").write_text("old summary with 10.42.1.85\n")
    (root / "prof").mkdir()
    return root


def _all_text(root: Path) -> str:
    return "\n".join(p.read_text(errors="replace") for p in root.rglob("*")
                     if p.is_file() and p.suffix != ".png")


def test_publish_sweep(tmp_path):
    src = _sweep(tmp_path)
    out = publish([src], tmp_path / "pub")
    dst = out / SWEEP
    run = dst / RUNS[0]
    assert sorted(p.relative_to(run).as_posix() for p in run.rglob("*")) == [
        "archive.sha256", "command.txt", "host-facts", "host-facts/exec0.json", "manifest.json",
        "metrics.json", "roles.json", "runner.log", "scenario.resolved.toml", "status.json",
        "trials.jsonl"]
    assert sorted(p.name for p in dst.iterdir()) == sorted(
        [*RUNS, "sweep.json", "summary-b5.csv", "summary-b5.md", "scaling-b5.svg",
         "scaling-b5.png"])
    text = _all_text(out)
    for p in PRIVATE:
        assert p not in text, p
    assert scan_leftovers(out) == []
    # The summary is made again from the published runs, not copied.
    assert "| tmpfs | 1 |" in (dst / "summary-b5.md").read_text()
    assert "old summary" not in text


def test_redacted_files(tmp_path):
    src = _sweep(tmp_path)
    run = publish([src], tmp_path / "pub") / SWEEP / RUNS[0]
    roles = json.loads((run / "roles.json").read_text())
    assert roles["runner_bind_ip"] == "<ip>" and roles["event"]["host"] == "<ip>"
    assert (roles["loopback"], roles["any"]) == ("127.0.0.1", "0.0.0.0")
    log = (run / "runner.log").read_text()
    assert "on <ip>:11111" in log and "127.0.0.1:9100" in log and "0.0.0.0:22" in log
    assert "host <host> and <host>\n" in log and "1.2.3.4.5" in log
    assert "\x1b[1mI" in log
    facts = json.loads((run / "host-facts" / "exec0.json").read_text())
    assert facts["uname"] == "Linux <host> 7.0.0-1014-aws x86_64"
    assert facts["meminfo"]["MemTotal"] == 518470972
    cmd = (run / "command.txt").read_text()
    assert ("--bucket <bucket> --ssh-key-name <key-name> --operator-cidr <ip>/32 "
            "--ssh-identity <ssh-identity> --archive <archive>") in cmd
    status = json.loads((run.parent / RUNS[1] / "status.json").read_text())
    assert status["note"] == "<s3-url>" and status["arn"] == "<arn>"
    sweep = json.loads((run.parent / "sweep.json").read_text())
    # A failure is published as its category, never as its text.
    assert sweep["abort_reason"] == "failed (details in the local run dir)"


def test_json_keeps_layout_and_numbers(tmp_path):
    src = _sweep(tmp_path)
    run = publish([src], tmp_path / "pub") / SWEEP / RUNS[0]
    for f in ("trials.jsonl", "status.json", "manifest.json", "scenario.resolved.toml",
              "archive.sha256", "metrics.json"):
        assert (run / f).read_bytes() == (src / RUNS[0] / f).read_bytes(), f
    before = (src / RUNS[0] / "roles.json").read_text().splitlines()
    after = (run / "roles.json").read_text().splitlines()
    assert len(before) == len(after)
    assert [a for a, b in zip(after, before) if a != b] == [
        '  "runner_bind_ip": "<ip>",', '    "host": "<ip>",']


def test_a_private_value_as_a_key_refuses_publish(tmp_path):
    # Keys are never rewritten (I3): a private key is left, and the scans refuse.
    src = _sweep(tmp_path, ip_key=True)
    with pytest.raises(PublishError, match="roles.json:11: IPv4 address: 10.42.1.85"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


def test_index(tmp_path):
    src = _sweep(tmp_path)
    out = publish([src], tmp_path / "pub")
    index = (out / "INDEX.md").read_text()
    assert f"## {SWEEP}" in index
    for p in ("- Scenario: `exec-scaling`", "- hogd_ref: -", "- Storage: `tmpfs`",
              "- exec_allocator: `system`", "- exec_per_l3: `false`", "- n_list: `[1, 2]`",
              "- Runs: 2 ok, 0 failed", "stopped early",
              f"![Scaling chart, batch size 5]({SWEEP}/scaling-b5.png)",
              "| tmpfs | 1 |", "Left out: sar data, daemon logs",
              "Left out of each of the 2 runs: `aws.json`, `daemon-logs/`, `metrics/`, "
              "`sar/`, and 2 other files.",
              "Left out of the sweep dir: 1 other file."):
        assert p in index, p
    assert (out / SWEEP / "scaling-b5.png").stat().st_size > 0
    # Names of files that are not Whitney's own are never in the index.
    assert "stray" not in index and "notes.txt" not in index and "prof" not in index


def test_index_reads_manifest(tmp_path):
    src = _sweep(tmp_path)
    for r in RUNS:
        (src / r / "manifest.json").write_text(json.dumps(
            {"hogd_ref": "v0.1.31", "hogd_commit": "c" * 40, "whitney_commit": "d" * 40},
            indent=2) + "\n")
    index = (publish([src], tmp_path / "pub") / "INDEX.md").read_text()
    assert f"- hogd_commit: `{'c' * 40}`" in index
    assert f"- whitney_commit: `{'d' * 40}`" in index
    assert f"- Archive SHA-256: `{'a' * 64}`" in index


def test_lone_run_dir(tmp_path):
    src = _sweep(tmp_path) / RUNS[1]
    out = publish([src], tmp_path / "pub")
    assert (out / RUNS[1] / "summary-b5.md").is_file()
    assert (out / RUNS[1] / "scaling-b5.png").is_file()
    assert f"## {RUNS[1]}" in (out / "INDEX.md").read_text()


def test_out_must_not_exist(tmp_path):
    src = _sweep(tmp_path)
    (tmp_path / "pub").mkdir()
    with pytest.raises(PublishError, match="--out exists"):
        publish([src], tmp_path / "pub")


def test_batch_size_required_with_several(tmp_path):
    src = _sweep(tmp_path, batch_sizes=(5, 10))
    with pytest.raises(PublishError, match="--batch-size"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()
    out = publish([src], tmp_path / "pub", batch_size=10)
    assert (out / SWEEP / "summary-b10.md").is_file()
    with pytest.raises(PublishError, match="not in the scenario"):
        publish([src], tmp_path / "pub2", batch_size=7)


def test_leftover_scan_fails_when_redaction_misses(tmp_path, monkeypatch):
    src = _sweep(tmp_path)
    monkeypatch.setattr(whitney.publish, "redact", lambda text: text)
    monkeypatch.setattr(whitney.publish.Recorded, "scrub", lambda self, text: text)
    with pytest.raises(PublishError) as e:
        publish([src], tmp_path / "pub")
    msg = str(e.value)
    assert f"{SWEEP}/{RUNS[0]}/roles.json:3: IPv4 address: 10.42.1.85" in msg
    for what in ("EC2 host name", "bucket name", "S3 URL", "ARN"):
        assert f": {what}: " in msg, what
    # command.txt is built from its parsed arguments, not redacted: none of
    # its private values (the home path, key name, s3:// archive) is there.
    assert "command.txt" not in msg
    assert not (tmp_path / "pub").exists()  # nothing half-done is left


def test_redact_patterns():
    assert redact("a 10.0.0.1 b 127.0.0.1 c 0.0.0.0 d 999.1.1.1") == \
        "a <ip> b 127.0.0.1 c 0.0.0.0 d 999.1.1.1"
    assert redact("ip-172-31-5-9.ec2.internal.") == "<host>."
    assert redact("https://b.s3.amazonaws.com/k?X-Amz-Signature=s") == "<s3-url>"
    assert redact("arn:aws-us-gov:iam::1:role/x y") == "<arn> y"
    assert redact("/Users/bob/x and /Users/bob") == "<home>/x and <home>"
    # EC2 DNS names, instance ids, IPv6.
    assert redact("ec2-203-0-113-9.us-west-2.compute.amazonaws.com and "
                  "ip-10-0-0-1.us-west-2.compute.internal, x.ec2.internal") == \
        "<host> and <host>, <host>"
    assert redact("i-0abc1234def567890 i-0abc1234 ami-0fb2d44dcddd9fb1b") == \
        "<instance-id> <instance-id> ami-0fb2d44dcddd9fb1b"
    assert redact("[2600:1f14:abcd:1200::9]:7700 fe80::1ff:fe23:4567:890a "
                  "2001:db8:0:0:0:0:2:1 ::1 at 10:01:00 std::io") == \
        "[<ip>]:7700 <ip> <ip> ::1 at 10:01:00 std::io"
    # Flags whose values are private, whatever they look like.
    assert redact("--bucket acme-perf --ssh-key-name k --ssh-identity ~/.ssh/k.pem "
                  "--operator-cidr 2001:db8::5/128 --archive /data/b/hogd.tar.gz") == \
        ("--bucket <bucket> --ssh-key-name <key-name> --ssh-identity <ssh-identity> "
         "--operator-cidr <ip>/128 --archive hogd.tar.gz")
    # Placeholders and relative paths stay (the committed results have them).
    assert redact("--ssh-identity <home>/.ssh/id_ed25519 --archive .whitney-cache/a.tar.gz "
                  "--bucket <bucket>") == \
        "--ssh-identity <home>/.ssh/id_ed25519 --archive .whitney-cache/a.tar.gz --bucket <bucket>"


@pytest.mark.parametrize("home", ["/home/publisher", "/home/grp7/alice", "/Users/alice"])
def test_redact_home_paths_never_keep_a_user_name(monkeypatch, home):
    """Under /home a home may be one or more levels down (/home/<group>/<user>):
    the path up to its first dot dir is <home>, a path with no dot dir is
    <path>. The publisher's own HOME plays no part."""
    monkeypatch.setattr(Path, "home", lambda: Path(home))
    assert redact("/home/grp7/alice/.ssh/id /home/x/alice/y /home/alice/.ssh "
                  "/home/bob/alice2 /home/alice") == \
        "<home>/.ssh/id <path> <home>/.ssh <path> <path>"


def test_scan_finds_home_paths_whoever_publishes(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("key <home>/.ssh/id\nleft /home/grp7/alice/x\n")
    for home in ("/home/alice", "/home/grp7/alice", "/home/publisher"):
        monkeypatch.setattr(Path, "home", lambda home=home: Path(home))
        assert scan_leftovers(tmp_path) == ["a.txt:2: home path: /home/grp7"]


def test_cli_publish(tmp_path, capsys):
    src = _sweep(tmp_path)
    assert main(["publish", str(src), "--out", str(tmp_path / "pub")]) == 0
    assert str(tmp_path / "pub" / "INDEX.md") in capsys.readouterr().out
    assert main(["publish", str(src), "--out", str(tmp_path / "pub")]) == 2
    assert "--out exists" in capsys.readouterr().err
    assert main(["publish", str(tmp_path), "--out", str(tmp_path / "pub3")]) == 2
    assert "not a sweep dir or a run dir" in capsys.readouterr().err


# ---- auth sweeps ---------------------------------------------------------------------

AUTH_SWEEP = "20261218-1000-auth-ec2-mldsa65-v0.1.31-sweep"
AUTH_PTS = ([1, 8, 2], [2, 8, 2], [2, 8, 1])


def _auth_run_name(p, rep: int) -> str:
    return f"20261218-1000-auth-ec2-mldsa65-v0.1.31-n{p[0]}-c{p[1]}-m{p[2]}-r{rep}"


def _auth_sweep(tmp: Path) -> Path:
    """Two reps of three points; rep 2's [2, 8, 1] failed. Private details as an
    EC2 auth sweep has them (make_fixtures.write_auth_run)."""
    from make_fixtures import auth_scenario, write_auth_run
    s = auth_scenario(tmp, repetitions=2, auth_points=[list(p) for p in AUTH_PTS],
                      ami_id="ami-0fb2d44dcddd9fb1b", availability_zone="us-west-2c",
                      region="us-west-2")
    root = tmp / "results" / AUTH_SWEEP
    for rep in (1, 2):
        for i, p in enumerate(AUTH_PTS):
            if (rep, i) == (2, 2):
                write_auth_run(root, _auth_run_name(p, rep), s, status="failed",
                               error="authload0: no output\nauthload0 stderr: connect "
                                     "failed: <ip>:7700")
            else:
                write_auth_run(root, _auth_run_name(p, rep), s, tps=1e6 * p[0] + rep)
    (root / "sweep.json").write_text(json.dumps(
        {"seed": 1, "order": [AUTH_PTS, AUTH_PTS], "aborted": False, "abort_reason": None,
         "cleanup": [{"rep": 1, "note": "terminated orphan in /home/alice/xdir"}], "runs": [],
         "budget": {"usd": 120.0, "spent_usd": 3.1}}, indent=2) + "\n")
    (root / "auth-summary.md").write_text("old summary with 10.42.1.85\n")
    return root


# Every file of an auth run dir that is published (role names of AUTH_PTS[0]).
AUTH_PUBLISHED = [
    "archive.sha256", "command.txt", "ena.json", "host-facts", "host-facts/auth0.json",
    "host-facts/authload0.json", "host-facts/authload1.json",
    "load-authload0.json", "load-authload1.json", "manifest.json",
    "sar", "sar/auth0.csv", "sar/authload0.csv", "sar/authload1.csv",
    "scenario.resolved.toml", "server-auth0.jsonl", "status.json",
    "summary.json", "units.json"]


def test_publish_auth_sweep(tmp_path):
    from make_fixtures import AUTH_PRIVATE
    src = _auth_sweep(tmp_path)
    out = publish([src], tmp_path / "pub")
    dst = out / AUTH_SWEEP
    run = dst / _auth_run_name(AUTH_PTS[0], 1)
    assert sorted(p.relative_to(run).as_posix() for p in run.rglob("*")) == AUTH_PUBLISHED
    assert sorted(p.name for p in dst.iterdir()) == sorted(
        [*(_auth_run_name(p, rep) for p in AUTH_PTS for rep in (1, 2)), "sweep.json",
         "auth-summary.csv", "auth-summary.md", "auth-scaling.svg", "auth-scaling.png"])
    text = _all_text(out)
    for p in AUTH_PRIVATE:
        assert p not in text, p
    assert "old summary" not in text
    assert scan_leftovers(out) == []
    load = json.loads((run / "load-authload0.json").read_text())
    assert load["per_server"][0]["server"] == "<ip>:7700"
    # The sar host name column is the role; the samples stay as they were.
    src_sar = (src / run.name / "sar" / "auth0.csv").read_text().splitlines()
    sar = (run / "sar" / "auth0.csv").read_text().splitlines()
    assert sar[0] == src_sar[0] and sar[1].startswith("auth0;1;")
    assert [x.split(";", 1)[1] for x in sar[1:]] == [x.split(";", 1)[1] for x in src_sar[1:]]
    # Host facts: an allowlist of keys, nothing that names the host.
    facts = json.loads((run / "host-facts" / "auth0.json").read_text())
    assert facts == {"role": "auth0", "instance_type": None, "kernel": "7.0.0-1014-aws",
                     "cpu_model": None, "cpus": None, "mem_total_kb": None, "nic": "ens5",
                     "ethtool_l": None}
    # summary.json is keyed by role: redaction leaves it byte for byte.
    for f in ("summary.json", "ena.json", "units.json", "status.json"):
        assert (run / f).read_bytes() == (src / run.name / f).read_bytes(), f


def test_published_auth_summary_regenerates_the_original(tmp_path):
    from whitney.auth_results import load_auth_runs, summarize_auth, write_auth_summary
    src = _auth_sweep(tmp_path)
    write_auth_summary(summarize_auth(load_auth_runs([src])), tmp_path / "orig")
    dst = publish([src], tmp_path / "pub") / AUTH_SWEEP
    assert (dst / "auth-summary.csv").read_bytes() == (tmp_path / "orig.csv").read_bytes()
    # The .md too, but why a run failed is its category, never the error text.
    failed = _auth_run_name(AUTH_PTS[2], 2)
    orig = (tmp_path / "orig.md").read_text()
    assert f"- {failed}: authload0: no output" in orig
    assert (dst / "auth-summary.md").read_text() == orig.replace(
        f"- {failed}: authload0: no output", f"- {failed}: no output")


def test_auth_index(tmp_path):
    src = _auth_sweep(tmp_path)
    index = (publish([src], tmp_path / "pub") / "INDEX.md").read_text()
    for p in (f"## {AUTH_SWEEP}", "- Scenario: `auth-ec2-mldsa65`", "- Kind: `auth`",
              "- hogd_ref: `v0.1.31`", f"- hogd_commit: `{'c' * 40}`",
              f"- Whitney checkout that ran the sweep: `{'e' * 40}` (dirty: `false`)",
              f"- Archive SHA-256: `{'a' * 64}`",
              "- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`",
              "- signature_scheme: `mldsa65`", "- auth_points: `[[1, 8, 2], [2, 8, 2], [2, 8, 1]]`",
              "- auth_connections (per server, split over the M load hosts): `16`",
              "- auth_in_flight (per server, split over the M load hosts): `1024`",
              "- auth_batch: `64`", "- auth_pattern: `cycle`", "- auth_warmup: `5`",
              "- auth_seconds: `30`", "- auth_accounts: `16384`", "- repetitions: `2`",
              "- Runs: 5 ok, 1 failed", f"Summary (`{AUTH_SWEEP}/auth-summary.md`):",
              "| mldsa65 | 1 | 8 | 2 | 2 | 0 |",
              f"![Auth tier scaling]({AUTH_SWEEP}/auth-scaling.png)",
              "In auth sweeps the network samples are kept as text (`sar/<role>.csv`, from",
              "Published from 5 runs: `archive.sha256`, `command.txt`, `ena.json`, "
              "`host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, "
              "`sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, "
              "`status.json`, `summary.json`, `units.json`.",
              "Published from 1 run: `archive.sha256`, `command.txt`, `manifest.json`, "
              "`scenario.resolved.toml`, `status.json`.",
              "Published from the sweep dir: `sweep.json`.",
              "`--max-hours 0.75` is a guess: the sweep's `command.txt` has no `--max-hours`.",
              "Reproduce:"):
        assert p in index, p
    section = index.split(f"## {AUTH_SWEEP}", 1)[1]
    assert "Left out" not in section and "aws.json" not in section  # no names left out
    assert scan_leftovers(tmp_path / "pub") == []


def test_auth_index_reproduce_command_parses(tmp_path):
    """The reproduce command is the shipped scenario with --set for every
    setting that differs, and parses with whitney's own parser."""
    import re
    import shlex

    from whitney.cli import build_parser
    src = _auth_sweep(tmp_path)
    index = (publish([src], tmp_path / "pub") / "INDEX.md").read_text()
    block = index.split("Reproduce:", 1)[1].split("```sh\n", 1)[1].split("```", 1)[0]
    cmds = [shlex.split(c.replace("\\\n", " ")) for c in block.strip().split("\n\n")]
    sweep, report = cmds
    assert sweep[:4] == ["uv", "run", "whitney", "sweep"]
    assert sweep[4] == "scenarios/auth-ec2-mldsa65.toml"
    sets = [sweep[i + 1] for i, a in enumerate(sweep) if a == "--set"]
    assert sets == ['hogd_ref="v0.1.31"', 'availability_zone="us-west-2c"',
                    'ami_id="ami-0fb2d44dcddd9fb1b"', "repetitions=2",
                    "auth_points=[[1, 8, 2], [2, 8, 2], [2, 8, 1]]"]
    argv = [re.sub(r"<your-ip>", "192.0.2.1", a) for a in sweep[3:]]
    args = build_parser().parse_args(argv)
    assert (args.command, args.max_hours) == ("sweep", 0.75)
    from whitney.config import load_scenario
    s = load_scenario(Path(__file__).resolve().parents[1] / args.scenario, args.overrides)
    from whitney.results import _load_run_scenario
    want, _ = _load_run_scenario(src / _auth_run_name(AUTH_PTS[0], 1) / "scenario.resolved.toml")
    assert s == want
    assert report[:4] == ["uv", "run", "whitney", "auth-report"]
    build_parser().parse_args(report[3:])


def test_auth_index_reproduce_without_a_shipped_scenario(tmp_path):
    from make_fixtures import auth_scenario, write_auth_run
    s = auth_scenario(tmp_path, name="my-auth", auth_points=[[1, 8, 1]])
    root = tmp_path / "results" / AUTH_SWEEP
    run = write_auth_run(root, "20261218-1000-my-auth-v0.1.31-n1-c8-m1-r1", s)
    index = (publish([root], tmp_path / "pub") / "INDEX.md").read_text()
    assert "Reproduce (from the dir of this file):" in index
    assert f"uv run whitney sweep {AUTH_SWEEP}/{run.name}/scenario.resolved.toml \\\n" \
        "  --bucket <bucket>" in index


def test_publish_auth_and_exec_sweeps_together(tmp_path):
    out = publish([_sweep(tmp_path), _auth_sweep(tmp_path)], tmp_path / "pub")
    index = (out / "INDEX.md").read_text()
    assert f"## {SWEEP}" in index and f"## {AUTH_SWEEP}" in index
    assert (out / SWEEP / "summary-b5.md").is_file()
    assert (out / AUTH_SWEEP / "auth-summary.md").is_file()
    assert scan_leftovers(out) == []


def test_exec_index_header_has_no_auth_note(tmp_path):
    index = (publish([_sweep(tmp_path)], tmp_path / "pub") / "INDEX.md").read_text()
    assert "auth" not in index.lower()


def test_auth_leftover_scan_fails_when_redaction_misses(tmp_path, monkeypatch):
    src = _auth_sweep(tmp_path)
    monkeypatch.setattr(whitney.publish, "redact", lambda text: text)
    monkeypatch.setattr(whitney.publish.Recorded, "scrub", lambda self, text: text)
    with pytest.raises(PublishError) as e:
        publish([src], tmp_path / "pub")
    msg = str(e.value)
    run = _auth_run_name(AUTH_PTS[0], 1)
    assert f"{AUTH_SWEEP}/{run}/load-authload0.json:" in msg
    assert "command.txt" not in msg  # replaced from its parsed arguments
    assert f"{AUTH_SWEEP}/{run}/load-authload0.json:1: recorded IP address" in msg
    assert not (tmp_path / "pub").exists()


def test_publish_keeps_every_file_auth_once_writes(tmp_path, fx, monkeypatch):
    """Publish against a run dir from the real controller (auth_once on fake
    hosts) and the sweep's run inputs: every file is published except
    aws.json and the binary sar files."""
    from fakes import AuthHosts, Clock, auth_cluster
    from make_fixtures import auth_scenario

    from whitney.auth_run import auth_once
    from whitney.build import Archive
    from whitney.config import AuthPoint
    from whitney.run import new_run_dir, write_run_inputs
    c = Clock()
    monkeypatch.setattr("whitney.auth_run._clock", c.now)
    monkeypatch.setattr("whitney.auth_run._sleep", c.sleep)
    AuthHosts(fx)
    s = auth_scenario(tmp_path, auth_points=[[2, 16, 2]])
    root = tmp_path / "results" / AUTH_SWEEP
    d = new_run_dir(root, s, 2, 1, cores=16, m=2)
    archive = Archive(path=tmp_path / "a.tar.gz", sha256="a" * 64, manifest={"hogd_ref": "x"})
    write_run_inputs(d, s, archive, ["whitney", "sweep", "--bucket", BUCKET], aws={"mode": "env"},
                     checkout={"commit": "e" * 40, "dirty": False})
    assert auth_once(s, auth_cluster(tmp_path), AuthPoint(2, 16, 2), 1, d, fx).status == "ok"
    (root / "sweep.json").write_text("{}\n")
    out = publish([root], tmp_path / "pub")
    have = sorted(p.relative_to(d).as_posix() for p in d.rglob("*"))
    published = sorted(p.relative_to(out / AUTH_SWEEP / d.name).as_posix()
                       for p in (out / AUTH_SWEEP / d.name).rglob("*"))
    assert [f for f in have if f not in published] == [
        "aws.json", "load-authload0.err", "load-authload1.err", "sar/auth0.bin", "sar/auth1.bin",
        "sar/authload0.bin", "sar/authload1.bin", "server-auth0.err", "server-auth1.err"]
    assert set(published) <= set(have)
    assert scan_leftovers(out) == []


# ---- private values the run recorded ---------------------------------------------------
# A sweep as another publisher's checkout and account would leave it: private
# values the generic patterns do not know, in every kind of file.

RUNNER_HOME = "/home/grp7/runnerx"  # the runner's home; the publisher's is elsewhere
CODEX = {
    "bucket": "acme-perf-results-7",
    "key name": "corp-bench-key",
    "identity file": "runnerx-prod.pem",
    "identity stem": "runnerx-prod",
    "operator address": "2001:db8:77::5",
    "user name": "runnerx",
    "home group dir": "grp7",
    "archive dir": f"{RUNNER_HOME}/builds",
    "account id": "210987654321",
    "aws role": "BenchRole-xq7",
    "custom host name": "bench-auth-7",
    "host domain": "bench-auth-7.lab.example.net",
    "EC2 public DNS": "ec2-203-0-113-9.us-west-2.compute.amazonaws.com",
    "EC2 private DNS": "ip-10-42-1-9.us-west-2.compute.internal",
    "IPv6 address": "2600:1f14:abcd:1200::9",
    "instance id": "i-0abc1234def567890",
    "cleanup instance id": "i-0fedcba9876543210",
}


def _codex_sweep(tmp: Path) -> Path:
    """_auth_sweep with CODEX planted in every kind of file the sweep has."""
    c = CODEX
    root = _auth_sweep(tmp)
    host = c["custom host name"]
    cmd = (f"whitney: whitney sweep scenarios/auth-ec2-mldsa65.toml --bucket {c['bucket']} "
           f"--ssh-key-name {c['key name']} --operator-cidr {c['operator address']}/128 "
           f"--ssh-identity {RUNNER_HOME}/.ssh/{c['identity file']} "
           f"--archive {c['archive dir']}/hogd-mldsa.tar.gz --max-hours 2.5\n")
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        (d / "command.txt").write_text(cmd)
        (d / "aws.json").write_text(json.dumps(
            {"mode": "process", "caller": f"assumed-role/{c['aws role']}/{c['user name']}",
             "account": c["account id"]}) + "\n")
        doc = json.loads((d / "manifest.json").read_text())
        doc["archive_path"] = f"{c['archive dir']}/hogd-mldsa.tar.gz"
        (d / "manifest.json").write_text(json.dumps(doc, indent=2) + "\n")
        (d / f"{c['user name']}-notes.txt").write_text("notes\n")  # a file nobody listed
        for f in sorted((d / "host-facts").glob("*.json")) if (d / "host-facts").is_dir() else []:
            facts = json.loads(f.read_text())
            facts.update({
                "uname": f"Linux {host} 7.0.0-1014-aws #14-Ubuntu SMP x86_64 GNU/Linux",
                "hostname": c["host domain"], "public_dns": c["EC2 public DNS"],
                "private_dns": c["EC2 private DNS"], "ipv6": c["IPv6 address"],
                "instance_id": c["instance id"], "instance_type": "r8a.16xlarge",
                "lscpu": {"lscpu": [{"field": "Model name:", "data": "AMD EPYC 9R45"},
                                    {"field": "CPU(s):", "data": "64"}]},
                "meminfo": {"MemTotal": 518470960},
                "ethtool_l": "Channel parameters for ens5:\nCombined:\t32\n"})
            f.write_text(json.dumps(facts, indent=2) + "\n")
        for f in sorted((d / "sar").glob("*.csv")) if (d / "sar").is_dir() else []:
            f.write_text(re.sub(r"(?m)^ip-[0-9-]+;", f"{host};", f.read_text()))
        for f in sorted(d.glob("server-*.jsonl")):
            lines = f.read_text().splitlines()
            ready = json.loads(lines[0])
            ready["host"] = c["host domain"]
            f.write_text("\n".join([json.dumps(ready), *lines[1:]]) + "\n")
        for f in sorted(d.glob("server-*.err")):
            f.write_text(f"{host}: listening on [{c['IPv6 address']}]:7700\n")
    failed = root / _auth_run_name(AUTH_PTS[2], 2)
    (failed / "status.json").write_text(json.dumps(
        {"status": "failed", "error":
         f"authload0: ssh {c['user name']}@{c['host domain']} ({c['instance id']}, "
         f"{c['EC2 public DNS']}): key {RUNNER_HOME}/.ssh/{c['identity file']} "
         f"({c['identity stem']}, {c['key name']}) refused\n"
         f"authload0 stderr: connect [{c['IPv6 address']}]:7700 failed; bucket {c['bucket']} "
         f"of {c['account id']} as {c['aws role']}"}, indent=2) + "\n")
    # A truncated artifact in the failed run: left out, never copied.
    (failed / "load-authload0.json").write_text(f'{{"servers": ["{c["host domain"]}:77')
    doc = json.loads((root / "sweep.json").read_text())
    doc["cleanup"] = [{"rep": 1, "note": f"orphaned instances terminated: "
                       f"{c['cleanup instance id']} ({c['EC2 public DNS']})"}]
    (root / "sweep.json").write_text(json.dumps(doc, indent=2) + "\n")
    (root / f"{host}.log").write_text("a file nobody listed\n")
    return root


def _leaks(out: Path, values) -> list[str]:
    """Every value found in a file name or a text file under out (case ignored)."""
    found = []
    for f in sorted(out.rglob("*")):
        rel = f.relative_to(out).as_posix()
        text = rel + ("\n" + f.read_text(errors="replace")
                      if f.is_file() and f.suffix != ".png" else "")
        found += [f"{rel}: {v}" for v in values if v.lower() in text.lower()]
    return found


def test_publish_codex_sweep_is_clean(tmp_path, monkeypatch):
    """Private details the generic patterns do not know, in every kind of
    file, with a publisher whose HOME is not the runner's: none is published."""
    monkeypatch.setattr(Path, "home", lambda: Path("/home/publisher"))
    monkeypatch.setenv("HOME", "/home/publisher")
    src = _codex_sweep(tmp_path)
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, CODEX.values()) == []
    assert scan_leftovers(out) == []
    run = out / AUTH_SWEEP / _auth_run_name(AUTH_PTS[0], 1)
    cmd = (run / "command.txt").read_text()
    assert ("--bucket <bucket> --ssh-key-name <key-name> --operator-cidr <ip>/128 "
            "--ssh-identity <ssh-identity> --archive <archive> --max-hours 2.5") in cmd
    facts = json.loads((run / "host-facts" / "auth0.json").read_text())
    assert facts == {"role": "auth0", "instance_type": "r8a.16xlarge",
                     "kernel": "7.0.0-1014-aws", "cpu_model": "AMD EPYC 9R45", "cpus": 64,
                     "mem_total_kb": 518470960, "nic": "ens5",
                     "ethtool_l": "Channel parameters for ens5:\nCombined:\t32\n"}
    ready = json.loads((run / "server-auth0.jsonl").read_text().splitlines()[0])
    assert ready["host"] == "<host>"
    index = (out / "INDEX.md").read_text()
    assert "--max-hours 2.5" in index.split("Reproduce:", 1)[1]
    # The truncated artifact of the failed run is left out and named; the
    # failed run is still listed.
    failed = _auth_run_name(AUTH_PTS[2], 2)
    assert not (out / AUTH_SWEEP / failed / "load-authload0.json").exists()
    assert f"Not published (not valid JSON): `{failed}/load-authload0.json`." in index
    md = (out / AUTH_SWEEP / "auth-summary.md").read_text()
    assert f"- {failed}: load failed\n" in md  # its category, never its text
    assert md in index


@pytest.mark.parametrize("what", sorted(CODEX))
def test_publish_refuses_a_recorded_value_it_failed_to_replace(tmp_path, monkeypatch, what):
    """With every replacement off, the check of recorded values alone keeps
    each class of value out: publish writes nothing."""
    monkeypatch.setattr(Path, "home", lambda: Path("/home/publisher"))
    src = _codex_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[0], 1) / "status.json").write_text(json.dumps(
        {"status": "ok", "error": None, "note": f"x {CODEX[what]} y"}, indent=2) + "\n")
    monkeypatch.setattr(whitney.publish, "redact", lambda text: text)
    monkeypatch.setattr(whitney.publish.Recorded, "scrub", lambda self, text: text)
    with pytest.raises(PublishError, match="recorded") as e:
        publish([src], tmp_path / "pub")
    assert f"{_auth_run_name(AUTH_PTS[0], 1)}/status.json:4: recorded " in str(e.value)
    recorded = [x for x in str(e.value).splitlines() if ": recorded " in x]
    assert recorded and not any(CODEX[what] in x for x in recorded)  # values not repeated
    assert not (tmp_path / "pub").exists()


def test_every_operator_cidr_is_a_recorded_value(tmp_path):
    """A site with several outbound IPs passes --operator-cidr once per IP."""
    src = tmp_path / "run"
    src.mkdir()
    (src / "command.txt").write_text(
        "whitney: whitney sweep scenarios/auth-ec2-mldsa65.toml --bucket b "
        "--ssh-key-name k --operator-cidr 2001:db8:77::5/128 --operator-cidr 2001:db8:88::6/128\n")
    vals = whitney.publish.recorded_values([src]).values
    assert "2001:db8:77::5" in vals and "2001:db8:88::6" in vals
    assert redact("--operator-cidr 198.51.100.7/32 --operator-cidr 203.0.113.9/32") == \
        "--operator-cidr <ip>/32 --operator-cidr <ip>/32"
    rebuilt = whitney.publish._construct_command(
        "whitney: whitney sweep s.toml --operator-cidr 198.51.100.7/32 "
        "--operator-cidr=2001:db8:88::6/128\n")
    assert "198.51.100.7" not in rebuilt and "2001:db8:88::6" not in rebuilt
    assert rebuilt.count("<ip>/") == 2


def test_recorded_values_do_not_depend_on_the_publishers_home(tmp_path, monkeypatch):
    src = _codex_sweep(tmp_path)
    seen = []
    for home in ("/home/publisher", RUNNER_HOME, "/Users/someone"):
        monkeypatch.setattr(Path, "home", lambda home=home: Path(home))
        monkeypatch.setenv("HOME", home)
        seen.append(whitney.publish.recorded_values([src]).values)
    assert seen[0] == seen[1] == seen[2]
    for what in ("user name", "home group dir", "bucket", "key name", "identity stem",
                 "custom host name", "account id", "cleanup instance id"):
        assert CODEX[what].lower() in seen[0], what


def test_a_file_name_with_a_recorded_value_is_refused(tmp_path, monkeypatch):
    src = _codex_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[0], 1)).rename(src / "bench-auth-7-n1-c8-m2-r1")
    with pytest.raises(PublishError, match="recorded"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


def test_index_names_no_file_left_out(tmp_path):
    src = _codex_sweep(tmp_path)
    index = (publish([src], tmp_path / "pub") / "INDEX.md").read_text()
    section = index.split(f"## {AUTH_SWEEP}", 1)[1]
    assert "notes.txt" not in index and ".log" not in index and "aws.json" not in section


def test_scan_looks_at_file_names(tmp_path):
    (tmp_path / "ip-10-0-0-1").mkdir()
    (tmp_path / "ip-10-0-0-1" / "ok.txt").write_text("nothing\n")
    assert scan_leftovers(tmp_path) == [
        "ip-10-0-0-1: EC2 host name in the name: ip-10-0-0-1",
        "ip-10-0-0-1/ok.txt: EC2 host name in the name: ip-10-0-0-1"]


# ---- round 2: values from private sources, whatever they look like -------------------

def _with_command(root: Path, *args: str) -> None:
    """Every run's command.txt: a whitney sweep with args, as the sweep
    records it (shlex.join, so quotes and apostrophes are shell-quoted)."""
    import shlex
    line = shlex.join(["whitney", "sweep", "scenarios/auth-ec2-mldsa65.toml", *args])
    for d in (p for p in root.iterdir() if p.is_dir()):
        (d / "command.txt").write_text(f"whitney: {line}\n")


def _with_error(root: Path, text: str) -> None:
    """The failed run's status.json error (it reaches auth-summary.md and INDEX.md)."""
    (root / _auth_run_name(AUTH_PTS[2], 2) / "status.json").write_text(json.dumps(
        {"status": "failed", "error": f"authload0: {text}"}, indent=2) + "\n")


@pytest.mark.parametrize("args,why", [
    (["--bucket", "ubuntu"], "--bucket value 'ubuntu' is too common to scrub"),
    (["--ssh-key-name", "qz"], "--ssh-key-name value 'qz' is too short to scrub"),
    (["--ssh-identity", "/home/root/.ssh/id_rsa"],
     "--ssh-identity value 'root' is too common to scrub"),
    (["--archive", "/home/bob/a/hogd.tar.gz"], "--archive value 'bob' is too short to scrub"),
])
def test_publish_refuses_a_private_value_it_cannot_scrub(tmp_path, args, why):
    src = _auth_sweep(tmp_path)
    _with_command(src, *args)
    with pytest.raises(PublishError, match=f"cannot publish safely: {re.escape(why)}"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


# Each case: command args, the error text of the failed run, and the values
# that must not be in the output (case ignored, as substrings).
LEAKS = {
    "embedded bucket": (["--bucket", "privatebucket678"],
                        "upload to s3 xprivatebucket678y and privatebucket678-logs failed",
                        ["privatebucket678"]),
    "relative archive dir": (["--archive", "../confidential-archive/hogd.tar.gz"],
                             "cannot read ../confidential-archive/hogd.tar.gz",
                             ["confidential-archive"]),
    "deep home, no dot dir": (["--archive", "/home/coregroup/georgexyz/builds/hogd.tar.gz"],
                              "in /home/coregroup/georgexyz/whitney: georgexyz@coregroup",
                              ["coregroup", "georgexyz"]),
    "apostrophes": (["--ssh-key-name", "bob's laptop key", "--bucket", "it's-mybucket"],
                    "key bob's laptop key refused for it's-mybucket",
                    ["laptop", "it's-mybucket", "mybucket"]),
    "identity name": (["--ssh-identity", "/Users/carolq/.ssh/carolq_prod.pem"],
                      "carolq_prod.pem: permission denied for carolq_prod",
                      ["carolq", "carolq_prod"]),
}


@pytest.mark.parametrize("case", sorted(LEAKS))
def test_publish_leaves_no_private_value(tmp_path, monkeypatch, case):
    args, error, values = LEAKS[case]
    monkeypatch.setattr(Path, "home", lambda: Path("/home/publisher"))
    src = _auth_sweep(tmp_path)
    _with_command(src, *args)
    _with_error(src, error)
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, values) == []
    assert scan_leftovers(out) == []


def test_a_hostname_only_in_a_truncated_file_is_still_scrubbed(tmp_path):
    src = _auth_sweep(tmp_path)
    run = src / _auth_run_name(AUTH_PTS[0], 1)
    (run / "host-facts" / "auth0.json").write_text(
        '{"role": "auth0", "hostname": "secret-host-9", "uname": "Linux secret-host-9 7.0')
    _with_error(src, "connect secret-host-9:7700 refused")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["secret-host-9"]) == []
    assert "Not published (not valid JSON): " in (out / "INDEX.md").read_text()


def test_embedded_ipv6_instance_id_and_account_are_scrubbed(tmp_path):
    assert redact("addr:fd42:88::1 and batch-i-0abc1234def567890-x") == \
        "addr:<ip> and batch-<instance-id>-x"
    src = _auth_sweep(tmp_path)
    for d in (p for p in src.iterdir() if p.is_dir()):
        (d / "aws.json").write_text(json.dumps({"mode": "process", "caller": "user/qq",
                                                "account": "210987654321"}) + "\n")
    _with_error(src, "addr:fd42:88::1 batch-i-0abc1234def567890 in 210987654321x")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["fd42:88::1", "i-0abc1234def567890", "210987654321"]) == []


def test_the_final_check_is_a_plain_substring_search(tmp_path, monkeypatch):
    """With redaction and replacement off, a value inside a longer word is
    still found (no token boundaries), in a file name too."""
    src = _auth_sweep(tmp_path)
    _with_command(src, "--bucket", "privatebucket678")
    _ready_note(src, "xprivatebucket678y")
    monkeypatch.setattr(whitney.publish, "redact", lambda text: text)
    monkeypatch.setattr(whitney.publish.Recorded, "scrub", lambda self, text: text)
    with pytest.raises(PublishError) as e:
        publish([src], tmp_path / "pub")
    assert (f"{_auth_run_name(AUTH_PTS[0], 1)}/server-auth0.jsonl:1: recorded bucket name"
            in str(e.value))
    assert not (tmp_path / "pub").exists()


def test_a_truncated_status_json_is_published_as_a_failed_run(tmp_path):
    src = _auth_sweep(tmp_path)
    run = _auth_run_name(AUTH_PTS[0], 2)
    (src / run / "status.json").write_text('{"status": "ok", "error": null, "sta')
    out = publish([src], tmp_path / "pub")
    status = json.loads((out / AUTH_SWEEP / run / "status.json").read_text())
    assert status == {"status": "failed", "error": "unreadable status.json"}
    md = (out / AUTH_SWEEP / "auth-summary.md").read_text()
    assert f"- {run}: unreadable status.json" in md
    index = (out / "INDEX.md").read_text()
    assert "- Runs: 4 ok, 2 failed" in index
    assert f"Not published (not valid JSON): `{run}/status.json`" in index


@pytest.mark.parametrize("given", ["5e-1", "0.5", "2", "1.25"])
def test_reproduce_keeps_max_hours_as_given(tmp_path, given):
    src = _auth_sweep(tmp_path)
    _with_command(src, "--max-hours", given)
    index = (publish([src], tmp_path / "pub") / "INDEX.md").read_text()
    assert f"--max-hours {given}\n" in index.split("Reproduce:", 1)[1]


# ---- final fix wave D: construct, do not scrub ----------------------------------------
# Every reproduction of the Task 6 cap re-review (task-6-round2-codex-full.txt,
# 1-7) and of the final Codex review (C1, C2, I3).

def _ready_note(root: Path, text: str) -> None:
    """A free-text value in a published file: the first server's ready line."""
    f = root / _auth_run_name(AUTH_PTS[0], 1) / "server-auth0.jsonl"
    lines = f.read_text().splitlines()
    ready = json.loads(lines[0])
    ready["msg"] = text
    f.write_text("\n".join([json.dumps(ready), *lines[1:]]) + "\n")


def test_cap1_the_full_aws_caller_is_collected(tmp_path):
    src = _auth_sweep(tmp_path)
    for d in (p for p in src.iterdir() if p.is_dir()):
        (d / "aws.json").write_text(json.dumps({"mode": "process", "caller": "user/mark"}))
    assert "user/mark" in whitney.publish.recorded_values([src]).values
    _ready_note(src, "run by user/mark")
    _with_error(src, "denied for user/mark")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["user/mark"]) == []


@pytest.mark.parametrize("scenario_arg", ["../confidential-team/scenario.toml",
                                          "/srv/confidential-team/auth-ec2-mldsa65.toml"])
def test_cap2_c1_keep_does_not_take_the_scenario_as_its_value(tmp_path, scenario_arg):
    import shlex
    src = _auth_sweep(tmp_path)
    line = shlex.join(["whitney", "sweep", "--keep", scenario_arg, "--bucket", "b-private-9",
                       "--max-hours", "0.5"])
    for d in (p for p in src.iterdir() if p.is_dir()):
        (d / "command.txt").write_text(f"whitney: {line}\n")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["confidential-team", "/srv", "b-private-9"]) == []
    cmd = (out / AUTH_SWEEP / _auth_run_name(AUTH_PTS[0], 1) / "command.txt").read_text()
    want = "auth-ec2-mldsa65.toml" if "auth-ec2" in scenario_arg else "<scenario>"
    assert cmd == f"whitney: whitney sweep --keep {want} --bucket <bucket> --max-hours 0.5\n"


def test_c1_keep_through_the_cli(tmp_path, fx, monkeypatch):
    """C1 as Codex ran it: the CLI records the command, publish rebuilds it."""
    from fakes import install_cluster, make_archive, KEY, AuthHosts, Clock
    c = Clock()
    monkeypatch.setattr("whitney.auth_run._clock", c.now)
    monkeypatch.setattr("whitney.auth_run._sleep", c.sleep)
    priv = tmp_path / "privatecompany"
    priv.mkdir()
    (priv / "auth-ec2-ed25519.toml").write_text(
        (Path(whitney.publish.REPO) / "scenarios" / "auth-ec2-ed25519.toml").read_text())
    install_cluster(fx, 0, auths=1, authloads=1)
    AuthHosts(fx, auths=1, authloads=1)
    archive = make_archive(tmp_path / "prebuilt", KEY, hogd_ref="v0.1.31")
    archive = archive.relative_to(tmp_path)
    monkeypatch.chdir(tmp_path)
    main(["sweep", "--keep", "privatecompany/auth-ec2-ed25519.toml", "--bucket", "bkt-x",
          "--ssh-key-name", "kname-x", "--operator-cidr", "198.51.100.7/32",
          "--archive", str(archive), "--max-hours", "0.5",
          "--set", "auth_points=[[1, 8, 1]]", "--set", "repetitions=1",
          "--set", "hogd_ref='v0.1.31'", "--set", "availability_zone='us-east-1a'",
          "--set", "ami_id='ami-0123456789abcdef0'", "--set", "region='us-east-1'"], ex=fx)
    (sweep_dir,) = (tmp_path / "results").glob("*-sweep")
    out = publish([sweep_dir], tmp_path / "pub")
    assert _leaks(out, ["privatecompany", "kname-x", "bkt-x"]) == []
    (cmd,) = list(out.rglob("command.txt"))
    assert cmd.read_text().startswith(
        "whitney: whitney sweep --keep auth-ec2-ed25519.toml --bucket <bucket> ")


def test_cap3_values_with_brackets_or_non_ascii_are_not_placeholders(tmp_path):
    src = _auth_sweep(tmp_path)
    _with_command(src, "--ssh-identity", "keys/benchkey<team>.pem",
                  "--archive", "/data/保密档案/hogd.tar.gz")
    _with_error(src, "cannot read /data/保密档案/hogd.tar.gz with benchkey<team>.pem")
    _ready_note(src, "保密档案 benchkey<team>")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["benchkey<team>", "保密档案"]) == []
    rec = whitney.publish.recorded_values([src])
    assert "保密档案" in rec.values and "benchkey<team>.pem" in rec.values


@pytest.mark.parametrize("raw", ['{"networks":[{"hostname":"privatehost902"}]}',
                                 '{"per_server": [{"server": "privatehost902:77'])
def test_cap4_nested_host_names_in_a_left_out_file(tmp_path, raw):
    src = _auth_sweep(tmp_path)
    failed = src / _auth_run_name(AUTH_PTS[2], 2)
    (failed / "load-authload0.json").write_text(raw)  # left out (malformed or not listed)
    (failed / "extra.json").write_text(raw)
    _ready_note(src, "peer privatehost902 up")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatehost902"]) == []


def test_cap4_nested_host_names_in_a_well_formed_file(tmp_path):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[0], 1) / "extra.json").write_text(json.dumps(
        {"a": {"b": [{"c": {"hostname": "deephost77"}}, {"servers": ["deephost78:1"]}]}}))
    _ready_note(src, "deephost77 and deephost78")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["deephost77", "deephost78"]) == []


def test_cap5_embedded_ipv6_and_instance_ids(tmp_path):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[2], 2) / "notes.txt").write_text(
        "peerfd42:992a::4xyz taski-0abcdef0123456789\n")
    _ready_note(src, "peerfd42:992a::4xyz taski-0abcdef0123456789")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["fd42:992a::4", "i-0abcdef0123456789"]) == []


def test_cap6_account_id_inside_a_custom_bucket(tmp_path):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[2], 2) / "notes.txt").write_text(
        "copied to s3://backup-375810654378/prefix\n")
    _ready_note(src, "account 375810654378x")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["375810654378", "backup-375810654378"]) == []


def test_cap7_failed_exec_runs_do_not_publish_the_remote_write_host(tmp_path):
    src = _sweep(tmp_path)
    for name in RUNS:
        d = src / name
        (d / "command.txt").write_text(
            "whitney: whitney sweep scenarios/exec-scaling-l3.toml --bucket b-x9 "
            "--metrics-remote-write https://team.hidden.invalid/REDACTED --max-hours 2\n")
        (d / "metrics.json").unlink()
        (d / "status.json").write_text(json.dumps(
            {"status": "failed", "error": "cluster apply failed: boom", "started_at": "a",
             "finished_at": "b"}, indent=2) + "\n")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["team.hidden.invalid", "hidden.invalid"]) == []
    cmd = (out / SWEEP / RUNS[0] / "command.txt").read_text()
    assert "--metrics-remote-write <url>" in cmd


def test_c2_shell_quoted_identity_in_a_failure(tmp_path):
    import shlex
    src = _auth_sweep(tmp_path)
    ident = "/home/alice/.ssh/privatecompany's-key.pem"
    _with_command(src, "--ssh-identity", ident)
    _with_error(src, "collect authload0 sar: " + shlex.join(
        ["scp", "-i", ident, "ubuntu@203.0.113.50:/var/lib/whitney/sar.bin", "x"])
        + " exited 1: lost connection")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatecompany"]) == []
    st = json.loads((out / AUTH_SWEEP / _auth_run_name(AUTH_PTS[2], 2) / "status.json")
                    .read_text())
    assert st["error"] == "collect failed"


def test_i3_keys_are_never_rewritten():
    rec = whitney.publish.Recorded()
    rec.add("mean", "<key-name>", "--ssh-key-name")
    doc = {"busy_cores_mean": 1.5, "per_server": {"auth0": {"mean_rx_gbps": 2.25}},
           "note": "key mean", "us_per_tx_mean": 3}
    out = whitney.publish._publish_json_text(json.dumps(doc, indent=2) + "\n", rec,
                                             "summary.json", False)
    assert json.loads(out) == {**doc, "note": "key <key-name>"}


def test_i3_a_private_value_inside_a_key_refuses_publish(tmp_path):
    """--ssh-key-name mean: the keys stay (busy_cores_mean is not lost), so
    the recorded-value check finds "mean" in them and publish refuses,
    loudly, instead of dropping measurements."""
    src = _auth_sweep(tmp_path)
    _with_command(src, "--ssh-key-name", "mean")
    with pytest.raises(PublishError, match=r"summary\.json:\d+: recorded SSH key name"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


def test_publish_refuses_when_the_published_summary_differs(tmp_path, monkeypatch):
    src = _auth_sweep(tmp_path)
    real = whitney.publish._publish_json_doc

    def lose_a_number(doc, rec, name):
        out = real(doc, rec, name)
        if name == "summary.json" and isinstance(out, dict) and "busy_cores_mean" in out:
            out = {**out, "busy_cores_mean": None}
        return out
    monkeypatch.setattr(whitney.publish, "_publish_json_doc", lose_a_number)
    with pytest.raises(PublishError, match="summary .* differs"):
        publish([src], tmp_path / "pub")
    assert not (tmp_path / "pub").exists()


def test_failures_are_published_as_categories(tmp_path):
    src = _codex_sweep(tmp_path)
    doc = json.loads((src / "sweep.json").read_text())
    doc.update(aborted=True, abort_reason="tofu -chdir=/home/alice/whitney destroy failed")
    (src / "sweep.json").write_text(json.dumps(doc, indent=2) + "\n")
    out = publish([src], tmp_path / "pub")
    failed = _auth_run_name(AUTH_PTS[2], 2)
    st = json.loads((out / AUTH_SWEEP / failed / "status.json").read_text())
    assert st["error"] == "load failed"
    sw = json.loads((out / AUTH_SWEEP / "sweep.json").read_text())
    assert sw["cleanup"] == [{"rep": 1, "note": "orphaned instances terminated"}]
    assert sw["abort_reason"] == "failed (details in the local run dir)"
    md = (out / AUTH_SWEEP / "auth-summary.md").read_text()
    assert f"- {failed}: load failed\n" in md
    assert md in (out / "INDEX.md").read_text()


@pytest.mark.parametrize("text,category", [
    ("auth0: server not ready after 600 s (unit active, no ready line)\n"
     "auth0 stderr: warming", "server not ready"),
    ("authload1: unit failed (exit-code)\nauthload1: no output", "unit failed; no output"),
    ("collect auth0 sar: skipped: the collection deadline passed", "collect timeout"),
    ("load start skew 0.250 s is above 0.1 s", "load start skew"),
    ("interrupted: KeyboardInterrupt", "interrupted"),
    ("cluster dirty: units not confirmed stopped: auth0: still active", "cluster dirty"),
    ("restart on authload0 exited 1: host is not ready", "host restart failed"),
    ("authload0: 10.0.0.1:7700: call failed: reset", "load failed"),
    ("orphan check failed: aws ec2 describe-instances exited 255", "orphan check failed"),
    ("budget", "budget"),
    ("ssh control failed: No space left on device", "ssh control failed"),
    ("authload0: clock offset -12.5 ms is outside ±10 ms", "clock not synchronised"),
    ("auth0: clock not synchronised (chrony: Not synchronised)", "clock not synchronised"),
    ("auth0: cannot read its clock sync (chronyc -c tracking)", "setup failed"),
    ("auth0: clock source is not Amazon Time Sync", "clock source not Amazon Time Sync"),
    ("unreadable status.json", "unreadable status.json"),
    ("something new and private-ish", "failed (details in the local run dir)"),
])
def test_failure_category(text, category):
    from whitney.publish import failure_category
    assert failure_category(text) == category


def test_scan_finds_an_identity_that_is_not_a_placeholder(tmp_path):
    (tmp_path / "a.txt").write_text("--ssh-identity keys/benchkey<team>.pem\n"
                                    "--ssh-identity <ssh-identity>\n"
                                    "--ssh-identity <home>/.ssh/id_ed25519\n"
                                    "--ssh-identity ~/.ssh/<key>.pem --max-hours 1\n"
                                    "--ssh-identity ~/.ssh/<key>.pemx\n")
    assert scan_leftovers(tmp_path) == ["a.txt:1: SSH identity: --ssh-identity ",
                                        "a.txt:5: SSH identity: --ssh-identity "]


def test_cap6_virtual_host_bucket_and_its_account(tmp_path):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[2], 2) / "notes.txt").write_text(
        "https://teamstore-482910374652.s3.us-west-2.amazonaws.com/k\n")
    _ready_note(src, "teamstore-482910374652 and 482910374652")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["teamstore", "482910374652"]) == []


# ---- opus M2: --exclude in published summaries ---------------------------------------

AUTH_RERUN = "20261218-1300-auth-ec2-mldsa65-v0.1.31-sweep"


def _rerun_sweep(tmp: Path) -> Path:
    """Rep 2 of _auth_sweep run again as a sweep of its own (repetitions = 1)."""
    from make_fixtures import auth_scenario, write_auth_run
    s = auth_scenario(tmp, repetitions=1, auth_points=[list(p) for p in AUTH_PTS],
                      ami_id="ami-0fb2d44dcddd9fb1b", availability_zone="us-west-2c",
                      region="us-west-2")
    root = tmp / "results" / AUTH_RERUN
    for p in AUTH_PTS:
        write_auth_run(root, f"20261218-1300-auth-ec2-mldsa65-v0.1.31-n{p[0]}-c{p[1]}-m{p[2]}-r1",
                       s, tps=1e6 * p[0] + 7)
    (root / "sweep.json").write_text(json.dumps(
        {"seed": 2, "order": [AUTH_PTS], "aborted": False, "abort_reason": None,
         "cleanup": [], "runs": []}, indent=2) + "\n")
    return root


def test_publish_exclude_applies_to_the_summaries_and_is_recorded(tmp_path):
    from whitney.auth_results import load_auth_runs, summarize_auth, write_auth_summary
    src, rerun = _auth_sweep(tmp_path), _rerun_sweep(tmp_path)
    exclude = {(AUTH_SWEEP, 2)}
    out = publish([src, rerun], tmp_path / "pub", exclude=exclude)
    # The sweep's own summary leaves rep 2 out, as auth-report --exclude does.
    write_auth_summary(summarize_auth(load_auth_runs([src], exclude)), tmp_path / "one")
    assert (out / AUTH_SWEEP / "auth-summary.csv").read_bytes() == \
        (tmp_path / "one.csv").read_bytes()
    # The combined report of every published auth sweep, with the exclusion.
    write_auth_summary(summarize_auth(load_auth_runs([src, rerun], exclude)), tmp_path / "all")
    assert (out / "auth-summary.csv").read_bytes() == (tmp_path / "all.csv").read_bytes()
    assert (out / "auth-scaling.png").stat().st_size > 0
    index = (out / "INDEX.md").read_text()
    assert f"- Excluded from the summary: `--exclude {AUTH_SWEEP}:2`" in index
    assert "## Combined auth report" in index
    assert (f"whitney auth-report {AUTH_SWEEP} {AUTH_RERUN} --exclude {AUTH_SWEEP}:2 "
            "--out <report>") in index
    # The excluded rep's files are still published.
    assert (out / AUTH_SWEEP / _auth_run_name(AUTH_PTS[0], 2) / "summary.json").is_file()
    # The exclusion is recorded beside the files, so the summaries can be rebuilt.
    assert json.loads((out / AUTH_SWEEP / "excluded.json").read_text()) == {"reps": [2]}
    assert not (out / AUTH_RERUN / "excluded.json").exists()


def test_publish_exclude_must_name_a_published_auth_rep(tmp_path):
    src = _auth_sweep(tmp_path)
    with pytest.raises(PublishError, match="--exclude nosuch-sweep:1 names no auth sweep"):
        publish([src], tmp_path / "pub", exclude={("nosuch-sweep", 1)})
    with pytest.raises(PublishError, match=f"--exclude {AUTH_SWEEP}:7 matches no run"):
        publish([src], tmp_path / "pub", exclude={(AUTH_SWEEP, 7)})
    assert not (tmp_path / "pub").exists()


def test_cli_publish_exclude(tmp_path, capsys):
    src, rerun = _auth_sweep(tmp_path), _rerun_sweep(tmp_path)
    assert main(["publish", str(src), str(rerun), "--out", str(tmp_path / "pub"),
                 "--exclude", f"{src}:2"]) == 0
    assert f"`--exclude {AUTH_SWEEP}:2`" in (tmp_path / "pub" / "INDEX.md").read_text()


def test_one_auth_sweep_has_no_combined_report(tmp_path):
    out = publish([_auth_sweep(tmp_path)], tmp_path / "pub")
    assert not (out / "auth-summary.csv").exists()
    assert "Combined auth report" not in (out / "INDEX.md").read_text()


# ---- residual pass (final-fix-codex.txt C1-C4, minor 3) ------------------------------

def test_residual_c1_ena_errors_are_categories_on_an_ok_point(tmp_path):
    import shlex
    src = _auth_sweep(tmp_path)
    ident = "/home/alice/.ssh/privatecompany's-key.pem"
    _with_command(src, "--ssh-identity", ident)
    run = _auth_run_name(AUTH_PTS[0], 1)
    doc = json.loads((src / run / "ena.json").read_text())
    doc["after"]["auth0"] = {"error": shlex.join(["ssh", "-i", ident, "ubuntu@203.0.113.10",
                                                  "ethtool -S ens5"]) + " timed out after 20 s"}
    doc["before"]["authload0"] = {"error": "ethtool exited 1: Cannot get stats"}
    (src / run / "ena.json").write_text(json.dumps(doc, indent=2) + "\n")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatecompany"]) == []
    pub = json.loads((out / AUTH_SWEEP / run / "ena.json").read_text())
    assert pub["after"]["auth0"] == {"error": "timeout"}
    assert pub["before"]["authload0"] == {"error": "ethtool failed"}
    assert pub["delta"] == doc["delta"]


def test_residual_c2_status_cleanup_strings_are_categories(tmp_path):
    src = _auth_sweep(tmp_path)
    run = _auth_run_name(AUTH_PTS[0], 1)
    st = json.loads((src / run / "status.json").read_text())
    st["cleanup"] = ["orphan check failed: aws ec2 describe-instances --profile x exited 255: "
                     "\nThe config profile (privatecompany) could not be found"]
    (src / run / "status.json").write_text(json.dumps(st, indent=2) + "\n")
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatecompany", "describe-instances"]) == []
    pub = json.loads((out / AUTH_SWEEP / run / "status.json").read_text())
    assert pub["cleanup"] == ["orphan check failed"]


def _git(repo: Path, *args: str) -> None:
    import subprocess
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    *args], check=True, capture_output=True)


def test_residual_c3_only_committed_scenarios_are_named(tmp_path, monkeypatch):
    from whitney.publish import _scenario_arg
    repo = tmp_path / "repo"
    (repo / "scenarios").mkdir(parents=True)
    monkeypatch.setattr(whitney.publish, "REPO", repo)
    # Not a git checkout: every scenario is a placeholder.
    assert _scenario_arg("scenarios/auth-ec2-ed25519.toml") == "<scenario>"
    _git(repo, "init", "-q")
    (repo / "scenarios" / "privatecompany-bench.toml").write_text("name = 'x'\n")
    _git(repo, "add", "scenarios/privatecompany-bench.toml")
    # Staged in a repo with no commits (no HEAD): not committed.
    assert _scenario_arg("scenarios/privatecompany-bench.toml") == "<scenario>"
    _git(repo, "commit", "-q", "-m", "x")
    (repo / "scenarios" / "staged-only.toml").write_text("name = 'y'\n")
    _git(repo, "add", "scenarios/staged-only.toml")
    assert _scenario_arg("scenarios/privatecompany-bench.toml") == \
        "scenarios/privatecompany-bench.toml"
    assert _scenario_arg("x/privatecompany-bench.toml") == "privatecompany-bench.toml"
    assert _scenario_arg("scenarios/staged-only.toml") == "<scenario>"


@pytest.mark.parametrize("raw", ['{"networks":[{"hostname":"private\\u0068ost902"}]}',
                                 '{"hostname":"private\\u0068ost902"}\n{"x": 1}\n'])
def test_residual_c4_escaped_json_host_names_are_collected(tmp_path, raw):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[2], 2) / "extra.json").write_text(raw)
    _ready_note(src, "peer privatehost902 up")
    assert "privatehost902" in whitney.publish.recorded_values([src]).values
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatehost902"]) == []


def test_residual_every_rep_excluded_is_said_so(tmp_path):
    src, rerun = _auth_sweep(tmp_path), _rerun_sweep(tmp_path)
    out = publish([src, rerun], tmp_path / "pub", exclude={(AUTH_RERUN, 1)})
    index = (out / "INDEX.md").read_text()
    section = index.split(f"## {AUTH_RERUN}", 1)[1].split("\n## ", 1)[0]
    assert "different scenarios" not in section
    assert "Every repetition of this sweep is excluded from the summary" in section
    assert f"uv run whitney sweep scenarios/auth-ec2-mldsa65.toml" in section



# ---- residual pass 2 (residual-codex.txt C1, C2) -------------------------------------

def test_residual2_c1_a_cut_off_jsonl_still_decodes_its_whole_records(tmp_path):
    src = _auth_sweep(tmp_path)
    (src / _auth_run_name(AUTH_PTS[2], 2) / "extra.jsonl").write_text(
        '{"hostname":"private\\u0068ost902"}\n{"event":\n')
    _ready_note(src, "peer privatehost902 up")
    assert "privatehost902" in whitney.publish.recorded_values([src]).values
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, ["privatehost902"]) == []


@pytest.mark.parametrize("caller,secret", [('user/private\\u0063ompany', "privatecompany"),
                                          ('user\\/mark', "user/mark")])
def test_residual2_c2_escaped_aws_caller(tmp_path, caller, secret):
    src = _auth_sweep(tmp_path)
    for d in (p for p in src.iterdir() if p.is_dir()):
        (d / "aws.json").write_text('{"mode": "process", "caller": "' + caller + '"}\n')
    _ready_note(src, f"run by {secret}")
    assert secret.lower() in whitney.publish.recorded_values([src]).values
    out = publish([src], tmp_path / "pub")
    assert _leaks(out, [secret]) == []
