"""SubprocessExec: output capture, redaction, secrets, timeouts, and signals."""
import io
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from fakes import PRESIGNED, SIGNATURE
from whitney.cli import Terminated, _signals_raise
from whitney.proc import CommandError, CommandTimeout, SubprocessExec


def test_command_error_redacts():
    cp = subprocess.CompletedProcess(["curl", PRESIGNED], 22, "", f"fetch {PRESIGNED} failed\n")
    msg = str(CommandError(cp))
    assert SIGNATURE not in msg and "exited 22" in msg and "failed" in msg


def test_subprocess_exec_captures_and_redacts():
    echo = io.StringIO()
    ex = SubprocessExec(echo=echo)
    cp = ex(["sh", "-c", f"echo out; echo err >&2; echo '{PRESIGNED}'"])
    assert cp.returncode == 0 and cp.stdout == f"out\n{PRESIGNED}\n" and cp.stderr == "err\n"
    assert "out" in echo.getvalue() and "err" in echo.getvalue()
    assert SIGNATURE not in echo.getvalue()
    with pytest.raises(CommandError, match="exited 3: bad"):
        ex(["sh", "-c", "echo bad >&2; exit 3"])
    assert ex(["sh", "-c", "exit 3"], check=False).returncode == 3


def test_subprocess_exec_env_overrides(monkeypatch):
    monkeypatch.setenv("WHITNEY_T_KEEP", "kept")
    monkeypatch.setenv("WHITNEY_T_DROP", "secret")
    ex = SubprocessExec(echo=None)
    script = 'echo "$WHITNEY_T_KEEP|${WHITNEY_T_DROP-unset}|$WHITNEY_T_NEW"'
    cp = ex(["sh", "-c", script], env={"WHITNEY_T_DROP": None, "WHITNEY_T_NEW": "new"})
    assert cp.stdout == "kept|unset|new\n"
    assert ex(["sh", "-c", script]).stdout == "kept|secret|\n"  # no override: caller's env


def test_subprocess_exec_secret_output_not_echoed():
    echo = io.StringIO()
    ex = SubprocessExec(echo=echo)
    # The argv never holds the secret; only the output does.
    cp = ex(["sh", "-c", "k=AKIA; echo ${k}SECRET; echo warn >&2"], secret=True)
    assert cp.stdout == "AKIASECRET\n"
    assert "AKIASECRET" not in echo.getvalue() and "warn" in echo.getvalue()
    with pytest.raises(CommandError) as e:
        ex(["sh", "-c", "k=AKIA; echo ${k}SECRET; exit 2"], secret=True)
    assert "AKIASECRET" not in str(e.value) and "AKIASECRET" not in echo.getvalue()


def test_subprocess_exec_timeout_stops_the_child_gracefully():
    ex = SubprocessExec(echo=None, stop_grace=10)
    start = time.monotonic()
    with pytest.raises(CommandTimeout) as e:
        ex(["sh", "-c", "trap 'echo cancelled; exit 1' TERM; echo started; "
                        "while :; do sleep 0.1; done"], timeout=0.5, check=False)
    assert time.monotonic() - start < 5
    assert e.value.stdout == "started\ncancelled\n"  # SIGTERM, then the child's own exit
    assert e.value.timeout == 0.5 and "did not finish within 0.5 s" in str(e.value)
    assert ex(["sh", "-c", "echo quick"], timeout=5).stdout == "quick\n"


def test_subprocess_exec_keeps_partial_output_on_interrupt():
    import signal

    ex = SubprocessExec(echo=None, stop_grace=5)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt) as e:
            ex(["sh", "-c", "echo partial; exec sleep 30"])
    finally:
        timer.cancel()
    assert e.value.partial_output == "partial\n"


def test_secret_output_not_in_partial_output():
    import signal

    ex = SubprocessExec(echo=None, stop_grace=5)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt) as e:
            ex(["sh", "-c", "k=AKIA; echo ${k}SECRET; echo note >&2; exec sleep 30"], secret=True)
    finally:
        timer.cancel()
    assert e.value.partial_output == "note\n"


def test_interrupt_in_the_stop_grace_sends_no_second_sigterm():
    """OpenTofu exits at once on a second signal and can lose its state."""
    import signal

    ex = SubprocessExec(echo=None, stop_grace=10)
    # The child counts SIGTERMs and exits 1 s after the first one.
    script = ("trap 'echo term; t=1' TERM; i=0; while :; do sleep 0.1; "
              "if [ -n \"$t\" ]; then i=$((i+1)); [ $i -ge 10 ] && exit 0; fi; done")
    timer = threading.Timer(0.6, os.kill, (os.getpid(), signal.SIGINT))  # in the grace
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt) as e:
            ex(["sh", "-c", script], timeout=0.3)
    finally:
        timer.cancel()
    assert e.value.partial_output.count("term") == 1


