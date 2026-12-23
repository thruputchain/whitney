"""External commands: the Exec protocol, the real implementation, redaction."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from subprocess import CompletedProcess
from collections.abc import Mapping
from typing import IO, Callable, NamedTuple, Protocol

# Per-call environment changes: a str sets the variable, None removes it.
EnvOverride = Mapping[str, "str | None"]

# A URL query string can hold a signature (S3 presigned URLs). Logs, errors,
# and result files keep the URL up to "?" only.
_URL_QUERY = re.compile(r"(https?://[^\s?'\"]+)\?[^\s'\"]*")


def redact(text: str) -> str:
    return _URL_QUERY.sub(r"\1?<redacted>", text)


def tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.rstrip().splitlines()[-lines:])


def partial_output(exc: BaseException) -> str:
    """What a command printed before an interrupt stopped it ("" if unknown)."""
    out = getattr(exc, "partial_output", "")
    return out if isinstance(out, str) else ""


def _attach_partial_output(exc: BaseException, out: str) -> None:
    try:
        exc.partial_output = out  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        pass


class Exec(Protocol):
    """Runs argv. env changes the child's environment (the caller's env
    otherwise). secret=True means stdout holds secrets: it is not echoed
    and not put in a CommandError or partial output. A child still running
    after timeout seconds is stopped like on an interrupt, and the call
    raises CommandTimeout (also with check=False)."""

    def __call__(self, argv: list[str], *, cwd: Path | None = None, check: bool = True,
                 env: EnvOverride | None = None, secret: bool = False,
                 timeout: float | None = None) -> CompletedProcess[str]: ...


def child_env(env: EnvOverride | None) -> dict[str, str] | None:
    """os.environ with env applied, or None (inherit) when env is empty."""
    if not env:
        return None
    out = dict(os.environ)
    for k, v in env.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


class CommandError(RuntimeError):
    """A command exited non-zero. The message is redacted."""

    def __init__(self, cp: CompletedProcess[str], what: str | None = None):
        self.returncode = cp.returncode
        self.stdout = cp.stdout or ""
        self.stderr = cp.stderr or ""
        argv = cp.args if isinstance(cp.args, list) else [str(cp.args)]
        out = tail(self.stderr) or tail(self.stdout)
        msg = f"{shlex.join(str(a) for a in argv)} {what or f'exited {cp.returncode}'}"
        super().__init__(redact(f"{msg}: {out}" if out else msg))


class CommandTimeout(CommandError):
    """A command ran past its timeout and was stopped (SIGTERM, then the
    grace time, then SIGKILL). stdout and stderr hold what it printed."""

    def __init__(self, cp: CompletedProcess[str], timeout: float):
        self.timeout = timeout
        super().__init__(cp, f"did not finish within {timeout:g} s and was stopped")


# How long a child gets to exit after SIGTERM when whitney is interrupted.
# tofu uses it to finish in-flight API calls and write its state.
STOP_GRACE_SECONDS = 300


class SubprocessExec:
    """Runs commands, captures stdout and stderr, and echoes both (redacted).

    Children run in their own session, so a terminal hangup or Ctrl-C reaches
    only whitney. If whitney is interrupted while a child runs, the child gets
    SIGTERM and up to STOP_GRACE_SECONDS to exit (then SIGKILL), and the
    interrupt goes on up to the cleanup code, with what the child printed
    so far in its partial_output attribute.
    """

    def __init__(self, echo: IO[str] | None = sys.stderr,
                 stop_grace: float = STOP_GRACE_SECONDS):
        self.echo = echo
        self.stop_grace = stop_grace

    def __call__(self, argv: list[str], *, cwd: Path | None = None, check: bool = True,
                 env: EnvOverride | None = None, secret: bool = False,
                 timeout: float | None = None) -> CompletedProcess[str]:
        return self.start(argv, cwd=cwd, check=check, env=env, secret=secret,
                          timeout=timeout).wait()

    def start(self, argv: list[str], *, cwd: Path | None = None, check: bool = True,
              env: EnvOverride | None = None, secret: bool = False,
              timeout: float | None = None) -> _Child:
        """Start argv and return at once; wait() then finishes it as
        __call__ would. timeout counts from now."""
        argv = [str(a) for a in argv]
        self._say("+ " + shlex.join(argv))
        p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True,
                             env=child_env(env))
        child = _Child(self, p, argv, check, secret, timeout)
        try:
            for t in child.readers:
                t.start()
                child.started.append(t)
        except BaseException as e:
            child.abort(e)
            raise
        return child

    def _pump(self, stream: IO[str], into: list[str], echo: bool) -> None:
        for line in stream:
            into.append(line)
            if echo:
                self._say(line.rstrip("\n"))

    def _stop(self, p: subprocess.Popen, term_at: list[float]) -> None:
        """SIGTERM (once), wait out the grace from that SIGTERM, then SIGKILL."""
        if p.poll() is not None:
            return
        if not term_at:
            p.terminate()
            term_at.append(time.monotonic())
        left = self.stop_grace - (time.monotonic() - term_at[0])
        try:
            p.wait(timeout=max(0.0, left))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()

    def _say(self, line: str) -> None:
        if self.echo is None:
            return
        try:
            print(redact(line), file=self.echo, flush=True)
        except OSError:  # the terminal may be gone (SIGHUP); keep running
            self.echo = None


class _Child:
    """One child of SubprocessExec.start: its process, reader threads and
    deadline."""

    def __init__(self, ex: SubprocessExec, p: subprocess.Popen, argv: list[str], check: bool,
                 secret: bool, timeout: float | None):
        self.ex, self.p, self.argv, self.check, self.secret = ex, p, argv, check, secret
        self.timeout = timeout
        self.end = None if timeout is None else time.monotonic() + timeout
        self.out: list[str] = []
        self.err: list[str] = []
        self.readers = [threading.Thread(target=ex._pump, args=(p.stdout, self.out, not secret),
                                         daemon=True),
                        threading.Thread(target=ex._pump, args=(p.stderr, self.err, True),
                                         daemon=True)]
        # Readers whose start() returned: only those can be joined. CPython
        # sets ident before a thread is joinable, so ident does not tell.
        self.started: list[threading.Thread] = []
        self.term_at: list[float] = []  # when SIGTERM went out; never send a second one
        self.overdue = False  # done() saw its deadline pass before it exited

    def done(self) -> bool:
        """For run_parallel: whether wait() returns without waiting. A child
        past its deadline gets SIGTERM here, once, and is done when it exits
        or its stop grace is over (wait() then SIGKILLs it). One that exits
        after its deadline counts as timed out, to within the poll interval."""
        now = time.monotonic()
        late = self.end is not None and now >= self.end
        # Known limit (as before run_parallel collected children as they end):
        # wait() joins the output readers without a bound, so a descendant
        # that keeps the pipes open blocks it. ssh and scp children do not.
        if self.p.poll() is not None:
            self.overdue = self.overdue or late
            return True
        if not late:
            return False
        if not self.overdue:
            self.overdue = True
            self.ex._say(f"whitney: {self.argv[0]} ran past {self.timeout:g} s; stopping it")
        self.terminate()
        # No SIGTERM went out if it exited since the poll above: the grace
        # then counts from the deadline, and the next done() sees the exit.
        since = self.term_at[0] if self.term_at else self.end
        return now - since >= self.ex.stop_grace

    def terminate(self) -> None:
        """SIGTERM once, without waiting (stop() waits)."""
        if self.p.poll() is None and not self.term_at:
            self.p.terminate()
            self.term_at.append(time.monotonic())

    def abort(self, e: BaseException, attach: bool = True) -> None:
        """On an interrupt: stop the child (SIGTERM, the grace, SIGKILL),
        give e what it printed (attach), close the pipes."""
        self.ex._stop(self.p, self.term_at)
        for t in self.started:  # the child is gone, so the pipes reach EOF
            t.join(timeout=5)
        if attach:
            _attach_partial_output(e, "".join(self.err) if self.secret
                                   else "".join(self.out) + "".join(self.err))
        self._close()

    def _close(self) -> None:
        for stream in (self.p.stdout, self.p.stderr):
            if stream is not None and not any(t.is_alive() for t in self.readers):
                stream.close()

    def wait(self) -> CompletedProcess[str]:
        p, timed_out = self.p, False
        try:
            try:
                p.wait(timeout=None if self.end is None
                       else max(0.0, self.end - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                self.ex._say(f"whitney: {self.argv[0]} ran past {self.timeout:g} s; stopping it")
                self.ex._stop(p, self.term_at)  # SIGTERM first: tofu cancels and writes its state
            for t in self.readers:
                t.join()
            p.wait()
        except BaseException as e:
            # An interrupt in the grace after the deadline SIGTERM waits out
            # that grace: OpenTofu exits at once on a second signal and can
            # lose its state.
            self.abort(e)
            raise
        finally:
            self._close()
        cp = CompletedProcess(self.argv, p.returncode, "".join(self.out), "".join(self.err))
        shown = CompletedProcess(self.argv, cp.returncode, "", cp.stderr) if self.secret else cp
        if timed_out or self.overdue:
            raise CommandTimeout(shown, self.timeout or 0)
        if self.check and cp.returncode != 0:
            raise CommandError(shown)
        return cp


# How often run_parallel looks at its running children (s).
POLL_S = 0.02
# How many children run_parallel runs at once.
PARALLEL_LIMIT = 16


class Done(NamedTuple):
    result: CompletedProcess[str] | Exception  # what the call returned, or raised
    at: float  # when the caller got it (clock())


def _resolve(job: tuple[list[str], dict]) -> tuple[list[str], dict]:
    """A job with a callable timeout read now (it may raise)."""
    argv, kw = job
    t = kw.get("timeout")
    return (argv, {**kw, "timeout": t()}) if callable(t) else (argv, kw)


def run_parallel(ex: Exec, jobs: list[tuple[list[str], dict]], limit: int = PARALLEL_LIMIT,
                 clock: Callable[[], float] = time.monotonic,
                 on_start: Callable[[], None] | None = None) -> list[Done]:
    """Run jobs ((argv, keyword arguments of ex)) at most limit at once, in
    waves, and return one Done per job, in order. A job's Exception is its
    result; an interrupt stops every child still running and is raised. An
    ex without start() (a test fake) runs them one after another.

    A timeout may be a callable (the time left of a deadline): it is read
    when the job's wave starts, so a later wave gets only what is left. An
    Exception it raises (the deadline passed) is the job's result, and the
    job is not started. on_start (if any) is called as each job starts.
    Each child is collected when it is done, so it is stopped at its own
    deadline whatever the others do (see _Child.done)."""
    start = getattr(ex, "start", None)
    out: list[Done] = []
    for i in range(0, len(jobs), limit):
        wave = jobs[i:i + limit]
        if start is None:
            for job in wave:
                try:
                    argv, kw = _resolve(job)
                    if on_start is not None:
                        on_start()
                    r: CompletedProcess[str] | Exception = ex(argv, **kw)
                except Exception as e:  # noqa: BLE001 - the job's result
                    r = e
                out.append(Done(r, clock()))
            continue
        ready: list = []
        for job in wave:  # every timeout of the wave, read at its start
            try:
                ready.append(_resolve(job))
            except Exception as e:  # noqa: BLE001 - not started: its result
                ready.append(e)
        running: list = []
        try:
            for job in ready:
                if isinstance(job, Exception):
                    running.append(job)
                    continue
                argv, kw = job
                try:
                    running.append(start(argv, **kw))
                    if on_start is not None:
                        on_start()
                except Exception as e:  # noqa: BLE001 - could not start: its result
                    running.append(e)
            # Collect each child when it is done (it exited, or its own
            # deadline stopped it), not in order: a slow child must not hold
            # back a later child's timeout.
            results: list[Done | None] = [None] * len(running)
            pending = {}
            for i, h in enumerate(running):
                if isinstance(h, Exception):
                    results[i] = Done(h, clock())
                else:
                    pending[i] = h
            while pending:
                for i, h in list(pending.items()):
                    if getattr(h, "done", None) is not None and not h.done():
                        continue  # a handle without done() (a test fake) is waited at once
                    try:
                        r = h.wait()
                    except Exception as e:  # noqa: BLE001 - the job's result
                        r = e
                    results[i] = Done(r, clock())
                    del pending[i]
                if pending:
                    time.sleep(POLL_S)
            out.extend(d for d in results if d is not None)
        except BaseException as e:
            alive = [h for h in running if not isinstance(h, Exception)]
            for h in alive:  # SIGTERM to all first, then wait out each grace
                if hasattr(h, "terminate"):
                    h.terminate()
            for h in alive:
                if hasattr(h, "abort"):
                    h.abort(e, attach=False)
            raise
    return out
