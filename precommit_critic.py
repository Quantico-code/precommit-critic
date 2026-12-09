#!/usr/bin/env python3
"""precommit-critic: review a staged git diff before you commit.

Rules always run and are deterministic. A local model (Ollama) adds a second
pass when it is available. The diff never leaves your machine.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "0.1.0"
DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3:4b"
MARKER = "# precommit-critic"
MAX_LINE = 200
MAX_FILE_ADDED = 500

LOCK_FILES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "uv.lock",
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
    "go.sum",
}
SKIP_DIRS = (
    "node_modules/",
    "vendor/",
    "third_party/",
    "dist/",
    "build/",
    ".venv/",
    "venv/",
    "__pycache__/",
)
SKIP_SUFFIXES = (".min.js", ".min.css", ".map", ".lock")


# --------------------------------------------------------------------------
# diff model
# --------------------------------------------------------------------------


@dataclass
class DiffLine:
    kind: str  # "+", "-" or " "
    text: str
    old_no: Optional[int] = None
    new_no: Optional[int] = None


@dataclass
class Hunk:
    header: str
    old_start: int
    new_start: int
    lines: List[DiffLine] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str = ""
    old_path: Optional[str] = None
    is_new: bool = False
    is_deleted: bool = False
    is_binary: bool = False
    hunks: List[Hunk] = field(default_factory=list)

    def added(self) -> List[Tuple[int, str]]:
        out: List[Tuple[int, str]] = []
        for hunk in self.hunks:
            for line in hunk.lines:
                if line.kind == "+" and line.new_no is not None:
                    out.append((line.new_no, line.text))
        return out


@dataclass
class Finding:
    rule: str
    path: str
    line: int
    message: str
    snippet: str = ""

    def as_dict(self) -> Dict[str, object]:
        return {
            "rule": self.rule,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "snippet": self.snippet,
        }


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DIFF_GIT_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")


def _strip_prefix(path: str) -> str:
    path = path.strip()
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


def parse_diff(text: str) -> List[FileDiff]:
    """Parse a unified diff into files, hunks and numbered lines."""
    files: List[FileDiff] = []
    cur: Optional[FileDiff] = None
    hunk: Optional[Hunk] = None
    old_left = 0
    new_left = 0
    old_no = 0
    new_no = 0

    for raw in text.splitlines():
        in_hunk = hunk is not None and (old_left > 0 or new_left > 0)

        if raw.startswith("diff --git "):
            cur = FileDiff()
            files.append(cur)
            m = DIFF_GIT_RE.match(raw)
            if m:
                cur.old_path = m.group(1)
                cur.path = m.group(2)
            hunk = None
            old_left = new_left = 0
            continue

        if in_hunk:
            if raw.startswith("\\"):
                continue
            if raw.startswith("+"):
                assert hunk is not None
                hunk.lines.append(DiffLine("+", raw[1:], None, new_no))
                new_no += 1
                new_left -= 1
            elif raw.startswith("-"):
                assert hunk is not None
                hunk.lines.append(DiffLine("-", raw[1:], old_no, None))
                old_no += 1
                old_left -= 1
            else:
                assert hunk is not None
                body = raw[1:] if raw.startswith(" ") else raw
                hunk.lines.append(DiffLine(" ", body, old_no, new_no))
                old_no += 1
                new_no += 1
                old_left -= 1
                new_left -= 1
            continue

        if raw.startswith("--- "):
            if cur is None or cur.hunks:
                cur = FileDiff()
                files.append(cur)
            target = raw[4:].strip()
            cur.old_path = None if target == "/dev/null" else _strip_prefix(target)
            hunk = None
            continue

        if raw.startswith("+++ "):
            if cur is None:
                cur = FileDiff()
                files.append(cur)
            target = raw[4:].strip()
            if target == "/dev/null":
                cur.is_deleted = True
            else:
                cur.path = _strip_prefix(target)
            continue

        if cur is None:
            continue

        if raw.startswith("new file mode"):
            cur.is_new = True
            continue
        if raw.startswith("deleted file mode"):
            cur.is_deleted = True
            continue
        if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
            cur.is_binary = True
            continue

        m = HUNK_RE.match(raw)
        if m:
            old_no = int(m.group(1))
            new_no = int(m.group(3))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            hunk = Hunk(header=raw, old_start=old_no, new_start=new_no)
            cur.hunks.append(hunk)
            continue

    for f in files:
        if not f.path:
            f.path = f.old_path or ""
    return files


def is_test_file(path: str) -> bool:
    low = path.lower()
    parts = low.split("/")
    if any(p in ("test", "tests", "spec", "specs", "__tests__") for p in parts[:-1]):
        return True
    base = parts[-1]
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or base.endswith("_test.go")
        or ".test." in base
        or ".spec." in base
    )


def should_skip(f: FileDiff) -> bool:
    if f.is_binary or f.is_deleted or not f.path:
        return True
    low = f.path.lower()
    if os.path.basename(low) in LOCK_FILES:
        return True
    if low.endswith(SKIP_SUFFIXES):
        return True
    if any(d in low for d in SKIP_DIRS):
        return True
    return False


# --------------------------------------------------------------------------
# rules
# --------------------------------------------------------------------------

DEBUG_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    (re.compile(r"\bconsole\.(log|debug)\s*\("), "console.log"),
    (re.compile(r"(?<![\w.])print\s*\("), "print()"),
    (re.compile(r"\bpdb\.set_trace\s*\("), "pdb.set_trace()"),
    (re.compile(r"(?<![\w.])breakpoint\s*\(\s*\)"), "breakpoint()"),
    (re.compile(r"\bdebugger\s*;"), "debugger;"),
    (re.compile(r"\bfmt\.Print(ln|f)?\s*\("), "fmt.Println()"),
)

CONFLICT_START = re.compile(r"^<{7}(\s|$)")
CONFLICT_MID = re.compile(r"^={7}$")
CONFLICT_END = re.compile(r"^>{7}(\s|$)")

SECRET_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}"), "API key with sk- prefix"),
    (re.compile(r"\bghp_[A-Za-z0-9]{36}\b"), "GitHub token"),
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"), "private key"),
)

ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api_key|apikey|token)\s*[:=]\s*[\"']([^\"']{4,})[\"']"
)
PLACEHOLDER_RE = re.compile(
    r"(?i)(example|placeholder|changeme|your[_-]|xxxx|\$\{|\{\{|<[a-z_]+>|dummy|redacted)"
)
TODO_RE = re.compile(r"\b(TODO|FIXME|XXX)\b")
TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")
HEX_HASH_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
NEW_TEST_RE = re.compile(
    r"(\bdef\s+test_\w+|\bfunc\s+Test\w+|\bit\s*\(|\btest\s*\(|\bdescribe\s*\()"
)


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def looks_like_secret(token: str) -> bool:
    if len(token) < 32:
        return False
    if token.lower().startswith("http"):
        return False
    if HEX_HASH_RE.match(token):
        return False
    classes = sum(
        (
            any(c.isupper() for c in token),
            any(c.islower() for c in token),
            any(c.isdigit() for c in token),
        )
    )
    if classes < 2:
        return False
    return shannon_entropy(token) >= 4.2


def rule_debug(f: FileDiff) -> List[Finding]:
    if is_test_file(f.path):
        return []
    out = []
    for no, text in f.added():
        for pattern, label in DEBUG_PATTERNS:
            if pattern.search(text):
                out.append(Finding("CRIT001", f.path, no, "debug leftover: " + label, text.strip()[:120]))
                break
    return out


def rule_conflict(f: FileDiff) -> List[Finding]:
    added = f.added()
    has_marker = any(
        CONFLICT_START.match(t) or CONFLICT_END.match(t) for _, t in added
    )
    out = []
    for no, text in added:
        if CONFLICT_START.match(text) or CONFLICT_END.match(text):
            out.append(Finding("CRIT002", f.path, no, "merge conflict marker", text.strip()[:120]))
        elif has_marker and CONFLICT_MID.match(text):
            out.append(Finding("CRIT002", f.path, no, "merge conflict marker", text.strip()[:120]))
    return out


def rule_secrets(f: FileDiff) -> List[Finding]:
    out = []
    for no, text in f.added():
        hit = None
        for pattern, label in SECRET_PATTERNS:
            if pattern.search(text):
                hit = label
                break
        if hit is None:
            m = ASSIGNMENT_RE.search(text)
            if m and not PLACEHOLDER_RE.search(m.group(2)):
                hit = "hardcoded " + m.group(1).lower()
        if hit is None:
            for token in TOKEN_RE.findall(text):
                if looks_like_secret(token):
                    hit = "high-entropy string"
                    break
        if hit:
            out.append(Finding("CRIT003", f.path, no, "possible secret: " + hit, _redact(text.strip())[:120]))
    return out


def _redact(text: str) -> str:
    return re.sub(r"[A-Za-z0-9+/=_\-]{20,}", lambda m: m.group(0)[:4] + "..." + m.group(0)[-2:], text)


def rule_todo(f: FileDiff) -> List[Finding]:
    out = []
    for no, text in f.added():
        m = TODO_RE.search(text)
        if m:
            out.append(Finding("CRIT004", f.path, no, "added " + m.group(1), text.strip()[:120]))
    return out


def rule_big_file(f: FileDiff) -> List[Finding]:
    added = f.added()
    if len(added) > MAX_FILE_ADDED:
        return [
            Finding(
                "CRIT005",
                f.path,
                added[0][0],
                "file adds %d lines (limit %d)" % (len(added), MAX_FILE_ADDED),
            )
        ]
    return []


def rule_long_line(f: FileDiff) -> List[Finding]:
    out = []
    for no, text in f.added():
        if len(text) > MAX_LINE:
            out.append(
                Finding("CRIT006", f.path, no, "line is %d characters (limit %d)" % (len(text), MAX_LINE))
            )
    return out


def rule_whitespace(f: FileDiff) -> List[Finding]:
    if not f.path.endswith(".py"):
        return []
    out = []
    for no, text in f.added():
        if text != text.rstrip():
            out.append(Finding("CRIT007", f.path, no, "trailing whitespace"))
            continue
        lead = text[: len(text) - len(text.lstrip())]
        if " " in lead and "\t" in lead:
            out.append(Finding("CRIT007", f.path, no, "tabs and spaces mixed in indentation"))
    return out


def rule_tests_changed(files: Sequence[FileDiff]) -> List[Finding]:
    test_files = [f for f in files if is_test_file(f.path)]
    if not test_files:
        return []
    for f in test_files:
        for _, text in f.added():
            if NEW_TEST_RE.search(text):
                return []
    first = test_files[0]
    added = first.added()
    line = added[0][0] if added else 1
    return [
        Finding(
            "CRIT008",
            first.path,
            line,
            "test file changed but no test function was added",
        )
    ]


def run_rules(files: Sequence[FileDiff]) -> List[Finding]:
    findings: List[Finding] = []
    for f in files:
        findings.extend(rule_debug(f))
        findings.extend(rule_conflict(f))
        findings.extend(rule_secrets(f))
        findings.extend(rule_todo(f))
        findings.extend(rule_big_file(f))
        findings.extend(rule_long_line(f))
        findings.extend(rule_whitespace(f))
    findings.extend(rule_tests_changed(files))
    findings.sort(key=lambda x: (x.path, x.line, x.rule))
    return findings


# --------------------------------------------------------------------------
# model pass
# --------------------------------------------------------------------------


def list_models(host: str = DEFAULT_HOST, timeout: float = 2.0) -> Optional[List[str]]:
    """Return the model names Ollama reports, or None when it does not answer."""
    try:
        with urllib.request.urlopen(host.rstrip("/") + "/api/tags", timeout=timeout) as resp:
            if not 200 <= resp.status < 300:
                return None
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return []
    return [m.get("name", "") for m in models if isinstance(m, dict)]


def ollama_available(host: str = DEFAULT_HOST, timeout: float = 2.0) -> bool:
    return list_models(host, timeout) is not None


def model_present(models: Sequence[str], name: str) -> bool:
    if not models:
        return False
    if name in models:
        return True
    base = name.split(":")[0]
    return any(m.split(":")[0] == base for m in models)


THINK_RE = re.compile(r"<think\b.*?</think>", re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """Remove a reasoning model's think block from its answer."""
    if not text:
        return ""
    cleaned = THINK_RE.sub("", text)
    lowered = cleaned.lower()
    if "<think" in lowered:
        cleaned = cleaned[: lowered.find("<think")]
    return cleaned.strip()