def test_signal_stops_a_real_child(tmp_path):
    pidfile = tmp_path / "pid"
    main_thread = threading.main_thread().ident
    timer = threading.Timer(0.5, signal.pthread_kill, (main_thread, signal.SIGTERM))
    ex = SubprocessExec(echo=None, stop_grace=10)
    start = time.monotonic()
    with _signals_raise(), pytest.raises(Terminated, match="received SIGTERM"):
        timer.start()
        ex(["sh", "-c", f"echo $$ > {pidfile}; exec sleep 30"])
    assert time.monotonic() - start < 10
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):  # stopped and reaped
        os.kill(pid, 0)


def test_child_runs_in_its_own_session():
    cp = SubprocessExec(echo=None)([sys.executable, "-c", "import os; print(os.getsid(0))"])
    assert int(cp.stdout) != os.getsid(0)


def test_dead_terminal_does_not_stop_commands():
    class DeadTTY:
        def write(self, s):
            raise OSError(5, "Input/output error")

        def flush(self):
            raise OSError(5, "Input/output error")
    cp = SubprocessExec(echo=DeadTTY())(["sh", "-c", "echo still-ran"])
    assert cp.stdout == "still-ran\n"


def test_interrupt_before_the_second_reader_starts(monkeypatch):
    """A signal between the two reader starts must reach the caller as is:
    joining the reader that never started would raise RuntimeError instead."""
    real = threading.Thread
    started = []

    class Thread(real):
        def start(self):
            if started:  # the second reader: the interrupt lands first
                raise KeyboardInterrupt("before the second reader")
            started.append(self)
            super().start()
    monkeypatch.setattr(threading, "Thread", Thread)
    ex = SubprocessExec(echo=None, stop_grace=5)
    with pytest.raises(KeyboardInterrupt, match="before the second reader"):
        ex(["sh", "-c", "echo hi; sleep 30"])


def test_interrupt_while_a_reader_is_starting(monkeypatch):
    """CPython sets a thread's ident before join() accepts it: an interrupt
    landing there must reach the caller as is, not as a join RuntimeError."""
    real = threading.Thread
    started = []

    class Thread(real):
        def start(self):
            if started:
                self._ident = 4242  # half-started: ident set, not joinable
                raise KeyboardInterrupt("while the second reader starts")
            started.append(self)
            super().start()
    monkeypatch.setattr(threading, "Thread", Thread)
    ex = SubprocessExec(echo=None, stop_grace=5)
    with pytest.raises(KeyboardInterrupt, match="while the second reader starts"):
        ex(["sh", "-c", "echo hi; sleep 30"])


# ---- run_parallel ------------------------------------------------------------------


def test_run_parallel_runs_children_at_once():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None)
    start = time.monotonic()
    done = run_parallel(ex, [(["sh", "-c", f"sleep 0.5; echo {i}"], {}) for i in range(4)])
    assert time.monotonic() - start < 1.5  # not 2 s one after another
    assert [d.result.stdout for d in done] == ["0\n", "1\n", "2\n", "3\n"]
    assert all(d.at >= start + 0.4 for d in done)


def test_run_parallel_bounds_the_children_at_once():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None)
    start = time.monotonic()
    run_parallel(ex, [(["sleep", "0.4"], {}) for _ in range(4)], limit=2)
    assert time.monotonic() - start >= 0.75  # two waves


def test_run_parallel_keeps_each_failure_and_timeout():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=5)
    done = run_parallel(ex, [(["sh", "-c", "echo bad >&2; exit 3"], {}),
                             (["sh", "-c", "exit 4"], {"check": False}),
                             (["sleep", "30"], {"timeout": 0.3}),
                             (["sh", "-c", "echo ok"], {"timeout": 5})])
    assert isinstance(done[0].result, CommandError) and "exited 3: bad" in str(done[0].result)
    assert done[1].result.returncode == 4
    assert isinstance(done[2].result, CommandTimeout)
    assert done[3].result.stdout == "ok\n"


def test_run_parallel_timeout_counts_from_each_start():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=5)
    start = time.monotonic()
    done = run_parallel(ex, [(["sleep", "0.6"], {}), (["sleep", "30"], {"timeout": 0.3})])
    assert isinstance(done[1].result, CommandTimeout)
    assert time.monotonic() - start < 2


