"""Publish: a clean copy of sweep or run dirs to commit as a reference result.

Copies an allowlist of small files from each run dir, replaces private
details with placeholders, writes the summary and chart again from the
copied files, and writes INDEX.md.

Two layers, so a detail one misses the other catches:
- redact: patterns for what private details look like (addresses, EC2
  host names, instance ids, bucket names, home paths, ARNs, the values of
  private flags).
- Recorded: the private values the source dirs themselves record (every
  address and host name, instance ids, the private flags' values in
  command.txt, the runner's home and user name, account ids), whatever
  they look like, collected from the raw text of every source file before
  anything is written. Each is replaced wherever it appears (also inside a
  longer word). A private value too short or too common to replace safely
  makes publish refuse, naming its source. Publish also fails, writing
  nothing, if any value is still in an output file or dir name or text
  (INDEX.md, summaries and charts too): a plain substring search.
Neither depends on who publishes (the publisher's HOME plays no part).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from whitney.auth_results import (AuthRun, load_auth_runs, run_kind, summarize_auth, tree_kind,
                                  write_auth_summary)
from whitney.config import ScenarioError, _key, _val, fields_for, load_scenario
from whitney.proc import redact as redact_url_queries
from whitney.results import Run, load_runs, summarize, write_summary

# Run dir files that are published. host-facts/*.json is published too.
RUN_FILES = ("scenario.resolved.toml", "manifest.json", "archive.sha256", "status.json",
             "trials.jsonl", "exec-setup.json", "roles.json", "metrics.json", "runner.log",
             "command.txt")
HOST_FACTS = "host-facts"
# An auth run dir (kind = "auth"), as whitney.auth_run.auth_once and the sweep
# write it: these files, and the AUTH_ROLE_FILES of each role. Left out:
# aws.json, the binary sar/<role>.bin (sar/<role>.csv has its samples), and
# the servers' and loads' stderr (.err: free text; status.json has the
# error). host-facts are cut to AUTH_FACTS, and the sar host name column
# is set to the role.
AUTH_RUN_FILES = ("scenario.resolved.toml", "manifest.json", "archive.sha256", "status.json",
                  "command.txt", "summary.json", "units.json", "ena.json", "timings.json")
AUTH_ROLE_FILES = re.compile(r"^(?:host-facts/(?:auth|authload)\d+\.json"
                             r"|sar/(?:auth|authload)\d+\.csv"
                             r"|server-auth\d+\.jsonl"
                             r"|load-authload\d+\.json)$")
# The keys of a published auth host-facts file (_auth_facts).
AUTH_FACTS = ("role", "instance_type", "kernel", "cpu_model", "mem_total_kb", "nic", "ethtool_l")
# What an exec run dir or sweep dir leaves out that INDEX.md names; any
# other file left out is only counted (its name could be private).
_KNOWN_LEFT_OUT = ("aws.json", "daemon-logs/", "metrics/", "sar/")
SWEEP_FILES = ("sweep.json",)
# Written again from the published files, so never copied.
_REGENERATED = re.compile(r"^(?:(summary|scaling)-b\d+\.(csv|md|svg|png)"
                          r"|auth-summary\.(?:csv|md)|auth-scaling\.(?:svg|png))$")
_RUN_NAME = re.compile(r"-n\d+(?:-c\d+)?(?:-m\d+)?-r\d+$")

_KEEP_IPS = {"127.0.0.1", "0.0.0.0", "::1", "::"}
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_H6 = r"[0-9A-Fa-f]{1,4}"
# Also embedded after a colon (addr:fd42:88::1): a match starts at the
# first group that is not preceded by a letter, digit or dot.
_IPV6 = re.compile(rf"(?<![0-9A-Za-z.])(?:(?:{_H6}:){{7}}{_H6}"
                   rf"|(?:{_H6}:){{1,7}}:(?:{_H6}(?::{_H6}){{0,6}})?"
                   rf"|::(?:{_H6}:){{0,6}}{_H6})(?![0-9A-Za-z:])")
_EC2_DNS = re.compile(r"(?<![A-Za-z0-9.-])(?:ec2-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}\.[A-Za-z0-9.-]*"
                      r"amazonaws\.com|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:compute|ec2)"
                      r"\.internal)(?![A-Za-z0-9-])")
_EC2_HOST = re.compile(r"(?<![A-Za-z0-9])ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}"
                       r"(?:\.[A-Za-z0-9-]+)*")
_INSTANCE = re.compile(r"(?<![A-Za-z0-9])i-[0-9a-f]{8,17}(?![0-9a-f])")  # also batch-i-...
_BUCKET = re.compile(r"whitney-runs-\d{12}-[a-z0-9-]+")
_S3_URL = re.compile(r"s3://[^\s'\"]+"
                     r"|https?://[A-Za-z0-9.<>-]*\bs3[.-][A-Za-z0-9.-]*amazonaws\.com[^\s'\"]*")
_HOME = re.compile(r"/(?:Users|home)/[^\s'\"<>]*")
_HOME_LEFT = re.compile(r"/(?:Users|home)/[^/\s'\"<>]+")  # the scan: any home path
_ARN = re.compile(r"arn:aws[a-z-]*:[^\s'\"]+")
_SSH_KEY_NAME = re.compile(r"(--ssh-key-name[ =])(?!<key-name>)('[^']*'|\S+)")
# Flags whose values are private, whatever they look like.
_FLAG = re.compile(r"(--(?:bucket|ssh-identity|archive)[ =])('[^']*'|\"[^\"]*\"|[^\s'\"]+)")


def _ip(m: re.Match) -> str:
    text = m.group(0)
    if text in _KEEP_IPS or any(int(o) > 255 for o in text.split(".")):
        return text
    return "<ip>"


def _ip6(m: re.Match) -> str:
    return m.group(0) if m.group(0) in _KEEP_IPS else "<ip>"


def _home(m: re.Match) -> str:
    """A path under /home or /Users. /Users/<user> is a home. Under /home a
    home may be one or more levels down (/home/<group>/<user>): the path up
    to its first dot dir (.ssh, .aws, ...) is <home>; with none, the whole
    path is <path>. Never a user name."""
    parts = m.group(0).split("/")
    if parts[1] == "Users":
        return "/".join(["<home>", *parts[3:]])
    for i in range(2, len(parts)):
        if parts[i].startswith("."):
            return "/".join(["<home>", *parts[i:]])
    return "<path>"


def _flag(m: re.Match) -> str:
    flag, value = m.group(1), m.group(2).strip("'\"")
    if "<" in value:  # a placeholder already
        return m.group(0)
    if flag.startswith("--bucket"):
        return f"{flag}<bucket>"
    if flag.startswith("--ssh-identity"):
        return f"{flag}<ssh-identity>"
    if value.startswith(("/", "~")):  # --archive: the file name only
        return flag + shlex.quote(PurePosixPath(value).name)
    return m.group(0)


def redact(text: str) -> str:
    """text with private details replaced by placeholders."""
    text = _S3_URL.sub("<s3-url>", text)  # first, so it takes the query string too
    text = redact_url_queries(text)
    text = _ARN.sub("<arn>", text)
    text = _BUCKET.sub("<bucket>", text)
    text = _FLAG.sub(_flag, text)
    text = _EC2_DNS.sub("<host>", text)
    text = _EC2_HOST.sub("<host>", text)
    text = _INSTANCE.sub("<instance-id>", text)
    text = _IPV4.sub(_ip, text)
    text = _IPV6.sub(_ip6, text)
    text = _HOME.sub(_home, text)
    return _SSH_KEY_NAME.sub(r"\1<key-name>", text)


# What the leftover scan looks for, by name.
LEFTOVERS: tuple[tuple[str, re.Pattern], ...] = (
    ("IPv4 address", _IPV4),
    ("IPv6 address", _IPV6),
    ("EC2 host name", _EC2_HOST),
    ("EC2 DNS name", _EC2_DNS),
    ("instance id", _INSTANCE),
    ("bucket name", re.compile(r"whitney-runs-\d{12}")),
    ("S3 URL", _S3_URL),
    ("home path", _HOME_LEFT),
    ("ARN", _ARN),
    ("presigned URL", re.compile(r"X-Amz-(?:Signature|Credential|Security-Token)", re.I)),
    ("SSH key name", re.compile(r"--ssh-key-name[ =](?!<key-name>)")),
    ("bucket", re.compile(r"--bucket[ =](?!<bucket>)")),
    # Its value must be a placeholder (benchkey<team>.pem is not), or the
    # reproduce command's ~/.ssh/<key>.pem.
    ("SSH identity", re.compile(r"--ssh-identity[ =](?!<|~/\.ssh/<key>\.pem(?:\s|$))")),
)


# ---- private values the source dirs record ------------------------------------------

# What each placeholder stands for, in the check's messages.
_WHAT = {"<ip>": "IP address", "<host>": "host name", "<instance-id>": "instance id",
         "<bucket>": "bucket name", "<key-name>": "SSH key name",
         "<ssh-identity>": "SSH identity file", "<home>": "home path", "<user>": "user name",
         "<path>": "path", "<account>": "account id", "<arn>": "ARN",
         "<aws-id>": "AWS caller name"}
# Every placeholder publish writes: the explicit set, so a private value
# that merely contains "<" or ">" is never taken for one.
PLACEHOLDERS = frozenset({*_WHAT, "<s3-url>", "<scenario>", "<archive>", "<url>", "<value>",
                          "<arg>", "<set>", "<redacted>", "<your-ip>"})
# Names that are not private wherever they come from: the public repo's
# own dirs, standard dot dirs, and words that name nothing.
_PUBLIC = frozenset({"", ".", "..", "~", "home", "users", ".ssh", ".aws", ".config",
                     ".whitney-cache", "whitney", "scenarios", "results", "localhost",
                     "none", "null", "unknown"})
# Too common to search for or replace in published text (Whitney's own
# words, OS accounts). A private value that is one of these, or shorter
# than _MIN_LEN, makes publish refuse.
_TOO_COMMON = frozenset({
    "ubuntu", "root", "admin", "user", "ec2-user", "auth", "authload", "exec", "runner",
    "event", "single", "indexer", "linux", "sweep", "status", "summary", "server", "load",
    "host", "true", "false", "test", "data"})
_MIN_LEN = 4
# aws.json's caller (not a private source by itself; never published):
# only parts at least this long are collected, so a short name (a user
# "mark") does not make every "BENCHMARKS" a hit.
_CALLER_MIN_LEN = 6
_ROLE = re.compile(r"^(?:auth|authload|exec|db|event|indexer|runner|single)\d*$")
# JSON keys whose values name a host.
_HOST_KEYS = re.compile(r"^(?:host|hostname|fqdn|dns|ip|ipv4|ipv6|addr|address|mac|"
                        r"instance_id|server|servers|[a-z0-9_]*_(?:ip|ips|host|hostname|dns|"
                        r"addr|address))$", re.I)
_HOST_PORT = re.compile(r"^\[?([^\s\[\]]+?)\]?:\d+$")
# A JSON "key": "value" or "key": [..] in raw text, also cut off at the end.
_RAW_STR = r'"((?:[^"\\]|\\.)*)(?:"|$)'
# A JSON "key": in raw text; the value is read from where it ends (so keys
# nested inside the value are found too: finditer does not consume them).
_RAW_KEY = re.compile(r'"([A-Za-z0-9_]{1,64})"\s*:\s*')
# Embedded anywhere, also after letters (peerfd42:992a::4, taski-0abc...):
# collected as weak values (never refused), on top of the strict patterns.
_IPV6_LOOSE = re.compile(rf"(?:{_H6}:){{7}}{_H6}|(?:{_H6}:){{1,7}}:(?:{_H6}(?::{_H6}){{0,6}})?")
_INSTANCE_LOOSE = re.compile(r"(?<!am)i-[0-9a-f]{8,17}(?![0-9a-f])")  # not an AMI id
_RAW_UNAME = re.compile(r'"uname"\s*:\s*"[^"\s]+\s+([^"\s]+)')
_ACCOUNT_WORD = re.compile(r"account[\w\s\"':=-]{0,12}?(?<!\d)(\d{12})(?!\d)", re.I)


class Recorded:
    """Private values the source dirs record, each with its placeholder
    (recorded_values). scrub replaces them in a text, anywhere, ignoring
    case; find says which are in a text, as plain substrings. problems:
    private values too short or too common to replace safely (publish
    refuses)."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}  # lower-case value -> placeholder
        self.problems: list[str] = []
        self._pat: re.Pattern | None = None

    def add(self, value: object, placeholder: str, source: str) -> None:
        """A value from a private source (source names it in a problem)."""
        if not isinstance(value, str):
            return
        v = value.strip()
        low = v.lower()
        if v in PLACEHOLDERS or low in _PUBLIC or v in _KEEP_IPS or not re.search(r"\w", v):
            return
        why = ("too short" if len(v) < _MIN_LEN else
               "too common" if low in _TOO_COMMON or _ROLE.match(low) else None)
        if why:
            problem = f"cannot publish safely: {source} value {v!r} is {why} to scrub"
            if problem not in self.problems:
                self.problems.append(problem)
            return
        if low not in self.values:  # the first placeholder stays
            self.values[low] = placeholder
            self._pat = None

    def add_weak(self, value: str, placeholder: str, min_len: int) -> None:
        """A value from a source that is not private by itself: skipped,
        never refused, when short or common."""
        v = value.strip()
        if len(v) >= min_len and v.lower() not in _TOO_COMMON | _PUBLIC and v not in PLACEHOLDERS:
            self.add(v, placeholder, "")

    def _pattern(self) -> re.Pattern | None:
        if self._pat is None and self.values:
            alts = "|".join(re.escape(v) for v in sorted(self.values, key=lambda v: (-len(v), v)))
            self._pat = re.compile(alts, re.I)
        return self._pat

    def scrub(self, text: str) -> str:
        pat = self._pattern()
        return pat.sub(lambda m: self.values[m.group(0).lower()], text) if pat else text

    def find(self, text: str) -> list[str]:
        """The placeholder of each recorded value that is in text: a plain
        substring search, ignoring case (independent of scrub)."""
        low = text.lower()
        return [p for v, p in self.values.items() if v in low]


