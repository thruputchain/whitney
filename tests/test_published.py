"""The committed reference results in results/published: every run still
loads as ok, the committed summary is what today's code makes from the
published files, and no private detail is in them."""
import json
from pathlib import Path

import pytest

from whitney.auth_results import load_auth_runs, summarize_auth, tree_kind, write_auth_summary
from whitney.publish import scan_leftovers
from whitney.results import load_runs, summarize, write_summary

PUBLISHED = Path(__file__).resolve().parents[1] / "results" / "published"
ALL_SWEEPS = sorted(PUBLISHED.glob("*/*-sweep")) if PUBLISHED.is_dir() else []
SWEEPS = [p for p in ALL_SWEEPS if tree_kind(p) == "exec"]
AUTH_SWEEPS = [p for p in ALL_SWEEPS if tree_kind(p) == "auth"]
DIRS = sorted(p for p in PUBLISHED.iterdir() if p.is_dir()) if PUBLISHED.is_dir() else []


def _excluded(sweeps: list[Path]) -> set[tuple[str, int]]:
    """The reps publish --exclude left out of the summaries (excluded.json)."""
    return {(s.name, rep) for s in sweeps if (s / "excluded.json").is_file()
            for rep in json.loads((s / "excluded.json").read_text())["reps"]}


def _none_found(what: str):
    if not PUBLISHED.is_dir():
        pytest.skip("no results/published")
    pytest.fail(f"results/published has no {what}")


@pytest.mark.parametrize("sweep", SWEEPS or [None], ids=lambda p: p.name if p else "none")
def test_published_sweep_reproduces_its_summary(sweep, tmp_path):
    if sweep is None:
        _none_found("sweep dirs")
    runs = load_runs(sweep)
    assert runs and {r.status for r in runs} == {"ok"}, [(r.dir.name, r.error) for r in runs]
    committed = sorted(sweep.glob("summary-b*.csv"))
    assert committed
    for csv in committed:
        batch_size = int(csv.stem.removeprefix("summary-b"))
        write_summary(summarize(runs, batch_size), tmp_path / csv.stem)
        for suffix in (".csv", ".md"):
            got = (tmp_path / (csv.stem + suffix)).read_bytes()
            assert got == csv.with_suffix(suffix).read_bytes(), csv.with_suffix(suffix)


@pytest.mark.parametrize("root", DIRS or [None], ids=lambda p: p.name if p else "none")
def test_published_results_hold_no_private_details(root):
    if root is None:
        _none_found("result dirs")
    assert scan_leftovers(root) == []


def test_published_summaries_unchanged(tmp_path):
    """Every committed summary under results/published regenerates to the same bytes."""
    if not PUBLISHED.is_dir():
        pytest.skip("no results/published")
    committed = sorted(PUBLISHED.rglob("summary-b*.csv"))
    assert committed
    for n, csv in enumerate(committed):
        out = tmp_path / str(n)
        out.mkdir()
        write_summary(summarize(load_runs(csv.parent), int(csv.stem.removeprefix("summary-b"))),
                      out / csv.stem)
        for suffix in (".csv", ".md"):
            assert (out / (csv.stem + suffix)).read_bytes() == csv.with_suffix(suffix).read_bytes()


@pytest.mark.parametrize("sweep", AUTH_SWEEPS or [None], ids=lambda p: p.name if p else "none")
def test_published_auth_sweep_reproduces_its_summary(sweep, tmp_path):
    """An auth sweep's committed auth-summary is what today's code makes from
    its published files. None are published yet: then nothing to check."""
    if sweep is None:
        pytest.skip("no auth sweeps in results/published")
    write_auth_summary(summarize_auth(load_auth_runs([sweep], _excluded([sweep]))),
                       tmp_path / "auth-summary")
    for suffix in (".csv", ".md"):
        got = (tmp_path / f"auth-summary{suffix}").read_bytes()
        assert got == (sweep / f"auth-summary{suffix}").read_bytes(), suffix


@pytest.mark.parametrize("root", [d for d in DIRS if (d / "auth-summary.csv").is_file()] or [None],
                         ids=lambda p: p.name if p else "none")
def test_published_combined_auth_report_reproduces(root, tmp_path):
    """A combined auth report is what today's code makes from every auth sweep
    beside it, less the reps their excluded.json lists."""
    if root is None:
        pytest.skip("no combined auth report in results/published")
    sweeps = [s for s in AUTH_SWEEPS if s.parent == root]
    write_auth_summary(summarize_auth(load_auth_runs(sweeps, _excluded(sweeps))),
                       tmp_path / "auth-summary")
    for suffix in (".csv", ".md"):
        got = (tmp_path / f"auth-summary{suffix}").read_bytes()
        assert got == (root / f"auth-summary{suffix}").read_bytes(), suffix