def ollama_generate(
    prompt: str,
    model: str = DEFAULT_MODEL,
    host: str = DEFAULT_HOST,
    timeout: float = 180.0,
) -> Optional[str]:
    body = json.dumps({"model": model, "prompt": prompt, "stream": False}).encode("utf-8")
    req = urllib.request.Request(
        host.rstrip("/") + "/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data.get("response")
        return strip_thinking(text) if isinstance(text, str) else None
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return None


def chunk_lines(lines: Sequence[Tuple[int, str]], max_bytes: int) -> Iterable[List[Tuple[int, str]]]:
    chunk: List[Tuple[int, str]] = []
    size = 0
    for no, text in lines:
        cost = len(text.encode("utf-8")) + len(str(no)) + 2
        if chunk and size + cost > max_bytes:
            yield chunk
            chunk = []
            size = 0
        chunk.append((no, text))
        size += cost
    if chunk:
        yield chunk


def build_prompt(path: str, lines: Sequence[Tuple[int, str]]) -> str:
    body = "\n".join("%d: %s" % (no, text) for no, text in lines)
    return (
        "You review one code change. Report real problems only: bugs, wrong logic, "
        "missing error handling, unsafe input, resource leaks, broken edge cases.\n"
        "Do not comment on style, naming, formatting, or missing tests.\n"
        "Answer with one problem per line, in exactly this form:\n"
        "%s:<line>: <problem>\n"
        "Use only line numbers from the list below. If you find nothing, answer exactly: NONE\n\n"
        "File: %s\n"
        "Added lines:\n%s\n" % (path, path, body)
    )


CITE_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<line>\d+):\s*(?P<msg>.+)$")