# The top dir of an absolute path that is a system dir, not a name.
_SYSTEM_TOP = frozenset({"srv", "data", "tmp", "opt", "mnt", "var", "usr", "media"})


def _path_parts(path: str) -> list[str]:
    """The dir names of a path (not its last part), minus the public ones
    and a system top dir (/srv, /data, ...)."""
    parts = path.replace("\\", "/").split("/")[:-1]
    return [x for i, x in enumerate(parts) if x.lower() not in _PUBLIC
            and not (i == 1 and parts[0] == "" and x in _SYSTEM_TOP)]


def _add_home(rec: Recorded, path: str) -> None:
    """A path under /home or /Users: the home and the names that may be user
    names, at any depth (/home/<group>/<user>): every dir name under /home
    up to the first dot dir, and the last part if it has no dot (it may be
    a dir); under /Users, the user."""
    parts = path.split("/")
    if len(parts) < 3:
        return
    if parts[1] == "Users":
        rec.add(parts[2], "<user>", "home path")
        rec.add("/".join(parts[:3]), "<home>", "home path")
        return
    names = []
    for i, x in enumerate(parts[2:], start=2):
        if x.startswith("."):
            rec.add("/".join(parts[:i]), "<home>", "home path")
            break
        if i == len(parts) - 1 and "." in x:
            break
        names.append(x)
    for x in names:
        rec.add(x, "<user>", "home path")


def _ip_or_host(value: str) -> str:
    return ("<ip>" if _IPV4.fullmatch(value) or _IPV6.fullmatch(value)
            else "<instance-id>" if _INSTANCE.fullmatch(value) else "<host>")


def _host(text: str) -> str:
    """The host of "host:port" or "[v6]:port"; text if it is no such thing
    (an IPv6 address alone is not host:port)."""
    if _IPV6.fullmatch(text):
        return text
    m = _HOST_PORT.match(text)
    return m.group(1) if m else text


def _add_tokens(rec: Recorded, text: str) -> None:
    """From the raw text of any file (also one that does not parse):
    addresses, EC2 host names, instance ids, ARNs and account ids, bucket
    names, home paths, and the host names of JSON host keys and uname."""
    for m in _IPV4.finditer(text):
        if _ip(m) == "<ip>":
            rec.add(m.group(0), "<ip>", "address")
    for m in _IPV6.finditer(text):
        rec.add(m.group(0), "<ip>", "address")
    for pat in (_EC2_DNS, _EC2_HOST):
        for m in pat.finditer(text):
            rec.add(m.group(0), "<host>", "host name")
    for m in _INSTANCE.finditer(text):
        rec.add(m.group(0), "<instance-id>", "instance id")
    for m in _ARN.finditer(text):
        rec.add(m.group(0), "<arn>", "ARN")
        for acct in re.findall(r":(\d{12}):", m.group(0)):
            rec.add(acct, "<account>", "account id")
    for m in re.finditer(r"s3://([^/\s'\"]+)|\b([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])"
                         r"\.s3[.-][a-z0-9.-]*amazonaws\.com", text):
        bucket = m.group(1) or m.group(2)  # s3://<bucket>/ or <bucket>.s3...amazonaws.com
        rec.add(bucket, "<bucket>", "bucket")
        for acct in re.findall(r"(?<!\d)\d{12}(?!\d)", bucket):
            rec.add(acct, "<account>", "account id in a bucket name")
    for m in _BUCKET.finditer(text):
        rec.add(m.group(0), "<bucket>", "bucket")
        rec.add(re.search(r"\d{12}", m.group(0)).group(0), "<account>", "account id")
    for m in _ACCOUNT_WORD.finditer(text):
        rec.add(m.group(1), "<account>", "account id")
    for m in re.finditer(r"(?<![\w.~-])/(?:home|Users)/[^\s'\"<>:;,)\]]+", text):
        _add_home(rec, m.group(0).rstrip("."))
    for m in _RAW_UNAME.finditer(text):
        rec.add(m.group(1), "<host>", "host name (uname)")
    for m in _RAW_KEY.finditer(text):
        if _HOST_KEYS.match(m.group(1)):
            for v in _raw_strings(text, m.end()):
                v = v.replace('\\"', '"')
                rec.add(_host(v), _ip_or_host(_host(v)), f"host name ({m.group(1)})")
    for m in _IPV6_LOOSE.finditer(text):
        v = m.group(0)  # "::" or 8 groups (not a time), two groups and a digit (not std::io)
        if len([g for g in v.split(":") if g]) >= 2 and any(c.isdigit() for c in v):
            rec.add_weak(v, "<ip>", 6)
    for m in _INSTANCE_LOOSE.finditer(text):
        rec.add(m.group(0), "<instance-id>", "instance id")


