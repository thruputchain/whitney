"""Public docs: required phrases present, stale ones gone, links resolve."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
METHODOLOGY = ROOT / "docs" / "methodology.md"
USAGE = ROOT / "docs" / "usage.md"
README = ROOT / "README.md"
DOCS = (README, METHODOLOGY, USAGE)


def test_methodology_has_required_phrases():
    text = METHODOLOGY.read_text()
    for p in ("Ed25519", "support hosts", "strict-increment", "warm-up", "tmpfs", "r8a.16xlarge",
              "r8a.24xlarge", "per-tx", "contract execution", 'uniquifier_layout = "per-sender"',
              "original runner", "### Core scaling", "AllowedCPUs=0-<K-1>", "thread pool",
              "### One executor per L3", "shared_cpu_list", "K must be a multiple of L",
              "### Allocator", 'exec_allocator = "jemalloc"', "glibc malloc",
              "## Per-second metrics", "Vector 0.43.0", "output of `whitney publish`",
              "hogd#4545", "hogd#4564", "event block and the db snapshot first"):
        assert p in text, f"methodology.md lacks: {p}"


def test_readme_shows_results_and_how_to_reproduce():
    text = README.read_text()
    for p in ("## Results", "## Reproduce the results", "results/published/", "whitney build",
              "whitney sweep", "whitney summarize", "whitney chart", "ec2-smoke-single",
              "Always destroy", "docs/methodology.md", "docs/usage.md", "1.17M", "7.02M"):
        assert p in text, f"README.md lacks: {p}"


def test_usage_covers_running():
    text = USAGE.read_text()
    for p in ("## AWS credentials", "aws login", "credential_process", "--aws-creds env",
              "## EC2 capacity", "InsufficientInstanceCapacity", "--apply-timeout",
              "Capacity Reservation", "## Cost and cleanup", "Dead-man switch",
              "### Scenario keys", "`exec_cores`", "`exec_per_l3`", "`exec_allocator`",
              "`txs_per_block_per_core`", "`--cores <K>`", "### Storage", "ebs_iops",
              "## Metrics", "--metrics-remote-write", "WHITNEY_REMOTE_WRITE_BEARER_TOKEN",
              "### Publish", "git add -f results/published/<name>", "`<ip>`", "INDEX.md",
              "## Results format", "-n<N>-c<K>-r<rep>", "exec-setup.json", "9200 + 64 × h + i"):
        assert p in text, f"usage.md lacks: {p}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_docs_name_no_private_details(path):
    text = path.read_text().lower()
    for p in ("stellar", "sdf", "grafana.net", "nightly"):
        assert p not in text, f"{path.name} names {p}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_docs_name_only_shipped_scenarios(path):
    shipped = {p.stem for p in (ROOT / "scenarios").glob("*.toml")}
    named = set(re.findall(r"`(exec-[a-z0-9-]+|ec2-smoke-[a-z]+)`", path.read_text()))
    assert named <= shipped, f"{path.name} names scenarios that do not ship: {named - shipped}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_relative_links_resolve(path):
    for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", path.read_text()):
        if target.startswith("http"):
            continue
        assert (path.parent / target).exists(), f"{path.name} links to missing {target}"


def test_methodology_covers_the_auth_tier():
    text = METHODOLOGY.read_text()
    for p in ("## Auth tier", "busy cores", "us/tx", "p50", "p99", "load CPU",
              "`unix_s`", "`window_start_unix`", "`window_end_unix`", "sadf -U",
              "time zone", "midnight", "0 and 0", "### Load headroom", "24 Gbps",
              "48 busy cores", "`[1, 64, 2]`", "`[1, 64, 4]`", "5%", "### Network cap",
              "3,660", "predicted", "measured receive bytes per tx", "off scale",
              "30 Gbps", "1.0M tx/s", "expected finding", "ENA", "exactly 5% passes",
              "unpaired repetitions",
              "diagnostics, not acceptance criteria", "median of the per-repetition",
              "--exclude"):
        assert p in text, f"methodology.md lacks: {p}"


def test_usage_covers_auth_on_ec2():
    text = USAGE.read_text()
    for p in ("## Auth tier (EC2)", "whitney auth-report", "--exclude <sweep dir>:<rep>",
              "auth-summary.md", "auth-scaling.png", "--budget-usd", "--usd-per-instance-hour",
              "planning guard", "not a hard cap", "--max-hours", "shutdown timer",
              "`--keep` cannot go with `--budget-usd`", "always destroys its cluster",
              "-n<N>-c<K>-m<M>-r<rep>", "summary.json", "units.json", "ena.json",
              "load-<role>.err", "server-<role>.jsonl", "sar/<role>.csv", "repetitions = 1",
              "the `.err` files", "`mem_total_kb`", "the host name column is the role",
              "does not parse", "never the names of files it left out", "--max-hours"):
        assert p in text, f"usage.md lacks: {p}"


def _commands(block: str) -> list[list[str]]:
    import shlex
    return [shlex.split(c) for c in block.replace("\\\n", " ").splitlines() if c.strip()]


def test_usage_auth_reproduce_command_parses():
    """The auth reproduce commands in usage.md parse with whitney's own parser
    (placeholders filled in), so every option they name exists."""
    from whitney.cli import build_parser
    text = USAGE.read_text().split("## Auth tier (EC2)", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"```sh\n(.*?)```", text, re.S)
    cmds = [c for b in blocks for c in _commands(b)]
    seen = set()
    for c in cmds:
        assert c[:3] == ["uv", "run", "whitney"], c
        argv = [re.sub(r"<your-ip>", "192.0.2.1", a) for a in c[3:]]
        argv = [a.replace("<usd>", "5").replace("<usd-left>", "4") for a in argv]
        args = build_parser().parse_args(argv)
        seen.add(args.command)
        if args.command == "sweep":
            assert args.scenario in ("scenarios/auth-ec2-ed25519.toml",
                                     "scenarios/auth-ec2-mldsa65.toml")
            assert (ROOT / args.scenario).is_file()
    assert {"sweep", "auth-report", "publish"} <= seen


def test_usage_describes_the_off_scale_cap_note():
    text = USAGE.read_text()
    assert "hidden when" not in text
    assert "off scale" in text


def test_usage_describes_the_round_2_publish_rules():
    text = USAGE.read_text()
    for p in ("cannot publish safely", "plain substring", "also files it leaves out",
              "inside a longer word", "Two sweep dirs with the same name are an error",
              "as it was given", "unreadable status.json"):
        assert p in text, p