def parse_citations(text: str, path: str, allowed: Iterable[int]) -> List[Dict[str, object]]:
    allowed_set = set(allowed)
    out: List[Dict[str, object]] = []
    seen = set()
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*").strip()
        if not line or line.upper() == "NONE":
            continue
        m = CITE_RE.match(line)
        if not m:
            continue
        cited = m.group("path")
        if cited != path and os.path.basename(cited) != os.path.basename(path):
            continue
        no = int(m.group("line"))
        if no not in allowed_set:
            continue
        msg = m.group("msg").strip()
        if len(msg) < 8:
            continue
        key = (no, msg)
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": path, "line": no, "message": msg})
    return out


def model_review(
    files: Sequence[FileDiff],
    model: str = DEFAULT_MODEL,
    host: str = DEFAULT_HOST,
    max_bytes: int = 6000,
    timeout: float = 60.0,
    budget: float = 90.0,
    generate=ollama_generate,
) -> Tuple[List[Dict[str, object]], int, int]:
    """Run the model pass.

    Returns (notes, chunks skipped for lack of time, failed calls).
    """
    notes: List[Dict[str, object]] = []
    skipped = 0
    failed = 0
    stop = False
    started = time.monotonic()
    for f in files:
        if stop:
            break
        lines = f.added()
        if not lines:
            continue
        for chunk in chunk_lines(lines, max_bytes):
            if time.monotonic() - started > budget:
                skipped += 1
                continue
            response = generate(
                build_prompt(f.path, chunk), model=model, host=host, timeout=timeout
            )
            if response is None:
                failed += 1
                stop = True
                break
            notes.extend(parse_citations(response, f.path, [n for n, _ in chunk]))
    return notes, skipped, failed


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------