def _raw_strings(text: str, i: int) -> list[str]:
    """The string value at text[i:] (a JSON value in raw text, maybe cut
    off): a string, or the strings directly inside a list (not inside a
    nested object or list: their keys are scanned on their own)."""
    if text.startswith('"', i):
        m = re.compile(_RAW_STR).match(text, i)
        return [m.group(1)] if m else []
    if not text.startswith("[", i):
        return []
    out, depth, j = [], 0, i + 1
    lit = re.compile(_RAW_STR)
    while j < len(text):
        c = text[j]
        if c == '"':
            m = lit.match(text, j)
            if depth == 0:
                out.append(m.group(1))
            j = m.end()
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            if depth == 0:
                break
            depth -= 1
        j += 1
    return out


# ---- failures, published as categories ---------------------------------------------

# Each line of an error, by the first pattern it matches (searched, in this
# order), is one category. Errors carry command lines, host output, and paths:
# publish writes only the categories, never the text.
_FAILURES: tuple[tuple[str, str], ...] = (
    (r"^interrupted\b", "interrupted"),
    (r"cluster dirty", "cluster dirty"),
    (r"^budget$", "budget"),
    (r"cluster apply failed", "cluster apply failed"),
    (r"^ssh control failed", "ssh control failed"),
    (r"^orphan check failed", "orphan check failed"),
    (r"^orphaned instances NOT terminated", "orphaned instances NOT terminated"),
    (r"^orphaned instances terminated", "orphaned instances terminated"),
    (r"^unreadable status\.json$", "unreadable status.json"),
    (r"^no run dir$", "no run dir"),
    (r"^no status\.json$", "no status.json"),
    (r"^no scenario\.resolved\.toml$", "no scenario.resolved.toml"),
    (r"\bcollect\b.*\bskipped\b|^collect timeout$", "collect timeout"),
    (r"\bcollect\b", "collect failed"),
    (r"^restart on |^host restart failed$", "host restart failed"),
    (r"clock not synchronised|clock offset .* is outside", "clock not synchronised"),
    (r"clock source is not Amazon", "clock source not Amazon Time Sync"),
    (r"host facts|: mkdir |cannot read its clock|^setup failed$", "setup failed"),
    (r"not started: the .* deadline passed|^start timeout$", "start timeout"),
    (r"systemd-run|^unit start failed$", "unit start failed"),
    (r"server not ready|during the ready wait|no ready line", "server not ready"),
    (r"still running at the deadline|^load timeout$", "load timeout"),
    (r"^load start skew\b", "load start skew"),
    (r"unit failed", "unit failed"),
    (r"no output", "no output"),
    (r"abandoned", "load abandoned"),
    (r"failed txs", "failed txs"),
    (r"no sar |fewer than two reports", "no sar data"),
    (r"cache_miss|^cache miss$", "cache miss"),
    (r"no final stop line|without unix_s|^bad server output$", "bad server output"),
    (r"runner timed out", "runner timed out"),
    (r"^runner exited|trials\.jsonl is empty|^runner failed$", "runner failed"),
    (r"exec setup|exec layout|exec hosts|not applied on|^exec setup failed$",
     "exec setup failed"),
    (r"^authload\d+(?: stderr)?: |^load failed$", "load failed"),
    (r"^auth\d+(?: stderr)?: |^server failed$", "server failed"),
    (r"ethtool exited|^ethtool failed$", "ethtool failed"),
    (r"no nic in host facts|^no nic$", "no nic"),
    (r"timed out|^timeout$", "timeout"),
)
FAILURE_UNKNOWN = "failed (details in the local run dir)"
FAILURE_CATEGORIES = frozenset({c for _, c in _FAILURES} | {FAILURE_UNKNOWN})
_STDERR_LINE = re.compile(r"^\S+ stderr: ")


def failure_category(text: str) -> str:
    """What publish writes for an error: the categories of its lines (in
    order, once each, "; " between), never the text; FAILURE_UNKNOWN when
    no line has one (a line without one, such as a stderr tail or a
    command's output, adds nothing). Categories map to themselves."""
    if all(x in FAILURE_CATEGORIES for x in text.split("; ")):
        return text
    found: list[str] = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or _STDERR_LINE.match(line):
            continue
        cat = next((c for pat, c in _FAILURES if re.search(pat, line)), None)
        if cat is not None and cat not in found:
            found.append(cat)
    return "; ".join(found) or FAILURE_UNKNOWN


# The files with free-text failures in them (_failure_text).
_FAILURE_FILES = ("status.json", "sweep.json", "ena.json")


def _failure_text(name: str, path: tuple[str | int, ...], value: str) -> str:
    """A free-text failure value (by file and key path) as its category, any
    other value as is: status.json's error and cleanup notes (strings),
    sweep.json's abort_reason and cleanup and run notes, and every error
    of ena.json (an ssh or ethtool failure, also on an ok point)."""
    if name == "ena.json":
        return failure_category(value) if path and path[-1] == "error" else value
    if path in (("error",), ("abort_reason",)) or (
            len(path) == 2 and path[0] == "cleanup" and isinstance(path[1], int)) or (
            len(path) == 3 and path[0] in ("cleanup", "runs") and path[2] in ("note", "error")):
        return failure_category(value)
    return value


# ---- the whitney command line, parsed with the CLI's own parser ---------------------


def _cli_options(command: str) -> dict[str, argparse.Action] | None:
    """The options of `whitney <command>` (whitney.cli.build_parser), by
    flag; None for a command the CLI does not have."""
    from whitney.cli import build_parser
    sub = next(a for a in build_parser()._actions
               if isinstance(a, argparse._SubParsersAction))
    p = sub.choices.get(command)
    if p is None:
        return None
    return {opt: a for a in p._actions for opt in a.option_strings}


class _Arg(NamedTuple):
    flag: str | None  # "--x" (a known option), None for a positional
    value: str | None  # None: a flag that takes none
    eq: bool  # written as --x=value
    known: bool  # a flag of the command, or a positional it takes


def parse_command(line: str) -> tuple[str, list[_Arg]] | None:
    """A "whitney: ..." line of command.txt, as the CLI parses it: (the
    command, its arguments in order). Which options take a value comes from
    the CLI's parser (so --keep takes none). None: not a whitney line.
    ValueError: it does not parse as shell words."""
    label, _, cmd = line.partition(": ")
    if label != "whitney":
        return None
    args = shlex.split(cmd)
    command = args[1] if len(args) > 1 else ""
    opts = _cli_options(command) or {}
    out: list[_Arg] = []
    i, rest = 2, False
    while i < len(args):
        a = args[i]
        if not rest and a == "--":
            rest = True
        elif not rest and a.startswith("-") and len(a) > 1:
            flag, eq, value = a.partition("=")
            act = opts.get(flag)
            if act is None:
                out.append(_Arg(flag, value if eq else None, bool(eq), False))
            elif act.nargs == 0:
                out.append(_Arg(flag, None, False, not eq))
            elif eq:
                out.append(_Arg(flag, value, True, True))
            elif i + 1 < len(args):
                out.append(_Arg(flag, args[i + 1], False, True))
                i += 1
            else:
                out.append(_Arg(flag, None, False, True))
        else:
            out.append(_Arg(None, a, False, True))
        i += 1
    return command, out


# Options whose values are published as given when they have the form below.
_NUMBER = re.compile(r"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
_DURATION = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?(?:h|m|s|ms|us|ns))+$")
_VERBATIM = {"--seed": _NUMBER, "--max-hours": _NUMBER, "--runner-timeout": _NUMBER,
             "--budget-usd": _NUMBER, "--usd-per-instance-hour": _NUMBER, "--n": _NUMBER,
             "--cores": _NUMBER, "--instance-create-timeout": _DURATION,
             "--apply-timeout": _DURATION}