def test_run_parallel_a_slow_child_does_not_hold_back_a_later_timeout():
    """Each child is stopped at its own deadline, and one that ends after it
    is a timeout, even while an earlier child is still running."""
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=5)
    start = time.monotonic()
    done = run_parallel(ex, [(["sleep", "0.6"], {"timeout": 2}),
                             (["sleep", "0.4"], {"timeout": 0.1}),
                             (["sleep", "30"], {"timeout": 0.1})])
    assert done[0].result.returncode == 0
    assert isinstance(done[1].result, CommandTimeout)
    assert isinstance(done[2].result, CommandTimeout)
    assert done[2].at - start < 0.5  # stopped at its deadline, not after the first child
    assert done[1].at < done[0].at  # collected when done, results still in job order


def test_run_parallel_a_child_ignoring_sigterm_does_not_block_the_others():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=1)
    start = time.monotonic()
    done = run_parallel(ex, [(["sh", "-c", "trap '' TERM; exec sleep 30"], {"timeout": 0.1}),
                             (["sleep", "30"], {"timeout": 0.3})])
    assert all(isinstance(d.result, CommandTimeout) for d in done)
    assert done[1].at - start < 0.8  # not after the first child's 1 s grace
    assert done[0].at - start < 3


def test_child_done_when_it_exits_during_the_deadline_stop():
    """It exits between done()'s poll and terminate()'s: no SIGTERM went out,
    and done() must not fail on that."""
    from whitney.proc import _Child

    class P:
        stdout = stderr = None
        polls = iter([None, 0])

        def poll(self):
            return next(self.polls, 0)

    c = _Child(SubprocessExec(echo=None, stop_grace=5), P(), ["x"], False, False, 0.0)
    c.end = time.monotonic() - 10
    assert c.done() is True and c.overdue and c.term_at == []


def test_run_parallel_interrupt_stops_every_child(tmp_path):
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=5)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    start = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            run_parallel(ex, [(["sh", "-c", f"echo $$ > {tmp_path}/{i}; exec sleep 30"], {})
                              for i in range(3)])
    finally:
        timer.cancel()
    assert time.monotonic() - start < 5
    for i in range(3):
        with pytest.raises(ProcessLookupError):  # stopped and reaped
            os.kill(int((tmp_path / str(i)).read_text()), 0)


def test_run_parallel_without_start_runs_one_after_another():
    from whitney.proc import run_parallel
    seen = []

    def ex(argv, **kw):
        seen.append(argv)
        if argv == ["boom"]:
            raise CommandError(subprocess.CompletedProcess(argv, 1, "", ""))
        return subprocess.CompletedProcess(argv, 0, "x", "")
    done = run_parallel(ex, [(["a"], {}), (["boom"], {}), (["b"], {})])
    assert seen == [["a"], ["boom"], ["b"]]
    assert isinstance(done[1].result, CommandError) and done[2].result.stdout == "x"


class _Late(Exception):
    pass


def test_run_parallel_each_wave_gets_the_time_left():
    """Residual I2 (Codex: 24 stalled copies, a 0.3 s deadline, waves of 16
    and 8): a callable timeout is read when its wave starts, so the second
    wave gets what the first left; a wave after the deadline is not started
    and each of its jobs gets the deadline's exception."""
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None, stop_grace=5)
    end = time.monotonic() + 0.3

    def left():
        t = end - time.monotonic()
        if t <= 0:
            raise _Late("the phase deadline passed")
        return t
    start = time.monotonic()
    done = run_parallel(ex, [(["sleep", "30"], {"timeout": left}) for _ in range(24)], limit=16)
    assert time.monotonic() - start < 0.6  # was 0.632 s: the second wave got its own 0.3 s
    assert all(isinstance(d.result, CommandTimeout) for d in done[:16])
    assert all(isinstance(d.result, _Late) for d in done[16:])


def test_run_parallel_callable_timeout_without_start():
    from whitney.proc import run_parallel
    now = [0.0]
    seen = []

    def ex(argv, **kw):
        seen.append(kw["timeout"])
        now[0] += 4
        return subprocess.CompletedProcess(argv, 0, "", "")

    def left():
        if now[0] >= 10:
            raise _Late("late")
        return 10 - now[0]
    done = run_parallel(ex, [(["a"], {"timeout": left}) for _ in range(4)])
    assert seen == [10, 6, 2]
    assert isinstance(done[3].result, _Late)



def test_run_parallel_reports_each_start():
    from whitney.proc import run_parallel
    ex = SubprocessExec(echo=None)
    started = []
    run_parallel(ex, [(["true"], {}), (["false"], {"check": False})],
                 on_start=lambda: started.append(1))
    assert started == [1, 1]