def git_diff(staged: bool = True, rev: Optional[str] = None, cwd: Optional[str] = None):
    args = ["git", "diff", "--no-color", "--no-ext-diff", "--unified=3"]
    if rev:
        args.append(rev)
    elif staged:
        args.append("--staged")
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError:
        return None, "git not found"
    if proc.returncode != 0:
        return None, proc.stderr.strip() or "git diff failed"
    return proc.stdout, None


def repo_root(cwd: Optional[str] = None) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def hook_path(root: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks/pre-commit"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            path = proc.stdout.strip()
            return path if os.path.isabs(path) else os.path.join(root, path)
    except FileNotFoundError:
        pass
    return os.path.join(root, ".git", "hooks", "pre-commit")


def hook_script() -> str:
    target = os.path.abspath(__file__)
    return "#!/bin/sh\n%s\nexec python3 %s --staged --timeout 20 --budget 25\n" % (
        MARKER,
        shlex.quote(target),
    )


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------


def format_finding(f: Finding) -> str:
    head = "%s %s:%d  %s" % (f.rule, f.path, f.line, f.message)
    if f.snippet:
        return head + "\n    " + f.snippet
    return head


def cmd_run(args: argparse.Namespace) -> int:
    if args.diff_file:
        try:
            with open(args.diff_file, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            print("error: cannot read %s: %s" % (args.diff_file, exc), file=sys.stderr)
            return 2
    else:
        text, err = git_diff(staged=not args.range, rev=args.range)
        if err:
            print("error: " + err, file=sys.stderr)
            return 2

    files = [f for f in parse_diff(text) if not should_skip(f)]
    added_total = sum(len(f.added()) for f in files)

    if not files:
        if not args.quiet:
            print("no reviewable changes")
        return 0

    findings = run_rules(files)

    notes: List[Dict[str, object]] = []
    warnings: List[str] = []
    if not args.rules_only:
        models = list_models(args.host)
        if models is None:
            warnings.append(
                "note: no local model found at %s, rules only. "
                "Install Ollama to add the model pass." % args.host
            )
        elif not model_present(models, args.model):
            warnings.append(
                "note: model %s is not installed, rules only. Run: ollama pull %s"
                % (args.model, args.model)
            )
        else:
            notes, skipped, failed = model_review(
                files,
                args.model,
                args.host,
                args.max_bytes,
                timeout=args.timeout,
                budget=args.budget,
            )
            if failed:
                warnings.append(
                    "note: the model did not answer, rules only. "
                    "Try a smaller model or a longer --timeout."
                )
            if skipped:
                warnings.append(
                    "note: model pass stopped after %ds, %d chunk(s) not reviewed"
                    % (args.budget, skipped)
                )

    if args.json:
        payload = {
            "files": len(files),
            "added_lines": added_total,
            "findings": [f.as_dict() for f in findings],
            "model_notes": notes,
        }
        print(json.dumps(payload, indent=2))
    else:
        if not args.quiet:
            print(
                "precommit-critic: %d file(s), %d added line(s)"
                % (len(files), added_total)
            )
            for f in findings:
                print(format_finding(f))
            if notes:
                print("\n--- model review ---")
                for note in notes:
                    print("%s:%s: %s" % (note["path"], note["line"], note["message"]))
            print()
        print(
            "%d rule finding(s), %d model note(s)"
            % (len(findings), len(notes))
        )

    for warning in warnings:
        print(warning, file=sys.stderr)

    if args.block and (findings or notes):
        return 1
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    root = repo_root()
    if not root:
        print("error: not inside a git repository", file=sys.stderr)
        return 2
    path = hook_path(root)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
        except OSError as exc:
            print("error: cannot read %s: %s" % (path, exc), file=sys.stderr)
            return 2
        if MARKER not in existing and not args.force:
            print(
                "error: %s already exists and was not made by precommit-critic. "
                "Use --force to replace it." % path,
                file=sys.stderr,
            )
            return 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(hook_script())
    os.chmod(path, 0o755)
    print("installed hook: " + path)
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    root = repo_root()
    if not root:
        print("error: not inside a git repository", file=sys.stderr)
        return 2
    path = hook_path(root)
    if not os.path.exists(path):
        print("no hook installed")
        return 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            existing = fh.read()
    except OSError as exc:
        print("error: cannot read %s: %s" % (path, exc), file=sys.stderr)
        return 2
    if MARKER not in existing:
        print(
            "error: %s was not made by precommit-critic, not removing it" % path,
            file=sys.stderr,
        )
        return 1
    os.remove(path)
    print("removed hook: " + path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="precommit-critic",
        description="Review a staged git diff before you commit. Rules always run; a local model adds a second pass.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    sub = parser.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="review a diff (default)")
    run.add_argument("--staged", action="store_true", help="review staged changes (default)")
    run.add_argument("--range", metavar="REV", help="review changes since REV, or between A..B")
    run.add_argument("--diff-file", metavar="PATH", help="review a saved diff file instead of git")
    run.add_argument("--rules-only", action="store_true", help="skip the model pass")
    run.add_argument("--block", action="store_true", help="exit 1 when anything is found")
    run.add_argument("--max-bytes", type=int, default=6000, help="model chunk size in bytes (default 6000)")
    run.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for one model answer (default 60)")
    run.add_argument("--budget", type=float, default=90.0, help="total seconds for the model pass (default 90)")
    run.add_argument("--model", default=DEFAULT_MODEL, help="Ollama model name")
    run.add_argument("--host", default=DEFAULT_HOST, help="Ollama host")
    run.add_argument("--json", action="store_true", help="machine-readable output")
    run.add_argument("--quiet", action="store_true", help="summary line only")
    run.set_defaults(func=cmd_run)

    install = sub.add_parser("install", help="install the pre-commit hook")
    install.add_argument("--force", action="store_true", help="replace a hook you already have")
    install.set_defaults(func=cmd_install)

    uninstall = sub.add_parser("uninstall", help="remove the pre-commit hook")
    uninstall.set_defaults(func=cmd_uninstall)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["run"]
    elif raw[0] not in ("-h", "--help", "--version") and raw[0].startswith("-"):
        raw = ["run"] + raw

    parser = build_parser()
    args = parser.parse_args(raw)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