_CHOICES = ("--arch", "--aws-creds")
# A --set value: a TOML literal of plain characters (no path, no placeholder).
_SET_VALUE = re.compile(r"^[A-Za-z0-9_.,:'\"\[\]{}= +-]*$")
_ARCHIVE_NAME = re.compile(r"^whitney-[A-Za-z0-9._-]+\.tar\.gz$")
_PRIVATE_FLAGS = {"--bucket": "<bucket>", "--ssh-key-name": "<key-name>",
                  "--ssh-identity": "<ssh-identity>", "--metrics-remote-write": "<url>"}
_PATH_FLAGS = ("--ssh-identity", "--archive", "--out", "--results-root", "--cache")


def _committed_scenarios() -> frozenset[str]:
    """The file names of the scenarios in this repo's committed HEAD tree
    (not the index: a staged file is not committed). None when git cannot
    say (no checkout, no HEAD): then no scenario name is published."""
    try:
        cp = subprocess.run(["git", "-C", str(REPO), "ls-tree", "-r", "--name-only", "HEAD",
                             "--", "scenarios"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if cp.returncode != 0:
        return frozenset()
    return frozenset(PurePosixPath(x).name for x in cp.stdout.splitlines()
                     if re.fullmatch(r"scenarios/[A-Za-z0-9._-]+\.toml", x))


def _scenario_arg(value: str) -> str:
    """The scenario path: as given when it is scenarios/<a committed file>,
    the file name when that is a committed scenario's, else <scenario>."""
    name = PurePosixPath(value).name
    if name not in _committed_scenarios():
        return "<scenario>"
    return value if value == f"scenarios/{name}" else name


def _archive_arg(value: str) -> str:
    """--archive: a whitney archive's name (in .whitney-cache/ as given),
    else <archive>."""
    if "://" in value:
        return "<archive>"
    path = PurePosixPath(value)
    if not _ARCHIVE_NAME.match(path.name):
        return "<archive>"
    return value if value == f".whitney-cache/{path.name}" else path.name


def _set_arg(value: str) -> str:
    key, eq, v = value.partition("=")
    from whitney.config import Scenario
    if not eq or key.split(".")[0] not in {f.name for f in fields(Scenario)}:
        return "<set>"
    return value if v.isascii() and _SET_VALUE.match(v) else f"{key}=<value>"


def _published_value(flag: str | None, value: str, opts: dict[str, argparse.Action],
                     positional: int) -> tuple[str, bool]:
    """(what publish writes for one argument value, whether it is written
    as given, so shell-quoted)."""
    if flag is None:
        return (_scenario_arg(value), True) if positional == 0 else ("<arg>", False)
    if flag in _VERBATIM:
        return (value, True) if _VERBATIM[flag].match(value) else ("<value>", False)
    if flag in _CHOICES:
        act = opts.get(flag)
        return ((value, True) if act is not None and act.choices and value in act.choices
                else ("<value>", False))
    if flag == "--set":
        out = _set_arg(value)
        return (out, True) if out == value else (out, False)
    if flag == "--operator-cidr":
        prefix = value.rpartition("/")[2] if "/" in value else ""
        return ("<ip>" + (f"/{prefix}" if prefix.isdigit() else ""), False)
    if flag == "--archive":
        out = _archive_arg(value)
        return out, out != "<archive>"
    return _PRIVATE_FLAGS.get(flag, "<value>"), False


def _construct_whitney(line: str) -> str:
    """A whitney line of command.txt, built again from its parsed arguments:
    only allowlisted values as given (shell-quoted), every other value a
    placeholder, unknown flags as <arg>."""
    parsed = parse_command(line)  # ValueError: refused when collecting
    assert parsed is not None
    command, args = parsed
    opts = _cli_options(command)
    if opts is None:
        return "whitney: whitney <arg>"
    words, positional = ["whitney", command], 0
    for a in args:
        if not a.known or (a.flag is not None and a.flag not in opts):
            words.append("<arg>")
            continue
        if a.value is None:
            words.append(a.flag)
            continue
        text, given = _published_value(a.flag, a.value, opts, positional)
        if a.flag is None:
            positional += 1
        text = shlex.quote(text) if given and text not in PLACEHOLDERS else text
        if a.flag is None:
            words.append(text)
        elif a.eq:
            words.append(f"{a.flag}={text}")
        else:
            words += [a.flag, text]
    return "whitney: " + " ".join(words)


# A word of the runner line published as is.
_RUNNER_WORD = re.compile(r"^(?:[A-Za-z0-9_./,=:+-]+|&&|2>&1)$")


def _construct_runner(line: str) -> str:
    """runner: the remote command whitney built from scenario fields and
    fixed paths. Published as is when every word is plain, else withheld."""
    try:
        words = shlex.split(line.partition(": ")[2])
    except ValueError:
        words = []
    if words and all(_RUNNER_WORD.match(w) for w in words):
        return "runner: " + " ".join(words)
    return "runner: <not published>"


def _construct_command(text: str) -> str:
    """command.txt, line by line: whitney and runner lines built again
    (_construct_whitney, _construct_runner); any other line is dropped."""
    out = []
    for line in text.splitlines():
        label = line.partition(": ")[0]
        if label == "whitney":
            out.append(_construct_whitney(line))
        elif label == "runner":
            out.append(_construct_runner(line))
    return "".join(x + "\n" for x in out)


def _path_arg(flag: str | None, value: str) -> bool:
    """A path (not a URL: an s3:// archive is redact's and its bucket's)."""
    return "://" not in value and (flag in _PATH_FLAGS or (flag is None and "/" in value))


def _add_command(rec: Recorded, text: str, where: str) -> None:
    """The private values of the whitney lines of command.txt, from their
    parsed arguments (parse_command): private flags, the remote-write host,
    and the dir names of every path."""
    for line in text.splitlines():
        try:
            parsed = parse_command(line)
        except ValueError as e:
            raise PublishError(f"{where}: cannot parse the whitney command: {e}") from None
        for a in parsed[1] if parsed else []:
            value = a.value
            if value is None or value in PLACEHOLDERS:
                continue
            flag, name = a.flag, a.flag or "path argument"
            if flag == "--metrics-remote-write":
                host = re.sub(r"^[a-z]+://", "", value).split("/", 1)[0].rsplit("@", 1)[-1]
                rec.add(host.split(":")[0], "<host>", flag)
            elif flag in _PRIVATE_FLAGS:
                rec.add(value, _PRIVATE_FLAGS[flag], flag)
            if flag == "--bucket":
                for acct in re.findall(r"\d{12}", value):
                    rec.add(acct, "<account>", flag)
            elif flag == "--operator-cidr":
                rec.add(value.split("/")[0], "<ip>", flag)
            elif flag == "--ssh-identity":
                rec.add(PurePosixPath(value).name, "<ssh-identity>", flag)
                rec.add(PurePosixPath(value).stem, "<ssh-identity>", flag)
            if _path_arg(flag, value) or (not a.known and "/" in value):
                for x in _path_parts(value):
                    rec.add(x, "<path>", name)
                if value.startswith(("/", "~")):
                    rec.add(str(PurePosixPath(value).parent), "<path>", name)


def _decoded_json(text: str) -> str | None:
    """text with its JSON string literals decoded (written again without
    \\u escapes) when it is JSON, or the complete records of JSON Lines (a
    cut-off record is left to the raw scan), else None."""
    try:
        docs = [json.loads(text)]
    except ValueError:
        docs = []
        for x in text.splitlines():
            try:
                docs.append(json.loads(x))
            except ValueError:
                pass
        if not docs:
            return None
    return "\n".join(json.dumps(d, ensure_ascii=False) for d in docs)


def recorded_values(srcs: list[Path]) -> Recorded:
    """Every private value the files under srcs record (see Recorded), from
    the raw text of every file, also files that are not published or do
    not parse (binary files are skipped): _add_tokens, the whitney command
    in command.txt (_add_command), the sar host name column, and aws.json's
    account ids and caller. A file that parses as JSON (or JSON Lines) is
    scanned decoded too, so an escaped string (\\u0068) is read as it is
    meant. Reads only srcs."""
    rec = Recorded()
    for src in srcs:
        for f in sorted(src.rglob("*")):
            if not f.is_file() or f.is_symlink():
                continue
            raw = f.read_bytes()
            if b"\0" in raw[:8192]:
                continue
            text = raw.decode(errors="replace")
            _add_tokens(rec, text)
            decoded = _decoded_json(text)
            if decoded is not None and decoded != text:
                _add_tokens(rec, decoded)
            if f.name == "command.txt":
                _add_command(rec, text, str(f))
            elif f.parent.name == "sar" and f.suffix == ".csv":
                for line in text.splitlines():
                    host = line.split(";", 1)[0]
                    if line and not line.startswith("#") and ";" in line and host != f.stem:
                        rec.add(host, "<host>", f"host name (sar/{f.name})")
            elif f.name == "aws.json":
                for acct in re.findall(r"(?<!\d)\d{12}(?!\d)", text):
                    rec.add(acct, "<account>", "aws.json account id")
                for t in (text, decoded or ""):  # as written, and decoded (\\u, \\/)
                    for m in re.finditer(r'"caller"\s*:\s*' + _RAW_STR, t):
                        rec.add_weak(m.group(1), "<aws-id>", _CALLER_MIN_LEN)
                        for part in re.split(r"[/:@\s]+", m.group(1)):
                            rec.add_weak(part, "<aws-id>", _CALLER_MIN_LEN)
    return rec


def _check_recorded(root: Path, rec: Recorded) -> list[str]:
    """file[:line]: recorded <what>, for each recorded value under root, in a
    file or dir name or in a file's text: a plain substring search,
    ignoring case. The value itself is not repeated."""
    hits = []
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root).as_posix()
        hits += [f"{rel}: recorded {_WHAT[p]} in the name" for p in dict.fromkeys(rec.find(rel))]
        if not f.is_file() or f.suffix == ".png":
            continue
        text = f.read_text(errors="surrogateescape")
        if not rec.find(text):
            continue
        for i, line in enumerate(text.splitlines(), start=1):
            hits += [f"{rel}:{i}: recorded {_WHAT[p]}" for p in dict.fromkeys(rec.find(line))]
    return hits


class PublishError(Exception):
    pass


# A JSON string literal, as it is in the file; what follows a key.
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_KEY_AFTER = re.compile(r"\s*:")


def _clean(text: str, rec: Recorded | None) -> str:
    """redact, then the recorded values."""
    text = redact(text)
    return rec.scrub(text) if rec is not None else text


def _publish_json_doc(doc: object, rec: Recorded | None, name: str) -> object:
    """A parsed JSON document as published: each string value redacted
    (_clean); in status.json and sweep.json a failure value is its category
    (_failure_text). Keys are never changed."""
    failures = name in _FAILURE_FILES

    def walk(x: object, path: tuple[str | int, ...]) -> object:
        if isinstance(x, str):
            return _clean(_failure_text(name, path, x) if failures else x, rec)
        if isinstance(x, dict):
            return {k: walk(v, (*path, k)) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v, (*path, i)) for i, v in enumerate(x)]
        return x
    return walk(doc, ())


def _strings(x: object) -> list[str]:
    """The string values of a JSON document in text order (not its keys)."""
    if isinstance(x, str):
        return [x]
    if isinstance(x, dict):
        return [s for v in x.values() for s in _strings(v)]
    if isinstance(x, list):
        return [s for v in x for s in _strings(v)]
    return []


def _shape(x: object) -> object:
    """x with every string value the same: two docs that differ only in
    string values have the same shape."""
    if isinstance(x, str):
        return ""
    if isinstance(x, dict):
        return [(k, _shape(v)) for k, v in x.items()]
    if isinstance(x, list):
        return [_shape(v) for v in x]
    return x


def _emit_json(text: str, old: object, new: object, indent: int | None) -> str:
    """new as text. When only string values changed, text with those
    literals replaced (numbers, spacing, order, and keys stay byte for byte);
    else new dumped afresh."""
    if _shape(old) != _shape(new):
        return json.dumps(new, indent=indent)
    values = iter(zip(_strings(old), _strings(new)))

    def sub(m: re.Match) -> str:
        if _KEY_AFTER.match(text, m.end()):
            return m.group(0)  # a key
        was, now = next(values)
        return m.group(0) if now == was else json.dumps(now)
    out = _JSON_STRING.sub(sub, text)
    if next(values, None) is not None:
        raise ValueError("string values and literals do not line up")
    return out


def _publish_json_text(text: str, rec: Recorded | None, name: str, lines: bool) -> str:
    """JSON (or JSON Lines) text as published: _publish_json_doc per doc."""
    if not lines:
        doc = json.loads(text, object_pairs_hook=_no_duplicate_keys)
        out = _emit_json(text, doc, _publish_json_doc(doc, rec, name), 2)
        return out if out.endswith("\n") or not text.endswith("\n") else out + "\n"
    parts = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if not body.strip():
            parts.append(line)
            continue
        doc = json.loads(body, object_pairs_hook=_no_duplicate_keys)
        parts.append(_emit_json(body, doc, _publish_json_doc(doc, rec, name), None)
                     + line[len(body):])
    return "".join(parts)


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys: {sorted(keys)}")
    return dict(pairs)


def _check_json(text: str, lines: bool) -> None:
    docs = [x for x in text.splitlines() if x.strip()] if lines else [text]
    for doc in docs:
        json.loads(doc, object_pairs_hook=_no_duplicate_keys)


class NotJson(PublishError):
    """A .json or .jsonl file that does not parse (before redaction)."""


def copy_redacted(src: Path, dst: Path, rec: Recorded | None = None,
                  transform: Callable[[str], str] | None = None) -> None:
    """Copy one text file with redact and then rec's values replaced.
    transform (if any) changes the text first. A .json or .jsonl file must
    parse (NotJson); only its string values are changed (_publish_json_text)."""
    text = src.read_text(errors="surrogateescape")
    kind = src.suffix
    if kind in (".json", ".jsonl"):
        try:
            _check_json(text, kind == ".jsonl")
        except ValueError as e:
            raise NotJson(f"{src}: not valid JSON: {e}") from None
        if transform is not None:
            text = transform(text)
        try:
            out = _publish_json_text(text, rec, dst.name, kind == ".jsonl")
            _check_json(out, kind == ".jsonl")
        except ValueError as e:
            raise PublishError(f"{src}: not valid JSON after redaction: {e}") from None
    else:
        out = _clean(transform(text) if transform is not None else text, rec)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(out, errors="surrogateescape")


def _lscpu_model(doc: object) -> str | None:
    """The "Model name" of lscpu -J output (entries may nest as children)."""
    if isinstance(doc, dict):
        if doc.get("field") == "Model name:" and isinstance(doc.get("data"), str):
            return doc["data"]
        doc = list(doc.values())
    if isinstance(doc, list):
        for x in doc:
            if (found := _lscpu_model(x)) is not None:
                return found
    return None


def _auth_facts(text: str) -> str:
    """An auth host-facts file cut to AUTH_FACTS: nothing that names the host
    (no uname host name, addresses, ids, or mounts)."""
    doc = json.loads(text)
    doc = doc if isinstance(doc, dict) else {}
    uname = doc.get("uname").split() if isinstance(doc.get("uname"), str) else []
    mem = doc.get("meminfo", {}).get("MemTotal") if isinstance(doc.get("meminfo"), dict) else None
    out = {"role": doc.get("role"), "instance_type": doc.get("instance_type"),
           "kernel": uname[2] if len(uname) > 2 else None,
           "cpu_model": _lscpu_model(doc.get("lscpu")),
           "mem_total_kb": mem if isinstance(mem, int) else None,
           "nic": doc.get("nic"), "ethtool_l": doc.get("ethtool_l")}
    return json.dumps({k: out[k] for k in AUTH_FACTS}, indent=2) + "\n"


def _sar_roles(role: str) -> Callable[[str], str]:
    """sadf -d text with the host name column (the first) set to role."""
    def sub(text: str) -> str:
        return "".join(role + line[line.index(";"):]
                       if line.strip() and not line.startswith("#") and ";" in line else line
                       for line in text.splitlines(keepends=True))
    return sub


def _rel(p: Path, root: Path) -> str:
    rel = p.relative_to(root).as_posix()
    return rel + "/" if p.is_dir() else rel


def _transform(rel: str, auth: bool) -> Callable[[str], str] | None:
    if rel == "command.txt":
        return _construct_command
    if auth and rel.startswith(f"{HOST_FACTS}/"):
        return _auth_facts
    if auth and rel.startswith("sar/"):
        return _sar_roles(PurePosixPath(rel).stem)
    return None


def publish_run(src: Path, dst: Path, rec: Recorded | None = None) -> list[str]:
    """Copy the allowlist of exec run dir src to dst. Returns what was left
    out. (An auth run dir: _publish_auth_run.)"""
    dst.mkdir(parents=True)
    keep: list[Path] = [src / f for f in RUN_FILES if (src / f).is_file()]
    facts = src / HOST_FACTS
    if facts.is_dir():
        keep += sorted(facts.glob("*.json"))
    for f in keep:
        rel = f.relative_to(src).as_posix()
        copy_redacted(f, dst / rel, rec, _transform(rel, auth=False))
    kept = set(keep) | ({facts} if facts.is_dir() else set())
    skipped = [p for p in sorted(src.iterdir()) if p not in kept]
    if facts.is_dir():
        skipped += [p for p in sorted(facts.iterdir()) if p not in kept]
    return sorted(_rel(p, src) for p in skipped)


def _publish_auth_run(src: Path, dst: Path,
                      rec: Recorded | None = None) -> tuple[list[str], list[str]]:
    """publish_run for an auth run dir: AUTH_RUN_FILES and AUTH_ROLE_FILES,
    regular files only. host-facts/ and sar/ are looked into; any other
    subdir is left out whole. A .json or .jsonl file that does not parse
    (cut off) is left out. Returns (what was published, the files left out
    because they do not parse)."""
    dst.mkdir(parents=True)
    keep: list[Path] = []
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src).as_posix()
        if p.is_file() and not p.is_symlink() and (rel in AUTH_RUN_FILES
                                                   or AUTH_ROLE_FILES.match(rel)):
            keep.append(p)
    published, bad = [], []
    for f in keep:
        rel = f.relative_to(src).as_posix()
        try:
            copy_redacted(f, dst / rel, rec, _transform(rel, auth=True))
        except NotJson:  # never copied
            bad.append(rel)
            if rel == "status.json":  # the run still counts, as failed
                (dst / rel).write_text(json.dumps(
                    {"status": "failed", "error": "unreadable status.json"}, indent=2) + "\n")
            continue
        published.append(rel)
    return published, bad


def _is_run_dir(p: Path) -> bool:
    return (p / "status.json").is_file() or bool(_RUN_NAME.search(p.name))


class _Copied:
    """What _publish_dir copied: per run, what was published (auth) or left
    out (exec), the files left out because they do not parse (auth), and
    what the sweep dir left out."""

    def __init__(self) -> None:
        self.runs: dict[str, list[str]] = {}
        self.bad: list[str] = []
        self.rest: list[str] = []
        self.sweep_files: list[str] = []


def _publish_dir(src: Path, dst: Path, rec: Recorded | None = None) -> _Copied:
    """Copy a sweep or run dir."""
    c = _Copied()
    runs = [src] if _is_run_dir(src) else [
        p for p in sorted(src.iterdir()) if p.is_dir() and _is_run_dir(p)]
    if runs != [src] and not runs and not (src / "sweep.json").is_file():
        raise PublishError(f"not a sweep dir or a run dir: {src}")
    if runs != [src]:
        dst.mkdir(parents=True)
        for f in SWEEP_FILES:
            if (src / f).is_file():
                copy_redacted(src / f, dst / f, rec)
                c.sweep_files.append(f)
        c.rest = [_rel(p, src) for p in sorted(src.iterdir()) if p not in runs
                  and p.name not in SWEEP_FILES and not _REGENERATED.match(p.name)]
    src_kind = None
    for r in runs:
        out = dst if r == src else dst / r.name
        kind = run_kind(r)
        if kind is None:  # no scenario: the sweep's kind
            kind = src_kind = src_kind or tree_kind(src)
        if kind == "auth":
            c.runs[r.name], bad = _publish_auth_run(r, out, rec)
            c.bad += [f"{r.name}/{b}" if r != src else b for b in bad]
        else:
            c.runs[r.name] = publish_run(r, out, rec)
    return c


def _batch_size(runs: list[Run], batch_size: int | None, where: Path) -> int:
    sizes = sorted({b for r in runs for b in r.scenario.batch_sizes})
    if batch_size is None:
        if len(sizes) != 1:
            raise PublishError(f"{where}: the scenario has batch sizes {sizes}: "
                               "give one with --batch-size")
        return sizes[0]
    if batch_size not in sizes:
        raise PublishError(f"{where}: batch size {batch_size} is not in the scenario {sizes}")
    return batch_size


def _summarize(root: Path, batch_size: int | None) -> tuple[list[Run], int, str | None]:
    """Write the summary and chart into root from its run dirs.
    Returns (runs, batch size, why there is no chart or None)."""
    from whitney.chart import scaling_chart
    runs = load_runs(root)
    if not runs:
        raise PublishError(f"no run dirs with status.json under {root}")
    b = _batch_size(runs, batch_size, root)
    try:
        points = summarize(runs, b)
    except ValueError as e:
        raise PublishError(f"{root}: {e}") from None
    write_summary(points, root / f"summary-b{b}")
    by_storage: dict[str, list] = {}
    for p in points:
        by_storage.setdefault(p.storage, []).append(p)
    try:
        scaling_chart(by_storage, root / f"scaling-b{b}")
    except ValueError as e:  # for example single-host runs: summary table only
        return runs, b, str(e)
    return runs, b, None


def _summarize_auth(roots: list[Path], base: Path,
                    exclude: set[tuple[str, int]]) -> tuple[list[AuthRun], str | None]:
    """Write <base>.{csv,md} (auth-summary) and the auth-scaling chart next
    to it from the auth run dirs under roots, less the excluded reps.
    Returns (runs, why there is no chart or None)."""
    from whitney.chart import auth_scaling_chart
    try:
        runs = load_auth_runs(roots, exclude)
        rows = summarize_auth(runs)
    except ValueError as e:
        raise PublishError(f"{', '.join(r.name for r in roots)}: {e}") from None
    for r in rows:  # why a run failed: its category, never the text
        r.failed_runs = [(name, "invalid: " + failure_category(why[len("invalid: "):])
                          if why.startswith("invalid: ") else failure_category(why))
                         for name, why in r.failed_runs]
    write_auth_summary(rows, base)
    try:
        auth_scaling_chart(rows, base.parent / "auth-scaling")
    except ValueError as e:
        return runs, str(e)
    return runs, None


def _summary_rows(roots: list[Path], kind: str, b: int | None,
                  exclude: set[tuple[str, int]]) -> list:
    """The summary made from the run dirs under roots, as its CSV rows."""
    if kind == "auth":
        from whitney.auth_results import _row
        return [_row(r) for r in summarize_auth(load_auth_runs(roots, exclude))]
    (root,) = roots
    return [repr(p) for p in summarize(load_runs(root), b)]


def _check_summary(srcs: list[Path], published: list[Path], name: str, kind: str,
                   b: int | None, exclude: set[tuple[str, int]] = frozenset()) -> None:
    """Publish only changes text: the summary made from the published files
    must be the one made from the source."""
    try:
        want = _summary_rows(srcs, kind, b, exclude)
    except ValueError as e:
        raise PublishError(f"{name}: cannot summarize the source: {e}") from None
    got = _summary_rows(published, kind, b, exclude)
    if got != want:
        diff = next(f"{w} != {g}" for w, g in zip(want + [None] * len(got),
                                                 got + [None] * len(want)) if w != g)
        raise PublishError(f"{name}: the summary made from the published files differs "
                           f"from the one made from the source: {diff}")


def scan_leftovers(root: Path) -> list[str]:
    """file:line: what, for each private detail still in a text file under
    root, and file: what, for one in a file or dir name."""
    hits = []
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root).as_posix()
        for what, pat in LEFTOVERS:
            hits += [f"{rel}: {what} in the name: {m.group(0)}" for m in pat.finditer(rel)
                     if not (what.startswith("IPv") and m.group(0) in _KEEP_IPS)
                     and not (what == "IPv4 address" and _ip(m) != "<ip>")]
        if not f.is_file() or f.suffix == ".png":
            continue
        text = f.read_text(errors="surrogateescape")
        for i, line in enumerate(text.splitlines(), start=1):
            for what, pat in LEFTOVERS:
                for m in pat.finditer(line):
                    if what.startswith("IPv") and m.group(0) in _KEEP_IPS or (
                            what == "IPv4 address" and _ip(m) != "<ip>"):
                        continue
                    hits.append(f"{f.relative_to(root)}:{i}: {what}: {m.group(0)}")
    return hits


def _manifest(runs: list[Run]) -> dict[str, set[str]]:
    keys = ("hogd_ref", "hogd_commit", "whitney_commit")
    found: dict[str, set[str]] = {k: set() for k in keys}
    for r in runs:
        try:
            doc = json.loads((r.dir / "manifest.json").read_text())
        except (OSError, ValueError):
            continue
        for k in keys:
            if isinstance(doc, dict) and doc.get(k) is not None:
                found[k].add(str(doc[k]))
    return found


def _values(runs: list[Run], get: Callable[[Run], object]) -> str:
    seen: list[str] = []
    for r in runs:
        v = get(r)
        text = json.dumps(v) if isinstance(v, (list, bool)) or v is None else str(v)
        if text not in seen:
            seen.append(text)
    return ", ".join(f"`{v}`" for v in seen) or "-"


def _aborted(root: Path) -> list[str]:
    try:
        doc = json.loads((root / "sweep.json").read_text())
    except (OSError, ValueError):
        return []
    if isinstance(doc, dict) and doc.get("aborted"):
        return ["- The sweep stopped early. The reason is `abort_reason` in `sweep.json`."]
    return []


def _block_size(r: Run) -> str:
    s = r.scenario
    if s.txs_per_block_per_core > 0:
        return f"{s.txs_per_block_per_core} per core"
    if s.txs_per_block_per_exec > 0:
        return f"{s.txs_per_block_per_exec} per executor host"
    return str(s.txs_per_block)


def _instance_types(r: Run) -> str:
    s = r.scenario
    roles = (["single"] if s.single_host else
             ["runner", "exec", "db", "event", *(["indexer"] if s.indexer else [])])
    return ", ".join(f"{role} {s.instance_types[role]}" for role in roles)


def _left_out(what: list[str]) -> str:
    """The names in _KNOWN_LEFT_OUT, and a count of the rest: a file that is
    not Whitney's own could have a private name."""
    known = [f"`{w}`" for w in what if w in _KNOWN_LEFT_OUT]
    n = len(what) - len(known)
    other = [f"{n} other file{'s' if n != 1 else ''}"] if n else []
    if known and other:
        return ", ".join(known) + ", and " + other[0]
    return ", ".join(known + other) or "nothing"


def _skipped_lines(skipped: dict[str, list[str]]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for run, what in skipped.items():
        groups.setdefault(_left_out(what), []).append(run)
    if len(groups) == 1:
        (what, names), = groups.items()
        n = len(names)
        return [f"Left out of {'the run' if n == 1 else f'each of the {n} runs'}: {what}."]
    lines = ["Left out per run:", ""]
    lines += [f"- {run}: {_left_out(what)}" for run, what in skipped.items()]
    return lines


def _section(name: str, root: Path, runs: list[Run], b: int, no_chart: str | None,
             skipped: dict[str, list[str]], rest: list[str]) -> list[str]:
    m = _manifest(runs)
    ok = sum(r.status == "ok" for r in runs)
    failed = sum(r.status == "failed" for r in runs)
    invalid = sum(r.status == "invalid" for r in runs)

    def one(k: str) -> str:
        return ", ".join(f"`{v}`" for v in sorted(m[k])) or "-"
    lines = [f"## {name}", "",
             f"- Scenario: {_values(runs, lambda r: r.scenario.name)}",
             f"- hogd_ref: {one('hogd_ref')}",
             f"- hogd_commit: {one('hogd_commit')}",
             f"- whitney_commit: {one('whitney_commit')}",
             f"- Archive SHA-256: {_values(runs, lambda r: r.archive_sha256 or '-')}",
             f"- Instance types: {_values(runs, _instance_types)}",
             f"- Storage: {_values(runs, lambda r: r.scenario.storage)}",
             f"- exec_allocator: {_values(runs, lambda r: r.scenario.exec_allocator)}",
             f"- exec_per_l3: {_values(runs, lambda r: r.scenario.exec_per_l3)}",
             f"- exec_cores: {_values(runs, lambda r: r.scenario.exec_cores)}",
             f"- signature_scheme: {_values(runs, lambda r: r.scenario.signature_scheme)}",
             f"- mldsa_portable: {_values(runs, lambda r: r.scenario.mldsa_portable)}",
             f"- Block txs: {_values(runs, _block_size)}",
             f"- n_list: {_values(runs, lambda r: r.scenario.n_list)}",
             f"- repetitions: {_values(runs, lambda r: r.scenario.repetitions)}",
             f"- Runs: {ok} ok, {failed + invalid} failed"
             + (f" ({invalid} invalid)" if invalid else ""),
             *_aborted(root),
             "", f"Summary at batch size {b} (`{name}/summary-b{b}.md`):", "",
             (root / f"summary-b{b}.md").read_text().rstrip(), ""]
    if no_chart:
        lines += [f"No chart: {no_chart}", ""]
    else:
        lines += [f"![Scaling chart, batch size {b}]({name}/scaling-b{b}.png)", ""]
    lines += _skipped_lines(skipped)
    if rest:
        lines += ["", f"Left out of the sweep dir: {_left_out(rest)}."]
    return lines + [""]


REPO = Path(__file__).resolve().parents[1]
# The settings of an auth sweep, in INDEX.md, with what they mean.
_AUTH_SETTINGS = (
    ("auth_connections", " (per server, split over the M load hosts)"),
    ("auth_in_flight", " (per server, split over the M load hosts)"),
    ("auth_batch", ""), ("auth_pattern", ""), ("auth_warmup", ""), ("auth_seconds", ""),
    ("auth_accounts", ""))
# Set on the command line for every sweep (the shipped scenarios leave them empty).
_PLACEMENT = ("hogd_ref", "availability_zone", "ami_id")
AUTH_MAX_HOURS = 0.75  # the shipped points: about 11 minutes per repetition's cluster


def _toml_value(v) -> str:
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_key(k)} = {_val(x)}" for k, x in v.items()) + "}"
    return _val(v)


def _max_hours(runs: list[AuthRun]) -> tuple[str, str | None]:
    """--max-hours of the sweep's own command (the whitney lines of each
    run's command.txt), and a note when it is not that."""
    found: set[str] = set()
    for r in runs:
        try:
            text = (r.dir / "command.txt").read_text()
        except OSError:
            continue
        for line in text.splitlines():
            try:
                parsed = parse_command(line)
            except ValueError:
                continue
            for a in parsed[1] if parsed else []:
                try:  # as the sweep was given it (5e-1 stays 5e-1)
                    if a.flag == "--max-hours" and _NUMBER.match(a.value or "") \
                            and float(a.value) > 0:
                        value = a.value
                        found.add(value)
                except ValueError:
                    pass
    values = sorted(found, key=float)
    if len(values) == 1:
        return values[0], None
    if values:
        return values[-1], (f"`--max-hours {values[-1]}` is the largest of the sweep's: "
                            + ", ".join(f"`{v}`" for v in values) + ".")
    return f"{AUTH_MAX_HOURS:g}", (f"`--max-hours {AUTH_MAX_HOURS:g}` is a guess: the sweep's "
                                   "`command.txt` has no `--max-hours`.")


def _reproduce(name: str, runs: list[AuthRun]) -> list[str]:
    """The commands that run the sweep again: the shipped scenario of the
    same name with --set for every setting that differs (the scenario file
    of a run when no shipped one has the name), then the report.
    --max-hours is the sweep's own (_max_hours)."""
    tomls = {r.scenario.to_toml(): r for r in runs}
    if len(tomls) != 1:
        return ["Reproduce: the runs have different scenarios; see each run's "
                "`scenario.resolved.toml`.", ""]
    (first,) = tomls.values()
    s = first.scenario
    shipped = REPO / "scenarios" / f"{s.name}.toml"
    path, sets = f"{name}/{first.dir.name}/scenario.resolved.toml", []
    try:  # the shipped scenario, if it and the --set values give exactly s
        keys = list(_PLACEMENT)
        base = load_scenario(shipped, [f"{k}={_toml_value(getattr(s, k))}" for k in keys])
        keys += [f.name for f in fields(s) if f.name in fields_for("auth")
                 and f.name not in (*_PLACEMENT, "name", "kind")
                 and getattr(base, f.name) != getattr(s, f.name)]
        want = [f"{k}={_toml_value(getattr(s, k))}" for k in keys]
        if load_scenario(shipped, want) == s:
            path, sets = f"scenarios/{s.name}.toml", want
    except (ScenarioError, OSError):
        pass
    args = [f"--set {shlex.quote(x)}" for x in sets]
    hours, note = _max_hours(runs)
    args += ["--bucket <bucket>", "--ssh-key-name <key-name>", "--operator-cidr <your-ip>/32",
             "--ssh-identity ~/.ssh/<key>.pem", f"--max-hours {shlex.quote(hours)}"]
    lines = [f"uv run whitney sweep {path}"]
    for a in args:  # about two options per line
        if len(lines[-1]) + len(a) > 90:
            lines[-1] += " \\"
            lines.append("  " + a)
        else:
            lines[-1] += " " + a
    where = "" if sets else " (from the dir of this file)"
    return ["Reproduce" + where + ":", "", "```sh", *lines, "",
            "uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>",
            "```", "", *([note, ""] if note else [])]


def _checkouts(runs: list[AuthRun]) -> str:
    seen: list[str] = []
    for r in runs:
        try:
            doc = json.loads((r.dir / "manifest.json").read_text())
        except (OSError, ValueError):
            continue
        c = doc.get("whitney_checkout") if isinstance(doc, dict) else None
        if isinstance(c, dict):
            text = f"`{c.get('commit')}` (dirty: `{json.dumps(c.get('dirty'))}`)"
            if text not in seen:
                seen.append(text)
    return ", ".join(seen) or "-"


def _auth_published_lines(c: _Copied) -> list[str]:
    """What was published (never what was left out: a name could be
    private), role names as <role>, grouped by run count; and the files
    left out because they do not parse."""
    groups: dict[tuple[str, ...], int] = {}
    for what in c.runs.values():
        names = tuple(sorted(dict.fromkeys(re.sub(r"\b(?:auth|authload)\d+\b", "<role>", w)
                                           for w in what)))
        groups[names] = groups.get(names, 0) + 1
    lines = [f"Published from {n} run{'s' if n != 1 else ''}: "
             f"{', '.join(f'`{w}`' for w in what) or 'nothing'}."
             for what, n in sorted(groups.items(), key=lambda g: (-g[1], g[0]))]
    if c.sweep_files:
        lines.append("Published from the sweep dir: "
                     + ", ".join(f"`{w}`" for w in c.sweep_files) + ".")
    if c.bad:
        lines.append("Not published (not valid JSON): " + ", ".join(f"`{w}`" for w in c.bad)
                     + ".")
    return lines


def _exclude_args(exclude: set[tuple[str, int]]) -> str:
    return " ".join(f"--exclude {sweep}:{rep}" for sweep, rep in sorted(exclude))


def _auth_section(name: str, root: Path, runs: list[AuthRun], no_chart: str | None,
                  c: _Copied, exclude: set[tuple[str, int]]) -> list[str]:
    """runs: the sweep's runs in the summary (less the excluded reps). The
    settings and the reproduce command come from every run of the sweep."""
    every = load_auth_runs([root]) if exclude else runs
    m = _manifest(every)
    ok = sum(r.status == "ok" for r in runs)
    invalid = sum(r.status == "invalid" for r in runs)

    def one(k: str) -> str:
        return ", ".join(f"`{v}`" for v in sorted(m[k])) or "-"

    def types(r: AuthRun) -> str:
        t = r.scenario.instance_types
        return f"auth {t.get('auth')}, authload {t.get('authload')}"
    lines = [f"## {name}", "",
             f"- Scenario: {_values(every, lambda r: r.scenario.name)}",
             "- Kind: `auth`",
             f"- hogd_ref: {one('hogd_ref')}",
             f"- hogd_commit: {one('hogd_commit')}",
             f"- whitney_commit: {one('whitney_commit')}",
             f"- Whitney checkout that ran the sweep: {_checkouts(every)}",
             f"- Archive SHA-256: {_values(every, lambda r: r.archive_sha256 or '-')}",
             f"- Instance types: {_values(every, types)}",
             f"- signature_scheme: {_values(every, lambda r: r.scenario.signature_scheme)}",
             f"- mldsa_portable: {_values(every, lambda r: r.scenario.mldsa_portable)}",
             f"- auth_points: {_values(every, lambda r: r.scenario.auth_points)}",
             *(f"- {k}{what}: {_values(every, lambda r, k=k: getattr(r.scenario, k))}"
               for k, what in _AUTH_SETTINGS),
             f"- repetitions: {_values(every, lambda r: r.scenario.repetitions)}",
             f"- Runs: {ok} ok, {len(runs) - ok} failed"
             + (f" ({invalid} invalid)" if invalid else ""),
             *([f"- Excluded from the summary: `{_exclude_args(exclude)}` (a rerun sweep "
                "replaces those repetitions; their files are still here; `excluded.json` "
                "lists them)"] if exclude else []),
             *(["- Every repetition of this sweep is excluded from the summary."]
               if exclude and not runs else []),
             *_aborted(root),
             "", f"Summary (`{name}/auth-summary.md`):", "",
             (root / "auth-summary.md").read_text().rstrip(), ""]
    if no_chart:
        lines += [f"No chart: {no_chart}", ""]
    else:
        lines += [f"![Auth tier scaling]({name}/auth-scaling.png)", ""]
    lines += _reproduce(name, every)
    lines += _auth_published_lines(c)
    return lines + [""]


_HEADER = [
    "# Published Whitney results", "",
    "Each section is one sweep or run, copied by `whitney publish`. The summary and "
    "chart are made again from the published files.", "",
    "Left out: sar data, daemon logs, raw metrics (`metrics/`), and `aws.json`. "
    "IP addresses, EC2 host names, bucket names, S3 URLs, home paths, ARNs, and SSH key "
    "names are replaced with placeholders (`<ip>`, `<host>`, `<bucket>`, `<s3-url>`, "
    "`<home>`, `<arn>`, `<key-name>`).", "",
    "`command.txt` is built again from the parsed command line: only numbers, choices, "
    "scenario settings, Whitney archive names, and committed scenario names are kept; every "
    "other value is a placeholder. A failure (`error` in `status.json`, `abort_reason` and "
    "cleanup notes in `sweep.json`) is given as its category, never as its text.", "",
]
# After _HEADER when an auth sweep is published.
_AUTH_HEADER = [
    "In auth sweeps the network samples are kept as text (`sar/<role>.csv`, from "
    "`sadf -d -U`, with the role in the host name column), and the binary `sar/<role>.bin` "
    "is left out. Each run also keeps its servers' and loads' output (`server-<role>.jsonl`, "
    "`load-<role>.json`), `units.json`, `ena.json`, and `summary.json`. Their stderr "
    "(`.err`) is left out; `status.json` has the failure category. `timings.json` has the "
    "wall time and ssh call count of each phase. Host facts keep only the role, "
    "instance type, kernel, CPU model, memory, NIC, and `ethtool -l` output. A file that "
    "does not parse is left out and named. Each section lists the files it published.", "",
    "Every private value the sweep's own files record (addresses, host names, instance ids, "
    "the bucket, key, and identity file, paths, home and user names, account ids, the AWS "
    "caller) is also replaced wherever it appears (`<host>`, `<instance-id>`, "
    "`<ssh-identity>`, `<path>`, `<user>`, `<account>`, `<aws-id>`), and publish fails if "
    "one is left.", "",
]


def _combined_section(names: list[str], out: Path, no_chart: str | None,
                      exclude: set[tuple[str, int]]) -> list[str]:
    cmd = " ".join(["whitney auth-report", *names, *([_exclude_args(exclude)] if exclude else []),
                    "--out <report>"])
    lines = ["## Combined auth report", "",
             "Every auth sweep above in one summary and chart, as", "",
             f"    {cmd}", "",
             "makes it from the published sweep dirs (`auth-summary.md`):", "",
             (out / "auth-summary.md").read_text().rstrip(), ""]
    if no_chart:
        return lines + [f"No chart: {no_chart}", ""]
    return lines + ["![Auth tier scaling, every auth sweep](auth-scaling.png)", ""]


def publish(srcs: list[Path], out: Path, batch_size: int | None = None,
            exclude: set[tuple[str, int]] = frozenset()) -> Path:
    """Publish each sweep or run dir in srcs to out/<its name>/ and write
    out/INDEX.md. out must not exist. Work goes to a temp dir next to out,
    which becomes out only when the leftover scan is clean. exclude: reps
    (sweep dir name, rep) left out of the auth summaries, as auth-report's
    --exclude (their files are still published). With two or more auth
    sweeps, out also gets their combined auth-summary and auth-scaling."""
    if out.exists():
        raise PublishError(f"--out exists: {out}")
    names = [s.resolve().name for s in srcs]
    for s in srcs:
        if not s.is_dir():
            raise PublishError(f"not a dir: {s}")
    if len(set(names)) != len(names):
        raise PublishError(f"two sources have the same name: {names}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f".{out.name}.publish-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        rec = recorded_values(srcs)  # before anything is written
        if rec.problems:
            raise PublishError("\n".join(rec.problems))
        sections: list[str] = []
        auth: list[tuple[Path, str]] = []
        for src, name in zip(srcs, names):
            c = _publish_dir(src, tmp / name, rec)
            try:
                kind = tree_kind(tmp / name)
            except ValueError as e:
                raise PublishError(str(e)) from None
            if kind == "auth":  # batch_size is for exec results
                auth.append((src, name))
                mine = {e for e in exclude if e[0] == name}
                if mine:  # so the published summaries can be rebuilt from the files
                    (tmp / name / "excluded.json").write_text(
                        json.dumps({"reps": sorted(rep for _, rep in mine)}) + "\n")
                runs, no_chart = _summarize_auth([tmp / name], tmp / name / "auth-summary", mine)
                _check_summary([src], [tmp / name], name, kind, None, mine)
                sections += _auth_section(name, tmp / name, runs, no_chart, c, mine)
                continue
            runs, b, no_chart = _summarize(tmp / name, batch_size)
            _check_summary([src], [tmp / name], name, kind, b)
            sections += _section(name, tmp / name, runs, b, no_chart, c.runs, c.rest)
        for sweep, rep in sorted(exclude):
            if sweep not in {name for _, name in auth}:
                raise PublishError(f"--exclude {sweep}:{rep} names no auth sweep given to "
                                   "publish")
        if len(auth) > 1:
            auth_names = [name for _, name in auth]
            _, no_chart = _summarize_auth([tmp / n for n in auth_names], tmp / "auth-summary",
                                          set(exclude))
            _check_summary([s for s, _ in auth], [tmp / n for n in auth_names],
                           "the combined auth report", "auth", None, set(exclude))
            sections += _combined_section(auth_names, tmp, no_chart, set(exclude))
        index = [*_HEADER, *(_AUTH_HEADER if auth else []), *sections]
        (tmp / "INDEX.md").write_text("\n".join(index).rstrip() + "\n")
        hits = scan_leftovers(tmp) + _check_recorded(tmp, rec)
        if hits:
            raise PublishError("private details left after redaction:\n" + "\n".join(hits))
        tmp.rename(out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return out
