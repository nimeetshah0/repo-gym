#!/usr/bin/env python3
"""repo-gym: Mine PR history into a verified Claude Code harness with A/B PR-replay eval."""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import difflib
import fnmatch
import hashlib
import io
import itertools
import json
import math
import os
import pathlib
import queue
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

VERSION = "0.8.2"

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import repo_gym_compiler  # noqa: E402
import repo_gym_hooks  # noqa: E402

_GIT_WORKTREE_LOCK = threading.Lock()

SOURCE_CODE_EXTS = {
    ".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    ".ex", ".exs", ".go", ".rs", ".rb", ".java", ".kt", ".cs", ".cpp", ".c", ".h",
    ".sql", ".graphql", ".gql",
}

IGNORED_SYMBOL_NAMES = frozenset({
    # Elixir / Erlang / Phoenix / Ecto / Oban & common Hex libs
    "Enum", "Map", "MapSet", "List", "String", "Keyword", "Kernel", "IO", "File", "Path",
    "Repo", "Ecto", "Ecto.Changeset", "Ecto.Query", "Ecto.Multi", "Logger", "Task", "Agent",
    "GenServer", "Oban", "DateTime", "NaiveDateTime", "Date", "Time", "Calendar", "Decimal",
    "URI", "Regex", "Stream", "Tuple", "Range", "Integer", "Float", "Atom", "Bitwise",
    "Base", "Code", "Module", "System", "Process", "Supervisor", "DynamicSupervisor",
    "Registry", "Application", "Config", "Mix", "ExUnit", "Inspect", "Protocol", "Access",
    "Collectable", "Enumerable", "Function", "OptionParser", "Record", "Exception", "Plug",
    "Phoenix", "LiveView", "Changeset", "Query", "Multi", "Absinthe", "Telemetry", "Jason",
    "Tesla", "Req", "Finch", "Mint", "Timex", "Cachex", "Swoosh", "Gettext",
    # JavaScript / TypeScript / Node / React
    "JSON", "Math", "Object", "Array", "Promise", "Number", "RegExp", "URL", "URLSearchParams",
    "Intl", "Buffer", "Error", "TypeError", "RangeError", "Set", "WeakMap", "WeakSet",
    "Symbol", "BigInt", "Reflect", "Proxy", "Response", "Request", "Headers",
    "AbortController", "AbortSignal", "FormData", "Blob", "console", "process", "window",
    "document", "crypto", "fs", "http", "https", "net", "url", "util", "stream", "events",
    "child_process", "React", "NextResponse", "NextRequest", "Prisma", "Zod", "vitest",
    "jest", "fetch", "setTimeout", "clearTimeout", "setInterval",
    # Python stdlib & common CLI tools
    "os", "sys", "json", "re", "math", "time", "datetime", "pathlib", "typing", "unittest",
    "pytest", "asyncio", "collections", "contextlib", "copy", "csv", "dataclasses", "decimal",
    "enum", "functools", "glob", "hashlib", "heapq", "importlib", "inspect", "io",
    "itertools", "logging", "multiprocessing", "operator", "pickle", "platform", "queue",
    "random", "secrets", "shlex", "shutil", "signal", "socket", "sqlite3", "ssl",
    "statistics", "string", "struct", "subprocess", "tempfile", "textwrap", "threading",
    "traceback", "types", "urllib", "uuid", "warnings", "weakref", "zipfile",
    "git", "npm", "npx", "mix", "cargo", "go", "python", "python3", "node",
    "claude", "repo-gym", "verigate", "perf-gym", "describe", "it", "test",
    "expect", "assert", "print", "len", "str", "int", "float", "bool", "dict",
    "list", "set", "tuple", "range", "sum", "min", "max", "abs", "sorted",
})

ROOT_HARNESS_FILES = ("CLAUDE.md", "AGENTS.md")
CHATTER_RE = re.compile(
    r"^\s*(?:lgtm|looks good(?: to me)?|thanks(?:!|\.)?|thank you|done|fixed|resolved|addressed|\+1|nit:?|ack|sgtm|ship it|merged)[.!?\s]*$",
    re.IGNORECASE,
)

REVIEWER_META_TAGS = frozenset({
    "false-positive",
    "false-positive-avoidance",
    "near-miss-false-positive",
    "false-block",
    "false-alarm",
    "false-refutation",
    "missed-refutation",
    "refuted",
    "bot-false-positive",
    "meta-review",
    "cr-10",
    "full-rereview",
    "bot-verdicts",
    "bot-adjudication",
    "codex-adjudication",
    "codex-verdict",
    "approval-gate",
    "approve-gate",
    "finding-gate",
    "review-process",
    "review-method",
    "severity-calibration",
    "calibration",
    "verification-method",
    "verification-technique",
    "tooling-trap",
    "loop-mechanics",
    "self-wake",
    "monitor",
    "coordinator",
    "author-correction",
    "accepted-author-correction",
    "validated-correction",
    "prose-rebuttal",
    "bot-refutation",
})

GENERIC_LEARNING_TAGS = frozenset({
    "review-learning",
    "missed-by-me",
    "missed-by-bots",
    "bot-blind",
    "bot-lead",
    "follow-up-review",
    "follow-up",
    "new-head",
    "new-pr",
    "post-merge",
    "pre-existing",
    "near-miss",
    "python",
    "typescript",
    "javascript",
    "elixir",
    "go",
    "rust",
    "ruby",
    "java",
    "react",
    "auto",
    "pr-review",
    "self-implementation",
})

HIGH_SIGNAL_TAGS = frozenset({
    "data-loss",
    "security",
    "authz",
    "authorization",
    "concurrency",
    "silent-failure",
    "cross-repo",
    "missed-by-me",
    "bot-blind",
    "locking",
    "idempotency",
    "retry",
    "external-service-contract",
    "external-contract",
})

SOURCE_PR_RE = re.compile(r"/([^/]+)/(?:pull|-/merge_requests)/(\d+)\b", re.IGNORECASE)
MD_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
PATH_TOKEN_RE = re.compile(
    r"`((?:src|lib|app|pkg|internal|cmd|services|packages|modules|components|routes|models|workers|tests|test|spec)/[A-Za-z0-9_./\[\]-]+\.[A-Za-z0-9]+)(?::\d+(?:-\d+)?)?`"
)

BOT_AUTHORS = {
    "dependabot",
    "dependabot[bot]",
    "renovate",
    "renovate[bot]",
    "github-actions",
    "github-actions[bot]",
    "codecov[bot]",
    "greenkeeper[bot]",
    "snyk-bot",
    "pre-commit-ci[bot]",
    "mergify[bot]",
    "allcontributors[bot]",
}

BOT_TITLE_RE = re.compile(
    r"^\s*(?:chore\(deps\)|build\(deps\)|bump\b|revert\b|merge\b.*branch|auto-?update\b)",
    re.IGNORECASE,
)

BUG_FIX_RE = re.compile(
    r"\b(?:fix|fixes|fixed|bug|regression|hotfix|crash|panic|error|broken|race|leak|deadlock|patch)\b",
    re.IGNORECASE,
)

REVERT_RE = re.compile(r"\brevert\b", re.IGNORECASE)

SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)
PR_NUM_TITLE_RE = re.compile(r"\(#(\d+)\)")
FENCED_BLOCK_RE = re.compile(r"```(?:diff|patch)?\n.*?```", re.DOTALL | re.IGNORECASE)
PATCH_HEADER_RE = re.compile(r"^(?:diff --git |index [0-9a-f]+\.\.[0-9a-f]+|--- [ab]/|\+\+\+ [ab]/|@@ -\d+)", re.MULTILINE)
WORD_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")
TREE_LINE_RE = re.compile(r"[├└│]──")

STOP_TOKENS = {
    "the", "and", "for", "with", "that", "this", "from", "return", "true", "false",
    "none", "null", "def", "class", "import", "const", "let", "var", "function",
    "self", "assert", "assertequal", "test", "expect", "should", "when", "then",
}

DOC_OR_CONFIG_EXTS = {
    ".md", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
    ".lock", ".toml", ".yaml", ".yml", ".json", ".ini", ".cfg", ".conf", ".env",
}

DOC_OR_CONFIG_NAMES = {
    "license", "licence", "readme", "changelog", "contributing", "codeowners",
    "gitignore", ".gitignore", ".gitattributes", ".editorconfig", "makefile",
    "dockerfile", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "uv.lock", "cargo.lock", "go.sum", "mix.lock", "gemfile.lock",
}

TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "e2e"}

HARNESS_RULE_GLOB = ".claude/rules"
HARNESS_SKILL_GLOB = ".claude/skills"
HARNESS_SETTINGS_FILE = ".claude/settings.json"
HARNESS_HOOKS_GLOB = ".claude/hooks"
HARNESS_CHECKS_GLOB = ".claude/checks"
HARNESS_EXACT_FILES = (*ROOT_HARNESS_FILES, HARNESS_SETTINGS_FILE)
HARNESS_DIRS = (HARNESS_RULE_GLOB, HARNESS_SKILL_GLOB, HARNESS_HOOKS_GLOB, HARNESS_CHECKS_GLOB)


def harness_git_pathspec_excludes() -> List[str]:
    return [f":!{p}" for p in HARNESS_EXACT_FILES] + [f":!{d}" for d in HARNESS_DIRS]


class RepoGymError(RuntimeError):
    """Domain error with an optional structured error code."""

    def __init__(self, message: str, code: str = "ERROR") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Filesystem, Git, Hashing & State Directory Helpers
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: pathlib.Path) -> str:
    return sha256_bytes(path.read_bytes())


def repo_slug(repo: pathlib.Path) -> str:
    resolved = str(repo.resolve())
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo.resolve().name).strip("-") or "repo"
    digest = sha256_text(resolved)[:10]
    return f"{name}-{digest}"


def resolve_state_dir(repo: pathlib.Path, state_dir: Optional[str] = None) -> pathlib.Path:
    if state_dir:
        return pathlib.Path(state_dir).expanduser().resolve()
    return pathlib.Path(tempfile.gettempdir()) / "repo-gym" / repo_slug(repo)


def _is_path_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def state_dir_claude_warning(repo: pathlib.Path, state_dir: pathlib.Path) -> Optional[str]:
    """Warn if state_dir sits inside ~/.claude or <repo>/.claude (can pollute Claude discovery/perms)."""
    resolved = state_dir.expanduser().resolve()
    home_claude = pathlib.Path.home().resolve() / ".claude"
    repo_claude = repo.resolve() / ".claude"
    if _is_path_within(resolved, home_claude):
        return (
            f"State dir `{resolved}` is under `{home_claude}`; Claude Code may scan or restrict files inside ~/.claude. "
            "Use a path outside ~/.claude (e.g., default /tmp/repo-gym/... or ~/.cache/repo-gym/...)."
        )
    if _is_path_within(resolved, repo_claude):
        return (
            f"State dir `{resolved}` is under `{repo_claude}`; keep holdout/state outside the repo's .claude/ folder "
            "(e.g., default /tmp/repo-gym/...)."
        )
    return None


def run_cmd(
    args: Sequence[str],
    cwd: Optional[pathlib.Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = None,
    check: bool = False,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd else None,
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        proc = subprocess.CompletedProcess(list(args), returncode=127, stdout="", stderr=str(exc))
    if check and proc.returncode != 0:
        raise RepoGymError(
            f"Command failed ({proc.returncode}): {' '.join(args)}\n{proc.stderr.strip() or proc.stdout.strip()}",
            code="CMD_FAILED",
        )
    return proc


def run_shell(
    cmd: str,
    cwd: pathlib.Path,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def git_commit_exists(repo: pathlib.Path, rev: str) -> bool:
    if not rev:
        return False
    proc = run_cmd(["git", "cat-file", "-e", f"{rev}^{{commit}}"], cwd=repo)
    return proc.returncode == 0


def git_resolve_rev(repo: pathlib.Path, rev: str) -> Optional[str]:
    proc = run_cmd(["git", "rev-parse", "--verify", f"{rev}^{{commit}}"], cwd=repo)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_file_exists_at(repo: pathlib.Path, rev: str, rel_path: str) -> bool:
    proc = run_cmd(["git", "cat-file", "-e", f"{rev}:{rel_path}"], cwd=repo)
    return proc.returncode == 0


def git_tracked_files(repo: pathlib.Path) -> List[str]:
    proc = run_cmd(["git", "ls-files"], cwd=repo)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def git_remote_url(repo: pathlib.Path) -> str:
    proc = run_cmd(["git", "remote", "get-url", "origin"], cwd=repo)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def parse_github_repo(remote_url: str) -> Optional[Tuple[str, str]]:
    if not remote_url:
        return None
    m = re.match(r"^(?:git@github\.com:|https?://github\.com/|ssh://git@github\.com/)([^/]+)/([^/]+?)(?:\.git)?/?$", remote_url.strip())
    if not m:
        return None
    return m.group(1), m.group(2)


def is_harness_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if norm in HARNESS_EXACT_FILES or norm == ".claude":
        return True
    for d in HARNESS_DIRS:
        if norm == d or norm.startswith(d + "/"):
            return True
    return False


def collect_harness_files(repo: pathlib.Path) -> Dict[str, bytes]:
    """Return mapping of relative POSIX harness path -> raw bytes."""
    found: Dict[str, bytes] = {}
    for exact_rel in HARNESS_EXACT_FILES:
        exact_file = repo / exact_rel
        if exact_file.is_file():
            found[exact_rel] = exact_file.read_bytes()

    for sub in HARNESS_DIRS:
        base = repo / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file():
                rel = p.relative_to(repo).as_posix()
                found[rel] = p.read_bytes()
    return dict(sorted(found.items()))


def check_gitignored_harness_paths(repo: pathlib.Path) -> List[str]:
    """Return harness paths/directories that are ignored by git."""
    candidates: List[str] = list(ROOT_HARNESS_FILES) + [HARNESS_RULE_GLOB + "/", HARNESS_SKILL_GLOB + "/"]
    for rel in sorted(collect_harness_files(repo).keys()):
        if rel not in candidates:
            candidates.append(rel)
    ignored: List[str] = []
    for rel in candidates:
        proc = run_cmd(["git", "check-ignore", "-q", rel], cwd=repo)
        if proc.returncode == 0:
            ignored.append(rel.rstrip("/"))
    return ignored


def compute_harness_fingerprint(files: Dict[str, bytes]) -> str:
    hasher = hashlib.sha256()
    for rel in sorted(files.keys()):
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(hashlib.sha256(files[rel]).digest())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def write_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def read_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_iso_timestamp(ts: str) -> float:
    if not ts:
        return 0.0
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


# ---------------------------------------------------------------------------
# Pure Classification, Sanitization, Frontmatter & N-gram Helpers
# ---------------------------------------------------------------------------

def classify_path(rel_path: str) -> str:
    """Classify a repo-relative path into 'test', 'doc_or_config', or 'prod'."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    lower = norm.lower()
    parts = lower.split("/")
    filename = parts[-1]
    dir_parts = parts[:-1]
    _, ext = os.path.splitext(filename)

    if any(d in TEST_DIR_NAMES for d in dir_parts):
        # Ignore pure fixtures/data markdown unless it looks like a test file
        if ext in {".md", ".png", ".jpg", ".svg"}:
            return "doc_or_config"
        return "test"

    if (
        filename.startswith("test_")
        or re.search(r"(?:_test|\.test|\.spec|_spec)\.[^.]+$", filename) is not None
        or filename in {"conftest.py", "jest.config.js", "jest.config.ts", "vitest.config.ts"}
    ):
        if filename.startswith("jest.config") or filename.startswith("vitest.config"):
            return "doc_or_config"
        return "test"

    if lower.startswith("docs/") or lower.startswith(".github/") or lower.startswith(".claude/"):
        return "doc_or_config"
    if filename in DOC_OR_CONFIG_NAMES or ext in DOC_OR_CONFIG_EXTS:
        return "doc_or_config"
    if is_harness_path(norm):
        return "doc_or_config"

    return "prod"


def subsystem_for_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    if len(parts) <= 1:
        return "(root)"
    if len(parts) == 2:
        return parts[0]
    return "/".join(parts[:2])


_POST_HOC_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s*|\*\*)?(?:changes(?:\s+made)?|what\s+changed|implementation(?:\s+details)?|"
    r"how(?:\s+it\s+works|\s+this\s+works)?|files?\s+changed|testing(?:\s+done)?|test\s+plan|"
    r"verification|checklist|screenshots?|solution|approach|summary\s+of\s+changes)\b",
    re.IGNORECASE,
)

_QUOTED_LITERAL_RE = re.compile(r'"([^"\\\n]{22,200})"|\'([^\'\\\n]{22,200})\'')
_TEST_DECL_LINE_RE = re.compile(r'^\s*(?:test|it|describe|context|def\s+test_|#|//|--|\*)')
_SQL_LITERAL_RE = re.compile(r'\b(?:SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b', re.IGNORECASE)


def sanitize_prompt(
    title: str,
    body: str,
    style: str = "pr",
    max_body_chars: Optional[int] = None,
) -> str:
    """Build a clean task prompt from PR/commit title & body without leaking diffs or SHAs."""
    text = (body or "").strip()
    if style == "ticket":
        # Strip all fenced blocks and post-hoc implementation/testing sections
        text = FENCED_BLOCK_RE.sub("", text)
        kept_lines: List[str] = []
        skip_section = False
        for line in text.splitlines():
            stripped = line.strip()
            is_heading = bool(re.match(r"^#{1,4}\s+", stripped) or (stripped.startswith("**") and stripped.endswith("**") and len(stripped) < 60))
            if is_heading:
                if _POST_HOC_HEADING_RE.match(stripped):
                    skip_section = True
                    continue
                skip_section = False
            if skip_section:
                continue
            kept_lines.append(line)
        text = "\n".join(kept_lines).strip()
    else:
        # Remove fenced diff/patch blocks
        text = FENCED_BLOCK_RE.sub("[diff block omitted]", text)

    # Strip raw patch sections line by line
    cleaned_lines: List[str] = []
    in_patch = False
    for line in text.splitlines():
        if PATCH_HEADER_RE.match(line):
            in_patch = True
            continue
        if in_patch:
            if line.startswith(("+", "-", " ", "@@", "index ", "---", "+++")):
                continue
            in_patch = False
        cleaned_lines.append(line)

    cleaned_body = "\n".join(cleaned_lines).strip()
    # Remove explicit commit SHAs (7-40 hex chars preceded by commit/sha/fix/revert or standalone long hex)
    cleaned_body = re.sub(
        r"\b(?:commit|sha|rev|revert(?:s|ed)?|fixes?)\s+[0-9a-f]{7,40}\b",
        "",
        cleaned_body,
        flags=re.IGNORECASE,
    )
    cleaned_body = re.sub(r"\b[0-9a-f]{12,40}\b", "[sha omitted]", cleaned_body, flags=re.IGNORECASE)
    cleaned_body = re.sub(r"\n{3,}", "\n\n", cleaned_body).strip()

    clean_title = (title or "").strip()
    clean_title = re.sub(r"\s*\(#\d+\)\s*$", "", clean_title).strip()
    max_body = int(max_body_chars) if max_body_chars is not None else 3000
    if max_body > 0 and len(cleaned_body) > max_body:
        cleaned_body = cleaned_body[:max_body].rstrip() + "\n...(truncated)"

    parts = [f"Task: {clean_title}"]
    if cleaned_body:
        parts.append("")
        parts.append(cleaned_body)
    parts.append("")
    parts.append(
        "Implement the requested change cleanly using repository conventions. "
        "Do not weaken or skip existing tests."
    )
    return "\n".join(parts)


def detect_unmentioned_test_literals(
    patch_text: str,
    prompt_text: str,
    base_prod_text: str = "",
) -> List[str]:
    """Find long exact prose literals asserted in a test patch but missing from prompt & base code."""
    prompt_low = (prompt_text or "").lower()
    base_low = (base_prod_text or "").lower()
    found: List[str] = []
    seen: Set[str] = set()
    for line in (patch_text or "").splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        code_ln = line[1:]
        if _TEST_DECL_LINE_RE.match(code_ln):
            continue
        for m in _QUOTED_LITERAL_RE.finditer(code_ln):
            lit = (m.group(1) or m.group(2) or "").strip()
            if lit.count(" ") < 2:
                continue
            if not re.search(r"[a-zA-Z]{3,}", lit):
                continue
            if "://" in lit or _SQL_LITERAL_RE.search(lit):
                continue
            if "/" in lit and " " not in lit:
                continue
            low = lit.lower()
            if low in seen:
                continue
            if low in prompt_low or (base_low and low in base_low):
                continue
            seen.add(low)
            found.append(lit)
            if len(found) >= 10:
                return found
    return found


def extract_word_ngrams(text: str, n: int = 5) -> Set[str]:
    tokens = [
        t.lower()
        for t in WORD_TOKEN_RE.findall(text)
        if len(t) >= 3 and t.lower() not in STOP_TOKENS
    ]
    if len(tokens) < n:
        return set()
    return {" ".join(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def extract_added_diff_lines(diff_text: str) -> str:
    added: List[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return "\n".join(added)


def is_bot_item(item: Dict[str, Any]) -> bool:
    author = str(item.get("author", "") or "").lower().strip()
    if author in BOT_AUTHORS or author.endswith("[bot]"):
        return True
    title = str(item.get("title", "") or "")
    if BOT_TITLE_RE.search(title):
        return True
    return False


_E2E_PATH_RE = re.compile(r"(?:^|/)(?:e2e|playwright|cypress)(?:/|$)|\.e2e\.|playwright\.|cypress\.", re.IGNORECASE)


def is_e2e_test_path(rel_path: str) -> bool:
    """Return True if a test path belongs to browser/E2E suites (Playwright/Cypress/e2e/)."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    return _E2E_PATH_RE.search(norm) is not None


def is_item_eligible(
    item: Dict[str, Any],
    max_files: int,
    max_diff_lines: int,
    include_e2e: bool = False,
) -> Tuple[bool, str]:
    if is_bot_item(item):
        return False, "bot_or_chore"
    if not item.get("base_commit") or not item.get("head_commit"):
        return False, "missing_commits"
    files = item.get("files", [])
    if not files:
        return False, "no_files"
    if len(files) > max_files:
        return False, "too_many_files"
    diff_lines = int(item.get("additions", 0)) + int(item.get("deletions", 0))
    if diff_lines > max_diff_lines:
        return False, "diff_too_large"
    prod_files = [f for f in files if classify_path(f) == "prod"]
    test_files = [f for f in files if classify_path(f) == "test"]
    if not prod_files:
        return False, "no_prod_files"
    if not test_files:
        return False, "no_test_files"
    if not include_e2e and all(is_e2e_test_path(f) for f in test_files):
        return False, "e2e_only_tests"
    title = str(item.get("title", "") or "").strip()
    if len(title) < 8:
        return False, "title_too_short"
    return True, "eligible"


def select_holdout_and_train(
    items: Sequence[Dict[str, Any]],
    holdout_count: int = 5,
    max_files: int = 12,
    max_diff_lines: int = 600,
    include_e2e: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
    """Chronologically split items newest-first into holdout and strictly older train set.

    Returns (holdout_items, train_items, cutoff_ts).
    Every item with timestamp >= cutoff_ts (and every holdout item) is excluded from train.
    """
    sorted_items = sorted(
        list(items),
        key=lambda x: (float(x.get("timestamp_epoch", parse_iso_timestamp(str(x.get("timestamp", ""))))), str(x.get("id", ""))),
        reverse=True,
    )

    holdout: List[Dict[str, Any]] = []
    holdout_ids: Set[str] = set()
    for item in sorted_items:
        if len(holdout) >= holdout_count:
            break
        eligible, _ = is_item_eligible(item, max_files=max_files, max_diff_lines=max_diff_lines, include_e2e=include_e2e)
        if eligible:
            holdout.append(item)
            holdout_ids.add(str(item.get("id", "")))

    if not holdout:
        return [], list(sorted_items), 0.0

    cutoff_ts = min(
        float(x.get("timestamp_epoch", parse_iso_timestamp(str(x.get("timestamp", "")))))
        for x in holdout
    )

    train: List[Dict[str, Any]] = []
    for item in sorted_items:
        item_id = str(item.get("id", ""))
        ts = float(item.get("timestamp_epoch", parse_iso_timestamp(str(item.get("timestamp", "")))))
        if item_id in holdout_ids:
            continue
        if ts >= cutoff_ts:
            continue
        train.append(item)

    return holdout, train, cutoff_ts


def parse_simple_frontmatter(text: str) -> Tuple[Optional[Dict[str, Any]], str, Optional[str]]:
    """Parse minimal YAML frontmatter (scalars and string lists) without PyYAML."""
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return None, text, None

    lines = text.splitlines()
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return None, text, "unterminated YAML frontmatter (missing closing '---')"

    data: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    current_block_key: Optional[str] = None
    for raw_line in lines[1:end_idx]:
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_block_key is not None and (raw_line.startswith(" ") or raw_line.startswith("\t")):
            existing_val = str(data.get(current_block_key, ""))
            data[current_block_key] = f"{existing_val} {stripped}".strip() if existing_val else stripped
            continue
        current_block_key = None
        if stripped.startswith("- "):
            if current_list_key is None:
                return None, text, f"unexpected list item in frontmatter: {stripped}"
            item = stripped[2:].strip().strip("'\"")
            data.setdefault(current_list_key, []).append(item)
            continue
        if ":" not in stripped:
            return None, text, f"invalid frontmatter line: {stripped}"
        current_list_key = None
        key, value = stripped.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            return None, text, f"empty frontmatter key: {stripped}"
        if value == "":
            data[key] = []
            current_list_key = key
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            if not inner:
                data[key] = []
            else:
                data[key] = [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
        elif value.lower() in {"true", "false"}:
            data[key] = value.lower() == "true"
        elif value in {">-", "|", ">", "|-"}:
            data[key] = ""
            current_block_key = key
        else:
            data[key] = value.strip("'\"")

    body = "\n".join(lines[end_idx + 1 :])
    return data, body, None


def _expand_braces(pattern: str, limit: int = 64) -> List[str]:
    if "{" not in pattern or "}" not in pattern:
        return [pattern]
    results: List[str] = [pattern]
    expanded_any = True
    while expanded_any and len(results) < limit:
        expanded_any = False
        next_results: List[str] = []
        for item in results:
            m = re.search(r"\{([^{}]+)\}", item)
            if not m:
                next_results.append(item)
                continue
            expanded_any = True
            prefix = item[: m.start()]
            suffix = item[m.end() :]
            for opt in m.group(1).split(","):
                next_results.append(f"{prefix}{opt.strip()}{suffix}")
                if len(next_results) >= limit:
                    break
            if len(next_results) >= limit:
                break
        results = next_results
    return results


def path_exists_in_repo(
    norm_path: str,
    repo: pathlib.Path,
    tracked: Sequence[str],
    tracked_set: Optional[Set[str]] = None,
) -> bool:
    """Return True if a file, directory prefix, or glob pattern exists in tracked repo files or on disk."""
    raw = (norm_path or "").replace("\\", "/").lstrip("./").strip()
    if not raw:
        return False
    tset = tracked_set if tracked_set is not None else set(tracked)
    trimmed = raw.rstrip("/")
    if raw in tset or trimmed in tset:
        return True
    if any(t.startswith(trimmed + "/") for t in tracked):
        return True
    if (repo / trimmed).exists():
        return True
    return glob_matches_any(raw, tracked)


def glob_match_single(pattern: str, rel_path: str) -> bool:
    """Match a single POSIX path against a glob pattern supporting **/ and {a,b} braces."""
    return glob_matches_any(pattern, [rel_path])


def glob_matches_any(pattern: str, tracked_files: Sequence[str]) -> bool:
    """Match a POSIX glob pattern (supporting **/, {a,b} braces, and dir/) against tracked repo paths."""
    raw = pattern.replace("\\", "/").lstrip("./").strip()
    if not raw:
        return False
    for pat in _expand_braces(raw):
        pat = pat.replace("\\", "/").lstrip("./").strip()
        if not pat:
            continue
        if pat.endswith("/"):
            for rel in tracked_files:
                norm = rel.replace("\\", "/").lstrip("./")
                if norm.startswith(pat):
                    return True
            continue
        if not any(ch in pat for ch in ("*", "?", "[")):
            for rel in tracked_files:
                norm = rel.replace("\\", "/").lstrip("./")
                if norm == pat or norm.startswith(pat + "/"):
                    return True
            continue
        # Build regex for ** support (**/ matches zero or more directories)
        regex_parts: List[str] = ["^"]
        i = 0
        while i < len(pat):
            ch = pat[i]
            if pat[i : i + 3] == "**/":
                regex_parts.append("(?:.*/)?")
                i += 3
            elif pat[i : i + 2] == "**":
                regex_parts.append(".*")
                i += 2
            elif ch == "*":
                regex_parts.append("[^/]*")
                i += 1
            elif ch == "?":
                regex_parts.append("[^/]")
                i += 1
            else:
                regex_parts.append(re.escape(ch))
                i += 1
        regex_parts.append("$")
        compiled = re.compile("".join(regex_parts))
        for rel in tracked_files:
            norm = rel.replace("\\", "/").lstrip("./")
            if compiled.match(norm) or fnmatch.fnmatch(norm, pat):
                return True
    return False


# ---------------------------------------------------------------------------
# Pure Scorecard Decision Engine
# ---------------------------------------------------------------------------

def _safe_mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(float(sum(values)) / len(values), 2)


def _safe_median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(float(statistics.median(values)), 2)


def exact_mcnemar_p(fixed: int, regressed: int) -> float:
    """Exact two-sided binomial sign test (McNemar) over discordant pairs."""
    n = int(fixed) + int(regressed)
    if n <= 0:
        return 1.0
    k_max = max(int(fixed), int(regressed))
    tail = sum(math.comb(n, k) for k in range(k_max, n + 1)) / float(2 ** n)
    return round(min(1.0, 2.0 * tail), 4)


def wilson_ci(passes: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    """95% Wilson score confidence interval for a binomial pass rate."""
    if total <= 0:
        return (0.0, 0.0)
    p = float(passes) / float(total)
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    margin = (z / denom) * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)
    lo = max(0.0, center - margin)
    hi = min(1.0, center + margin)
    return (round(lo, 3), round(hi, 3))


def derive_default_allowed_tools(test_cmd: str) -> str:
    """Derive a safe --allowedTools value pre-approving the repo's test runner."""
    base_tools = "Read,Edit,Write,Glob,Grep"
    if not (test_cmd or "").strip():
        return base_tools
    try:
        tokens = shlex.split(test_cmd.strip())
    except ValueError:
        tokens = test_cmd.strip().split()
    if not tokens:
        return base_tools
    # Skip leading env assignments (FOO=bar)
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
        idx += 1
    if idx >= len(tokens):
        return base_tools
    cmd0 = tokens[idx]
    rest = tokens[idx + 1 :]
    if cmd0 in {"npx", "bunx", "pnpm", "yarn", "bundle", "mix", "cargo", "go", "make", "npm"} and rest:
        if cmd0 == "bundle" and rest[0] == "exec" and len(rest) >= 2:
            prefix = f"{cmd0} {rest[0]} {rest[1]}"
        else:
            prefix = f"{cmd0} {rest[0]}"
    elif cmd0 in {"python", "python3"} and len(rest) >= 2 and rest[0] == "-m":
        prefix = f"{cmd0} -m {rest[1]}"
    elif cmd0 in {"pytest", "jest", "vitest", "rspec", "mix"}:
        prefix = cmd0
    else:
        return base_tools
    return f"{base_tools},Bash({prefix}*)"


def _arm_trials_list(arm_dict: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not arm_dict:
        return []
    trials = arm_dict.get("trials")
    if isinstance(trials, list) and trials:
        return trials
    return [arm_dict]


def _turn_metric(entry: Dict[str, Any]) -> Optional[float]:
    val = entry.get("effective_turns")
    if val is None:
        val = entry.get("num_turns")
    return float(val) if val is not None else None


def paired_task_permutation_p(task_deltas: Sequence[float], seed: int = 42) -> float:
    """Two-sided paired sign-flip permutation p-value clustered at the task level."""
    nz = [float(d) for d in task_deltas if abs(float(d)) > 1e-9]
    n = len(nz)
    if n == 0:
        return 1.0
    obs = abs(sum(nz))
    if n <= 14:
        total = 1 << n
        extreme = 0
        for signs in itertools.product((-1.0, 1.0), repeat=n):
            val = abs(sum(d * s for d, s in zip(nz, signs)))
            if val >= obs - 1e-12:
                extreme += 1
        return round(extreme / float(total), 4)
    rng = random.Random(seed)
    flips = 5000
    extreme = 0
    for _ in range(flips):
        val = abs(sum(d if rng.random() < 0.5 else -d for d in nz))
        if val >= obs - 1e-12:
            extreme += 1
    return round((extreme + 1) / float(flips + 1), 4)


def _format_delta_pct(reduction_pct: Optional[float], kind: str = "count") -> str:
    if reduction_pct is None:
        return "n/a"
    val = float(reduction_pct)
    if abs(val) < 0.05:
        return "0.0% (no change)"
    if kind == "duration":
        return f"{val:.1f}% faster" if val > 0 else f"{abs(val):.1f}% slower"
    return f"{val:.1f}% fewer" if val > 0 else f"{abs(val):.1f}% more"


def compute_scorecard(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute paired A/B scorecard with task-level cluster stats and honest verdicts."""
    validated_count = len(results)
    baseline_task_passed = 0
    treated_task_passed = 0

    total_paired_trials = 0
    baseline_trial_passes = 0
    treated_trial_passes = 0
    fixed_trials = 0
    regressed_trials = 0
    both_pass_trials = 0
    both_fail_trials = 0

    task_b_rates: List[float] = []
    task_t_rates: List[float] = []
    task_deltas: List[float] = []
    tasks_improved = 0
    tasks_regressed = 0
    tasks_tied = 0
    always_pass_tasks = 0
    always_fail_tasks = 0
    zero_edit_tasks = 0
    zero_edit_trials = 0
    rule_conflict_trials = 0

    b_turns: List[float] = []
    t_turns: List[float] = []
    b_tools: List[float] = []
    t_tools: List[float] = []
    b_durs: List[float] = []
    t_durs: List[float] = []
    b_costs: List[float] = []
    t_costs: List[float] = []
    b_recalls: List[float] = []
    t_recalls: List[float] = []
    total_cost_usd = 0.0

    for r in results:
        base_arm = r.get("baseline") or {}
        treat_arm = r.get("treated") or {}
        if base_arm.get("passed"):
            baseline_task_passed += 1
        if treat_arm.get("passed"):
            treated_task_passed += 1

        b_trials = _arm_trials_list(base_arm if base_arm else None)
        t_trials = _arm_trials_list(treat_arm if treat_arm else None)

        for bt in b_trials:
            if "files_edited" in bt and not bt.get("files_edited"):
                zero_edit_trials += 1
            if bt.get("rule_conflicts"):
                rule_conflict_trials += 1
            tm = _turn_metric(bt)
            if tm is not None:
                b_turns.append(tm)
            if bt.get("tool_calls") is not None:
                b_tools.append(float(bt["tool_calls"]))
            if bt.get("duration_sec") is not None:
                b_durs.append(float(bt["duration_sec"]))
            if bt.get("cost_usd") is not None:
                c = float(bt["cost_usd"])
                b_costs.append(c)
                total_cost_usd += c
            if bt.get("file_recall") is not None:
                b_recalls.append(float(bt["file_recall"]))

        for tt in t_trials:
            if "files_edited" in tt and not tt.get("files_edited"):
                zero_edit_trials += 1
            if tt.get("rule_conflicts"):
                rule_conflict_trials += 1
            tm = _turn_metric(tt)
            if tm is not None:
                t_turns.append(tm)
            if tt.get("tool_calls") is not None:
                t_tools.append(float(tt["tool_calls"]))
            if tt.get("duration_sec") is not None:
                t_durs.append(float(tt["duration_sec"]))
            if tt.get("cost_usd") is not None:
                c = float(tt["cost_usd"])
                t_costs.append(c)
                total_cost_usd += c
            if tt.get("file_recall") is not None:
                t_recalls.append(float(tt["file_recall"]))

        if b_trials and t_trials:
            pair_count = min(len(b_trials), len(t_trials))
            b_p = sum(1 for i in range(pair_count) if bool(b_trials[i].get("passed")))
            t_p = sum(1 for i in range(pair_count) if bool(t_trials[i].get("passed")))
            b_rate = b_p / float(pair_count)
            t_rate = t_p / float(pair_count)
            delta = t_rate - b_rate
            task_b_rates.append(b_rate)
            task_t_rates.append(t_rate)
            task_deltas.append(delta)
            all_no_edits = all(
                ("files_edited" in b_trials[i] and not b_trials[i].get("files_edited"))
                and ("files_edited" in t_trials[i] and not t_trials[i].get("files_edited"))
                for i in range(pair_count)
            )
            if b_rate == 1.0 and t_rate == 1.0:
                always_pass_tasks += 1
            elif b_rate == 0.0 and t_rate == 0.0:
                if all_no_edits:
                    zero_edit_tasks += 1
                else:
                    always_fail_tasks += 1
            if delta > 1e-9:
                tasks_improved += 1
            elif delta < -1e-9:
                tasks_regressed += 1
            else:
                tasks_tied += 1

            for i in range(pair_count):
                total_paired_trials += 1
                bp = bool(b_trials[i].get("passed"))
                tp = bool(t_trials[i].get("passed"))
                if bp:
                    baseline_trial_passes += 1
                if tp:
                    treated_trial_passes += 1
                if bp and tp:
                    both_pass_trials += 1
                elif not bp and tp:
                    fixed_trials += 1
                elif bp and not tp:
                    regressed_trials += 1
                else:
                    both_fail_trials += 1

    mean_b_turns = _safe_mean(b_turns)
    mean_t_turns = _safe_mean(t_turns)
    mean_b_tools = _safe_mean(b_tools)
    mean_t_tools = _safe_mean(t_tools)
    mean_b_dur = _safe_mean(b_durs)
    mean_t_dur = _safe_mean(t_durs)

    turns_reduction_pct: Optional[float] = None
    if mean_b_turns and mean_b_turns > 0 and mean_t_turns is not None:
        turns_reduction_pct = round(((mean_b_turns - mean_t_turns) / mean_b_turns) * 100.0, 1)

    tool_calls_reduction_pct: Optional[float] = None
    if mean_b_tools and mean_b_tools > 0 and mean_t_tools is not None:
        tool_calls_reduction_pct = round(((mean_b_tools - mean_t_tools) / mean_b_tools) * 100.0, 1)

    dur_reduction_pct: Optional[float] = None
    if mean_b_dur and mean_b_dur > 0 and mean_t_dur is not None:
        dur_reduction_pct = round(((mean_b_dur - mean_t_dur) / mean_b_dur) * 100.0, 1)

    p_val = exact_mcnemar_p(fixed_trials, regressed_trials)
    task_perm_p = paired_task_permutation_p(task_deltas)
    mean_b_task_rate = round(statistics.fmean(task_b_rates), 3) if task_b_rates else 0.0
    mean_t_task_rate = round(statistics.fmean(task_t_rates), 3) if task_t_rates else 0.0
    mean_delta = (mean_t_task_rate - mean_b_task_rate) if task_deltas else 0.0
    discriminating_tasks = max(0, len(task_deltas) - always_pass_tasks - always_fail_tasks - zero_edit_tasks)
    b_ci = list(wilson_ci(baseline_trial_passes, total_paired_trials))
    t_ci = list(wilson_ci(treated_trial_passes, total_paired_trials))

    dur_regressed = dur_reduction_pct is not None and dur_reduction_pct < -5.0

    notes: List[str] = []
    if total_paired_trials == 0 or (baseline_trial_passes == 0 and treated_trial_passes == 0):
        verdict = "INCONCLUSIVE"
        if validated_count == 0:
            notes.append("No validated F2P holdout tasks ran.")
        elif total_paired_trials == 0:
            notes.append("Single-arm run; no paired baseline vs. treated observations.")
        else:
            notes.append("Both baseline and treated passed 0 paired trials; raise --max-turns or check task difficulty/setup.")
    elif mean_delta > 1e-9 and task_perm_p <= 0.10 and tasks_regressed == 0 and tasks_improved >= 2:
        verdict = "IMPROVED"
        notes.append(f"Consistent task-level gain across {tasks_improved} improved task(s) (task permutation p={task_perm_p}).")
    elif mean_delta < -1e-9 and task_perm_p <= 0.10 and tasks_improved == 0 and tasks_regressed >= 2:
        verdict = "REGRESSED"
        notes.append(f"Consistent task-level regression across {tasks_regressed} task(s) (task permutation p={task_perm_p}).")
    elif mean_delta > 1e-9:
        verdict = "TENTATIVE_IMPROVEMENT"
        notes.append(
            f"Positive delta ({tasks_improved} task(s) improved, {tasks_regressed} regressed), but not statistically significant "
            f"(task permutation p={task_perm_p}, {discriminating_tasks}/{len(task_deltas)} discriminating task(s))."
        )
    elif (
        abs(mean_delta) <= 1e-9
        and treated_trial_passes > 0
        and tasks_regressed == 0
        and not dur_regressed
        and (
            (turns_reduction_pct is not None and turns_reduction_pct >= 15.0)
            or (tool_calls_reduction_pct is not None and tool_calls_reduction_pct >= 15.0)
            or (dur_reduction_pct is not None and dur_reduction_pct >= 20.0)
        )
    ):
        verdict = "IMPROVED_EFFICIENCY"
        if len(task_deltas) < 5:
            notes.append(f"Equal pass rate with efficiency gain, but small task sample ({len(task_deltas)} task(s)).")
        else:
            notes.append("Equal pass rate with meaningful reduction in turns, tool calls, or duration.")
    else:
        verdict = "NO_DETECTABLE_DIFFERENCE"
        if mean_delta < -1e-9:
            notes.append(
                f"Small/noisy dip ({baseline_trial_passes}/{total_paired_trials} -> {treated_trial_passes}/{total_paired_trials}, "
                f"task permutation p={task_perm_p}); not enough evidence to call REGRESSED."
            )
        elif dur_regressed and (
            (turns_reduction_pct is not None and turns_reduction_pct >= 15.0)
            or (tool_calls_reduction_pct is not None and tool_calls_reduction_pct >= 15.0)
        ):
            notes.append("Fewer turns/tool calls did not count as IMPROVED_EFFICIENCY because duration got >5% slower.")
        else:
            notes.append(
                f"No detectable pass-rate or efficiency difference ({discriminating_tasks}/{len(task_deltas)} discriminating task(s), "
                f"task permutation p={task_perm_p})."
            )

    if zero_edit_trials > 0:
        notes.append(
            f"{zero_edit_trials} trial(s) changed 0 files (possible setup, permission, or sandbox issue rather than task difficulty)."
        )

    return {
        "verdict": verdict,
        "notes": notes,
        "validated_count": validated_count,
        "total_paired_trials": total_paired_trials,
        "baseline_passed": baseline_task_passed,
        "treated_passed": treated_task_passed,
        "baseline_trial_passes": baseline_trial_passes,
        "treated_trial_passes": treated_trial_passes,
        "fixed_by_harness": fixed_trials,
        "regressed_by_harness": regressed_trials,
        "both_pass": both_pass_trials,
        "both_fail": both_fail_trials,
        "tasks_improved": tasks_improved,
        "tasks_regressed": tasks_regressed,
        "tasks_tied": tasks_tied,
        "always_pass_tasks": always_pass_tasks,
        "always_fail_tasks": always_fail_tasks,
        "zero_edit_tasks": zero_edit_tasks,
        "zero_edit_trials": zero_edit_trials,
        "rule_conflict_trials": rule_conflict_trials,
        "discriminating_tasks": discriminating_tasks,
        "mean_baseline_task_pass_rate": mean_b_task_rate,
        "mean_treated_task_pass_rate": mean_t_task_rate,
        "task_permutation_p": task_perm_p,
        "mcnemar_p": p_val,
        "baseline_ci_95": b_ci,
        "treated_ci_95": t_ci,
        "mean_baseline_turns": mean_b_turns,
        "mean_treated_turns": mean_t_turns,
        "median_baseline_turns": _safe_median(b_turns),
        "median_treated_turns": _safe_median(t_turns),
        "turns_reduction_pct": turns_reduction_pct,
        "mean_baseline_tool_calls": mean_b_tools,
        "mean_treated_tool_calls": mean_t_tools,
        "tool_calls_reduction_pct": tool_calls_reduction_pct,
        "mean_baseline_duration_sec": mean_b_dur,
        "mean_treated_duration_sec": mean_t_dur,
        "duration_reduction_pct": dur_reduction_pct,
        "mean_baseline_cost_usd": _safe_mean(b_costs),
        "mean_treated_cost_usd": _safe_mean(t_costs),
        "total_cost_usd": round(total_cost_usd, 4),
        "mean_baseline_file_recall": _safe_mean(b_recalls),
        "mean_treated_file_recall": _safe_mean(t_recalls),
    }


# ---------------------------------------------------------------------------
# Subcommand: doctor
# ---------------------------------------------------------------------------

def detect_tooling_hints(repo: pathlib.Path) -> Dict[str, Any]:
    languages: List[str] = []
    test_hints: List[str] = []

    if (repo / "package.json").is_file():
        languages.append("javascript/typescript")
        try:
            pkg = read_json(repo / "package.json")
            scripts = pkg.get("scripts") or {}
            if "test" in scripts:
                test_hints.append(f"npm test ({scripts['test']})")
        except (OSError, ValueError):
            test_hints.append("npm test")
    if (repo / "pyproject.toml").is_file() or (repo / "pytest.ini").is_file() or (repo / "setup.py").is_file():
        languages.append("python")
        test_hints.append("pytest {test_files}")
        test_hints.append("python3 -m unittest {test_files}")
    if (repo / "Cargo.toml").is_file():
        languages.append("rust")
        test_hints.append("cargo test")
    if (repo / "go.mod").is_file():
        languages.append("go")
        test_hints.append("go test ./...")
    if (repo / "mix.exs").is_file():
        languages.append("elixir")
        test_hints.append("mix test {test_files}")
    if (repo / "Makefile").is_file():
        test_hints.append("make test")

    has_test_db_risk = (
        (repo / "mix.exs").is_file()
        or (repo / "prisma" / "schema.prisma").is_file()
        or (repo / "alembic.ini").is_file()
        or (repo / "db" / "schema.rb").is_file()
        or (repo / "manage.py").is_file()
        or any(repo.glob("drizzle.config.*"))
    )
    return {"languages": languages, "test_hints": test_hints, "has_test_db_risk": has_test_db_risk}


def cmd_doctor(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)

    git_proc = run_cmd(["git", "--version"])
    git_ok = git_proc.returncode == 0
    is_git_repo = run_cmd(["git", "rev-parse", "--is-inside-work-tree"], cwd=repo).returncode == 0

    gh_proc = run_cmd(["gh", "--version"])
    gh_installed = gh_proc.returncode == 0
    gh_authed = False
    if gh_installed:
        gh_authed = run_cmd(["gh", "auth", "status"]).returncode == 0

    remote_url = git_remote_url(repo) if is_git_repo else ""
    gh_repo = parse_github_repo(remote_url)

    claude_proc = run_cmd(["claude", "--version"])
    claude_ok = claude_proc.returncode == 0

    source_mode = "github" if (gh_installed and gh_authed and gh_repo is not None) else "git"
    harness_files = sorted(collect_harness_files(repo).keys())
    gitignored_harness = check_gitignored_harness_paths(repo) if is_git_repo else []
    state_warn = state_dir_claude_warning(repo, state_dir)
    hints = detect_tooling_hints(repo)
    tooling = repo_gym_hooks.detect_fast_tooling(repo)

    payload = {
        "version": VERSION,
        "repo": str(repo),
        "state_dir": str(state_dir),
        "state_dir_warning": state_warn,
        "python_version": sys.version.split()[0],
        "git_available": git_ok,
        "git_version": git_proc.stdout.strip() if git_ok else None,
        "is_git_repo": is_git_repo,
        "gh_available": gh_installed,
        "gh_authenticated": gh_authed,
        "github_remote": f"{gh_repo[0]}/{gh_repo[1]}" if gh_repo else None,
        "source_mode": source_mode,
        "claude_available": claude_ok,
        "claude_version": claude_proc.stdout.strip() if claude_ok else None,
        "claudecode_env_set": bool(os.environ.get("CLAUDECODE")),
        "existing_harness_files": harness_files,
        "gitignored_harness_paths": gitignored_harness,
        "languages": hints["languages"],
        "test_hints": hints["test_hints"],
        "tooling": tooling,
    }

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"repo-gym {VERSION}")
        print(f"  Repo:        {payload['repo']}")
        print(f"  State dir:   {payload['state_dir']}")
        print(f"  Python:      {payload['python_version']}")
        print(f"  Git:         {'ok' if git_ok else 'missing'} (repo: {is_git_repo})")
        print(f"  GitHub CLI:  {'ok' if gh_installed else 'missing'} (auth: {gh_authed}, remote: {payload['github_remote']})")
        print(f"  Source mode: {source_mode}")
        print(f"  Claude CLI:  {payload['claude_version'] if claude_ok else 'missing'}")
        print(f"  Harness:     {len(harness_files)} existing file(s)")
        if state_warn:
            print(f"  WARNING:     {state_warn}")
        if gitignored_harness:
            print(f"  WARNING:     gitignored harness path(s): {', '.join(gitignored_harness)}")
        if hints["test_hints"]:
            print(f"  Test hints:  {', '.join(hints['test_hints'])}")
        print(f"  Fast tooling / LSP:")
        print(f"    ast-grep:  {tooling['ast_grep'] or 'missing'} | opengrep: {tooling['opengrep'] or 'missing'}")
        if tooling["typescript"]["has_tsconfig"]:
            ts_t = tooling["typescript"]
            print(f"    TS/JS:     tsgo={'ok' if ts_t['tsgo'] else 'missing'}, oxlint={'ok' if ts_t['oxlint'] else 'missing'}, vtsls={'ok' if ts_t['vtsls'] else 'missing'}")
        if tooling["elixir"]["has_mix"]:
            ex_t = tooling["elixir"]
            print(f"    Elixir:    version={ex_t['version'] or 'unknown'} (1.20+={ex_t['gradual_types_1_20']}), credo={ex_t['credo']}, lsp={'ok' if (ex_t['expert'] or ex_t['elixir_ls']) else 'missing'}")
        print(f"    Hooks/LSP: hooks={'ok' if tooling['claude']['has_repo_gym_hooks'] else 'missing'}, ENABLE_LSP_TOOL={'1' if tooling['claude']['lsp_tool_enabled'] else '0'}")
        if tooling["recommendations"]:
            print("  Recommended upgrades:")
            for rec in tooling["recommendations"][:6]:
                print(f"    - {rec}")
    return 0 if git_ok and is_git_repo else 1


# ---------------------------------------------------------------------------
# Subcommand: snapshot & rollback
# ---------------------------------------------------------------------------

def cmd_snapshot(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    backup_dir = state_dir / "backup"
    files_dir = backup_dir / "files"

    if files_dir.exists():
        shutil.rmtree(files_dir)
    files_dir.mkdir(parents=True, exist_ok=True)

    existing = collect_harness_files(repo)
    entries: List[Dict[str, str]] = []
    for rel, raw in existing.items():
        dst = files_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        entries.append({"path": rel, "sha256": sha256_bytes(raw)})

    manifest = {
        "repo": str(repo),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "head": git_resolve_rev(repo, "HEAD") or "",
        "existing_dirs": {
            HARNESS_RULE_GLOB: (repo / HARNESS_RULE_GLOB).is_dir(),
            HARNESS_SKILL_GLOB: (repo / HARNESS_SKILL_GLOB).is_dir(),
            HARNESS_HOOKS_GLOB: (repo / HARNESS_HOOKS_GLOB).is_dir(),
            HARNESS_CHECKS_GLOB: (repo / HARNESS_CHECKS_GLOB).is_dir(),
            ".claude": (repo / ".claude").is_dir(),
        },
        "files": entries,
        "harness_fingerprint": compute_harness_fingerprint(existing),
    }
    write_json(backup_dir / "manifest.json", manifest)

    if args.json:
        print(json.dumps(manifest, indent=2))
    else:
        print(f"Saved snapshot of {len(entries)} harness file(s) to {backup_dir}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    backup_dir = state_dir / "backup"
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RepoGymError(f"No snapshot manifest found at {manifest_path}", code="NO_SNAPSHOT")

    manifest = read_json(manifest_path)
    backed_up: Dict[str, str] = {e["path"]: e["sha256"] for e in manifest.get("files", [])}
    current = collect_harness_files(repo)

    removed: List[str] = []
    restored: List[str] = []

    for rel in list(current.keys()):
        if rel not in backed_up:
            target = repo / rel
            if target.is_file():
                target.unlink()
                removed.append(rel)

    files_dir = backup_dir / "files"
    for rel in backed_up:
        src = files_dir / rel
        if not src.is_file():
            raise RepoGymError(f"Missing backup file: {src}", code="CORRUPT_SNAPSHOT")
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        raw = src.read_bytes()
        dst.write_bytes(raw)
        restored.append(rel)

    existing_dirs = manifest.get("existing_dirs") or {}
    for rel_dir in (HARNESS_CHECKS_GLOB, HARNESS_HOOKS_GLOB, HARNESS_SKILL_GLOB, HARNESS_RULE_GLOB, ".claude"):
        d = repo / rel_dir
        if not d.is_dir():
            continue
        # Remove empty subdirectories inside rules/skills first
        for child in sorted(d.rglob("*"), reverse=True):
            if child.is_dir():
                try:
                    child.rmdir()
                except OSError:
                    pass
        if not existing_dirs.get(rel_dir, False):
            try:
                d.rmdir()
            except OSError:
                pass

    result = {
        "repo": str(repo),
        "restored": sorted(restored),
        "removed": sorted(removed),
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Rollback complete: restored {len(restored)} file(s), removed {len(removed)} new file(s).")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: mine
# ---------------------------------------------------------------------------

def _fetch_merged_pr_numbers_graphql(
    repo: pathlib.Path,
    owner: str,
    name: str,
    limit: int,
    since_date: Optional[str] = None,
) -> Tuple[List[int], bool]:
    """Cursor-paginate merged PR numbers via GraphQL (avoids GitHub Search's 1,000-result cap)."""
    numbers: List[int] = []
    seen: Set[int] = set()
    cursor: Optional[str] = None
    truncated_by_limit = False

    while len(numbers) < limit:
        after_arg = f", after: {json.dumps(cursor)}" if cursor else ""
        query = (
            f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{"
            f" pullRequests(states: MERGED, first: 100, orderBy: {{field: UPDATED_AT, direction: DESC}}{after_arg}) {{"
            " pageInfo { hasNextPage endCursor }"
            " nodes { number mergedAt updatedAt }"
            " } } }"
        )
        gql_proc = run_cmd(["gh", "api", "graphql", "-f", f"query={query}"], cwd=repo, timeout=90)
        if gql_proc.returncode != 0:
            raise RepoGymError(f"gh api graphql pagination failed: {gql_proc.stderr.strip()}", code="GH_FAILED")
        pr_conn = ((json.loads(gql_proc.stdout).get("data") or {}).get("repository") or {}).get("pullRequests") or {}
        nodes = pr_conn.get("nodes") or []
        if not nodes:
            break
        all_older = True
        for node in nodes:
            if not node or "number" not in node:
                continue
            num = int(node["number"])
            merged_at = str(node.get("mergedAt") or "")
            updated_at = str(node.get("updatedAt") or merged_at)
            if since_date and updated_at[:10] >= since_date:
                all_older = False
            elif not since_date:
                all_older = False
            if since_date and merged_at and merged_at[:10] < since_date:
                continue
            if num not in seen:
                seen.add(num)
                numbers.append(num)
                if len(numbers) >= limit:
                    truncated_by_limit = True
                    break
        page_info = pr_conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or (since_date and all_older):
            break
        cursor = page_info.get("endCursor")
        if not cursor:
            break
    return numbers, truncated_by_limit


def _mine_github_prs(
    repo: pathlib.Path,
    owner: str,
    name: str,
    limit: int,
    since_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if since_date or limit > 500:
        numbers, truncated = _fetch_merged_pr_numbers_graphql(repo, owner, name, limit=limit, since_date=since_date)
        if truncated and since_date:
            sys.stderr.write(
                f"warning: reached --limit {limit} while paginating merged PRs since {since_date}; "
                "pass a higher --limit to mine all matching PRs.\n"
            )
            sys.stderr.flush()
    else:
        list_args = ["gh", "pr", "list", "--state", "merged", "--limit", str(limit), "--json", "number"]
        list_proc = run_cmd(list_args, cwd=repo, timeout=90)
        if list_proc.returncode != 0:
            raise RepoGymError(f"gh pr list failed: {list_proc.stderr.strip()}", code="GH_FAILED")
        numbers = [int(row["number"]) for row in json.loads(list_proc.stdout or "[]") if "number" in row]
    if not numbers:
        return []

    items: List[Dict[str, Any]] = []
    batch_size = 20
    for start in range(0, len(numbers), batch_size):
        batch = numbers[start : start + batch_size]
        aliases = []
        for idx, num in enumerate(batch):
            aliases.append(
                f"pr_{idx}: pullRequest(number: {num}) {{"
                " number title body mergedAt additions deletions"
                " author { login }"
                " mergeCommit { oid }"
                " baseRefOid"
                " files(first: 100) { nodes { path } }"
                " comments(first: 30) { nodes { body author { login } } }"
                " reviewThreads(first: 40) { nodes { path isResolved comments(first: 10) { nodes { body author { login } } } } }"
                " }"
            )
        query = f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {' '.join(aliases)} }} }}"
        gql_proc = run_cmd(["gh", "api", "graphql", "-f", f"query={query}"], cwd=repo, timeout=90)
        if gql_proc.returncode != 0:
            raise RepoGymError(f"gh api graphql failed: {gql_proc.stderr.strip()}", code="GH_FAILED")
        data = json.loads(gql_proc.stdout)
        repo_data = (data.get("data") or {}).get("repository") or {}
        for idx in range(len(batch)):
            pr = repo_data.get(f"pr_{idx}")
            if not pr:
                continue
            num = pr["number"]
            merge_oid = (pr.get("mergeCommit") or {}).get("oid") or ""
            head_commit = merge_oid if git_commit_exists(repo, merge_oid) else ""
            if not head_commit:
                find_proc = run_cmd(
                    ["git", "log", "--first-parent", "-n", "1", f"--grep=(#{num})", "--format=%H"],
                    cwd=repo,
                )
                if find_proc.returncode == 0 and find_proc.stdout.strip():
                    head_commit = find_proc.stdout.strip()
            base_commit = git_resolve_rev(repo, f"{head_commit}^1") if head_commit else None
            if not base_commit:
                candidate_base = pr.get("baseRefOid") or ""
                if git_commit_exists(repo, candidate_base):
                    base_commit = candidate_base

            files = [n["path"] for n in ((pr.get("files") or {}).get("nodes") or []) if n and n.get("path")]
            review_comments: List[Dict[str, Any]] = []
            for thread in ((pr.get("reviewThreads") or {}).get("nodes") or []):
                tpath = (thread or {}).get("path") or ""
                is_resolved = bool((thread or {}).get("isResolved", False))
                for c in ((thread or {}).get("comments") or {}).get("nodes") or []:
                    body = (c or {}).get("body") or ""
                    c_author = ((c or {}).get("author") or {}).get("login") or ""
                    if body.strip() and c_author.lower() not in BOT_AUTHORS:
                        review_comments.append({
                            "path": tpath,
                            "author": c_author,
                            "is_resolved": is_resolved,
                            "body": body.strip(),
                        })
            issue_comments: List[Dict[str, str]] = []
            for c in ((pr.get("comments") or {}).get("nodes") or []):
                body = (c or {}).get("body") or ""
                c_author = ((c or {}).get("author") or {}).get("login") or ""
                if body.strip() and c_author.lower() not in BOT_AUTHORS:
                    issue_comments.append({"author": c_author, "body": body.strip()})

            merged_at = pr.get("mergedAt") or ""
            items.append({
                "id": f"pr-{num}",
                "pr_number": num,
                "source": "github",
                "title": pr.get("title") or "",
                "body": pr.get("body") or "",
                "author": ((pr.get("author") or {}).get("login")) or "",
                "timestamp": merged_at,
                "timestamp_epoch": parse_iso_timestamp(merged_at),
                "head_commit": head_commit,
                "base_commit": base_commit or "",
                "additions": int(pr.get("additions") or 0),
                "deletions": int(pr.get("deletions") or 0),
                "files": files,
                "review_comments": review_comments,
                "comments": issue_comments,
            })
    return items


def _mine_git_commits(repo: pathlib.Path, limit: int, since_date: Optional[str] = None) -> List[Dict[str, Any]]:
    sep_rec = "\x1e"
    sep_fld = "\x1f"
    fmt = f"{sep_rec}%H{sep_fld}%P{sep_fld}%aI{sep_fld}%an{sep_fld}%s{sep_fld}%b{sep_fld}"
    git_args = ["git", "log", "--first-parent", "-n", str(limit)]
    if since_date:
        git_args.append(f"--since={since_date}")
    git_args.extend([f"--format={fmt}", "--numstat"])
    proc = run_cmd(git_args, cwd=repo, timeout=60, check=True)
    items: List[Dict[str, Any]] = []
    for raw_rec in proc.stdout.split(sep_rec):
        if not raw_rec.strip():
            continue
        parts = raw_rec.split(sep_fld)
        if len(parts) < 7:
            continue
        sha, parents_str, date_str, author, subject, body, stat_block = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2].strip(),
            parts[3].strip(),
            parts[4].strip(),
            parts[5].strip(),
            parts[6],
        )
        parents = parents_str.split()
        base_commit = parents[0] if parents else ""
        files: List[str] = []
        additions = 0
        deletions = 0
        for line in stat_block.splitlines():
            line = line.strip()
            if not line:
                continue
            cols = line.split("\t")
            if len(cols) < 3:
                continue
            add_s, del_s, fpath = cols[0], cols[1], cols[2]
            if " => " in fpath:
                # Handle rename notation {a => b} or a => b
                fpath = re.sub(r"\{[^{}]*? => ([^{}]*?)\}", r"\1", fpath)
                if " => " in fpath:
                    fpath = fpath.split(" => ", 1)[1]
            if add_s.isdigit():
                additions += int(add_s)
            if del_s.isdigit():
                deletions += int(del_s)
            files.append(fpath)

        pr_match = PR_NUM_TITLE_RE.search(subject)
        pr_num = int(pr_match.group(1)) if pr_match else None
        item_id = f"pr-{pr_num}" if pr_num is not None else f"commit-{sha[:10]}"

        items.append({
            "id": item_id,
            "pr_number": pr_num,
            "source": "git",
            "title": subject,
            "body": body,
            "author": author,
            "timestamp": date_str,
            "timestamp_epoch": parse_iso_timestamp(date_str),
            "head_commit": sha,
            "base_commit": base_commit,
            "additions": additions,
            "deletions": deletions,
            "files": files,
            "review_comments": [],
            "comments": [],
        })
    return items


# ---------------------------------------------------------------------------
# Review-Bot Learnings Ingestion, Filtering & Clustering
# ---------------------------------------------------------------------------

def normalize_repo_token(name: str) -> str:
    """Normalize a repo name or tag so snake_case and kebab-case match."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _parse_learning_date(raw_value: Any) -> Tuple[Optional[str], Optional[float]]:
    if raw_value is None:
        return None, None
    text = str(raw_value).strip().strip("'\"")
    if not text:
        return None, None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})$", text)
    if m:
        date_str = m.group(1)
        try:
            parsed = dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
            return date_str, parsed.timestamp()
        except ValueError:
            return None, None
    epoch = parse_iso_timestamp(text)
    if epoch > 0:
        date_str = dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).date().isoformat()
        return date_str, epoch
    return None, None


def _compact_prose(text: str, max_chars: int = 240) -> str:
    cleaned = " ".join((text or "").replace("\r", " ").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def _extract_markdown_sections(body: str) -> Dict[str, str]:
    matches = list(MD_SECTION_RE.finditer(body))
    if not matches:
        return {}
    sections: Dict[str, str] = {}
    for idx, match in enumerate(matches):
        heading = match.group(1).strip().lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sections[heading] = body[start:end].strip()
    return sections


def _extract_path_hints(text: str, limit: int = 6) -> List[str]:
    seen: List[str] = []
    for match in PATH_TOKEN_RE.finditer(text or ""):
        p = match.group(1).strip()
        if p not in seen:
            seen.append(p)
        if len(seen) >= limit:
            break
    return seen


def parse_learning_file(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    """Parse a structured or freeform review-learning markdown file."""
    if path.name.lower() in {"index.md", "readme.md"}:
        return None
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    fm, body, err = parse_simple_frontmatter(raw_text)
    if err or fm is None:
        fm = {}
        body = raw_text

    raw_tags = fm.get("tags")
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    norm_tags = [normalize_repo_token(t) for t in tags if normalize_repo_token(t)]
    created_date, created_epoch = _parse_learning_date(fm.get("created"))

    source_pr = str(fm.get("source_pr") or "").strip()
    source_pr_repo = ""
    source_pr_number: Optional[int] = None
    pr_match = SOURCE_PR_RE.search(source_pr)
    if pr_match:
        source_pr_repo = normalize_repo_token(pr_match.group(1))
        source_pr_number = int(pr_match.group(2))

    sections = _extract_markdown_sections(body)
    what_text = sections.get("what", "")
    action_text = sections.get("what to do instead", "") or sections.get("fix", "")
    evidence_text = sections.get("evidence", "")

    if not what_text:
        # Fallback for freeform / single-paragraph learnings
        paragraphs: List[str] = []
        for block in re.split(r"\n\s*\n", body.strip()):
            stripped = block.strip()
            if not stripped or stripped.startswith("#"):
                continue
            paragraphs.append(stripped)
            if len(paragraphs) >= 2:
                break
        what_text = " ".join(paragraphs)

    path_hints = _extract_path_hints(evidence_text + "\n" + body, limit=6)

    signal_score = sum(1 for t in norm_tags if t in HIGH_SIGNAL_TAGS)
    if action_text:
        signal_score += 1
    if path_hints:
        signal_score += 1

    return {
        "slug": path.stem,
        "path": str(path),
        "created_date": created_date,
        "created_epoch": created_epoch,
        "source": str(fm.get("source") or "").strip(),
        "tags": tags,
        "norm_tags": norm_tags,
        "source_pr": source_pr,
        "source_pr_repo": source_pr_repo,
        "source_pr_number": source_pr_number,
        "what": _compact_prose(what_text, max_chars=240),
        "action": _compact_prose(action_text, max_chars=200),
        "path_hints": path_hints,
        "is_cross_repo": "cross-repo" in norm_tags,
        "signal_score": signal_score,
    }


def _select_primary_topic(norm_tags: Sequence[str], target_norm_repos: Set[str]) -> str:
    for tag in norm_tags:
        if tag in GENERIC_LEARNING_TAGS or tag in target_norm_repos:
            continue
        return tag
    return "general"


def mine_learnings_dir(
    learnings_dir: pathlib.Path,
    target_repos: Sequence[str],
    cutoff_ts: float = 0.0,
    holdout_pr_numbers: Optional[Set[int]] = None,
    include_meta: bool = False,
    allow_undated: bool = False,
    max_learnings: int = 60,
) -> Dict[str, Any]:
    """Filter, firewall, cluster, and rank review-bot learnings for a target repo."""
    if not learnings_dir.is_dir():
        raise RepoGymError(f"Learnings directory not found: {learnings_dir}", code="LEARNINGS_DIR_NOT_FOUND")

    match_all = not target_repos or any(str(r).strip() == "*" for r in target_repos)
    target_norm_repos = {
        normalize_repo_token(r)
        for r in target_repos
        if str(r).strip() and str(r).strip() != "*" and normalize_repo_token(r)
    }
    holdout_prs = set(holdout_pr_numbers or set())
    cutoff_date = (
        dt.datetime.fromtimestamp(cutoff_ts, tz=dt.timezone.utc).date()
        if cutoff_ts > 0
        else None
    )

    stats = {
        "total_scanned": 0,
        "kept_count": 0,
        "selected_count": 0,
        "excluded_other_repo": 0,
        "excluded_meta": 0,
        "excluded_holdout_pr": 0,
        "excluded_post_cutoff": 0,
        "excluded_undated": 0,
    }

    kept: List[Dict[str, Any]] = []
    for md_path in sorted(learnings_dir.rglob("*.md")):
        entry = parse_learning_file(md_path)
        if entry is None:
            continue
        stats["total_scanned"] += 1

        norm_tags_set = set(entry["norm_tags"])
        norm_slug = normalize_repo_token(entry["slug"])

        # 1. Repo scoping
        if not match_all:
            repo_matched = (
                bool(norm_tags_set & target_norm_repos)
                or (entry["source_pr_repo"] in target_norm_repos)
                or any(norm_slug.startswith(r + "-") for r in target_norm_repos)
            )
            if not repo_matched:
                stats["excluded_other_repo"] += 1
                continue

        # 2. Reviewer-meta filter
        if not include_meta and (norm_tags_set & REVIEWER_META_TAGS):
            stats["excluded_meta"] += 1
            continue

        # 3. Holdout PR-number firewall
        pr_num = entry["source_pr_number"]
        pr_repo = entry["source_pr_repo"]
        if pr_num is not None and pr_num in holdout_prs:
            if match_all or not pr_repo or pr_repo in target_norm_repos:
                stats["excluded_holdout_pr"] += 1
                continue

        # 4. Chronological firewall (strictly older calendar date than cutoff)
        if cutoff_date is not None:
            c_date_str = entry["created_date"]
            if not c_date_str:
                if not allow_undated:
                    stats["excluded_undated"] += 1
                    continue
            else:
                try:
                    c_date = dt.date.fromisoformat(c_date_str)
                except ValueError:
                    if not allow_undated:
                        stats["excluded_undated"] += 1
                        continue
                    c_date = None
                if c_date is not None and c_date >= cutoff_date:
                    stats["excluded_post_cutoff"] += 1
                    continue

        entry["primary_topic"] = _select_primary_topic(entry["norm_tags"], target_norm_repos)
        kept.append(entry)

    # Sort all kept newest-first, then by signal score
    kept.sort(
        key=lambda e: (
            -(e["created_epoch"] if e["created_epoch"] is not None else -1.0),
            -int(e["signal_score"]),
            e["slug"],
        )
    )
    stats["kept_count"] = len(kept)

    # Cluster by primary topic
    clusters: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for entry in kept:
        clusters[entry["primary_topic"]].append(entry)

    topic_counts: List[Tuple[str, int, int]] = []
    for topic, entries in clusters.items():
        cross_count = sum(1 for e in entries if e["is_cross_repo"])
        topic_counts.append((topic, len(entries), cross_count))
    topic_counts.sort(key=lambda item: (-item[1], -item[2], item[0]))

    # Round-robin across top clusters so frequent topics get more slots while keeping diversity
    selected: List[Dict[str, Any]] = []
    if max_learnings > 0 and clusters:
        ordered_topics = [t for t, _c, _xr in topic_counts]
        cursors = {t: 0 for t in ordered_topics}
        while len(selected) < max_learnings:
            added_any = False
            for idx, topic in enumerate(ordered_topics):
                if len(selected) >= max_learnings:
                    break
                quota = 2 if idx < 5 else 1
                entries = clusters[topic]
                for _ in range(quota):
                    if len(selected) >= max_learnings:
                        break
                    pos = cursors[topic]
                    if pos >= len(entries):
                        break
                    selected.append(entries[pos])
                    cursors[topic] = pos + 1
                    added_any = True
            if not added_any:
                break

    stats["selected_count"] = len(selected)
    return {
        "learnings_dir": str(learnings_dir),
        "target_repos": list(target_repos),
        "cutoff_date": cutoff_date.isoformat() if cutoff_date else None,
        "stats": stats,
        "topic_counts": topic_counts,
        "kept": kept,
        "selected": selected,
    }


def build_filtered_learnings_index(learnings_result: Dict[str, Any]) -> str:
    cutoff_label = learnings_result.get("cutoff_date") or "none"
    stats = learnings_result["stats"]
    repos_label = ", ".join(learnings_result.get("target_repos") or []) or "*"
    lines: List[str] = [
        "# Filtered Review-Bot Learnings Index (Holdout-Safe)",
        "",
        f"- **Target repo filter:** `{repos_label}`",
        f"- **Chronological cutoff:** strictly before `{cutoff_label}`",
        f"- **Kept:** {stats['kept_count']} / {stats['total_scanned']} scanned "
        f"(excluded: other_repo={stats['excluded_other_repo']}, meta={stats['excluded_meta']}, "
        f"holdout_pr={stats['excluded_holdout_pr']}, post_cutoff={stats['excluded_post_cutoff']}, "
        f"undated={stats['excluded_undated']})",
        "",
        "> **Firewall rule:** Only read learning files listed below. Never read raw files directly from the source learnings folder or its unfiltered `INDEX.md`.",
        "",
    ]
    for entry in learnings_result["kept"]:
        date_label = entry["created_date"] or "undated"
        tags_str = ", ".join(entry["tags"][:8]) if entry["tags"] else "untagged"
        paths_str = f" [paths: {', '.join(entry['path_hints'][:3])}]" if entry["path_hints"] else ""
        lines.append(f"- `{entry['slug']}` ({date_label}) — {tags_str}{paths_str}")
    lines.append("")
    return "\n".join(lines)


def select_representative_review_comments(
    comments: Sequence[Dict[str, Any]],
    max_per_subsystem: int = 15,
) -> List[Dict[str, Any]]:
    """Filter chatter, boost resolved/recurring findings, and stratify across time."""
    filtered: List[Dict[str, Any]] = []
    for c in comments:
        body = " ".join(str(c.get("body") or "").split())
        if len(body) < 20 or CHATTER_RE.match(body):
            continue
        tokens = {t.lower() for t in WORD_TOKEN_RE.findall(body) if len(t) >= 4 and t.lower() not in STOP_TOKENS}
        filtered.append({
            **c,
            "compact": body if len(body) <= 260 else body[:257].rstrip() + "...",
            "_tokens": tokens,
            "_ts": float(c.get("timestamp_epoch") or 0.0),
        })

    if not filtered:
        return []

    # Estimate recurrence across distinct PRs within the subsystem using shared rare tokens
    token_prs: Dict[str, Set[str]] = collections.defaultdict(set)
    for c in filtered:
        cid = str(c.get("id") or "")
        for tok in c["_tokens"]:
            token_prs[tok].add(cid)

    for c in filtered:
        cid = str(c.get("id") or "")
        # Count distinct other PRs sharing >= 2 non-trivial tokens (or max single-token recurrence capped)
        shared_prs: Dict[str, int] = collections.Counter()
        for tok in c["_tokens"]:
            prs = token_prs[tok]
            if 2 <= len(prs) <= max(2, len(filtered)):
                for other_id in prs:
                    if other_id != cid:
                        shared_prs[other_id] += 1
        recurring_peers = sum(1 for _pid, cnt in shared_prs.items() if cnt >= 2)
        c["recurrence_count"] = recurring_peers + 1 if recurring_peers > 0 else 1
        c["_score"] = (
            (3 if c.get("is_resolved") else 0)
            + min(recurring_peers, 5) * 2
            + (1 if len(c["compact"]) >= 60 else 0)
        )

    # Stratify into up to 4 chronological buckets
    timestamps = [c["_ts"] for c in filtered if c["_ts"] > 0]
    if timestamps and len(filtered) > max_per_subsystem:
        t_min, t_max = min(timestamps), max(timestamps)
        span = t_max - t_min
    else:
        t_min, t_max, span = 0.0, 0.0, 0.0

    num_buckets = 4 if span > 0 else 1
    buckets: List[List[Dict[str, Any]]] = [[] for _ in range(num_buckets)]
    for c in filtered:
        if num_buckets == 1 or c["_ts"] <= 0:
            buckets[0].append(c)
        else:
            b_idx = int(((c["_ts"] - t_min) / span) * num_buckets)
            b_idx = max(0, min(num_buckets - 1, b_idx))
            buckets[b_idx].append(c)

    for b in buckets:
        b.sort(key=lambda x: (-int(x["_score"]), -float(x["_ts"]), str(x.get("id") or "")))

    # Round-robin across buckets, covering newest AND oldest ends first
    selected: List[Dict[str, Any]] = []
    if num_buckets == 4:
        bucket_order = [3, 0, 2, 1]
    else:
        bucket_order = list(range(num_buckets - 1, -1, -1))
    cursors = [0] * num_buckets
    while len(selected) < max_per_subsystem:
        added = False
        for bi in bucket_order:
            if len(selected) >= max_per_subsystem:
                break
            pos = cursors[bi]
            if pos < len(buckets[bi]):
                item = dict(buckets[bi][pos])
                item.pop("_tokens", None)
                item.pop("_ts", None)
                item.pop("_score", None)
                selected.append(item)
                cursors[bi] = pos + 1
                added = True
        if not added:
            break

    return selected


def build_train_digest(
    repo: pathlib.Path,
    train_items: Sequence[Dict[str, Any]],
    holdout_count: int,
    cutoff_ts: float,
    source_used: str,
    learnings_result: Optional[Dict[str, Any]] = None,
    max_review_comments_per_subsystem: int = 15,
) -> str:
    hints = detect_tooling_hints(repo)
    existing_harness = sorted(collect_harness_files(repo).keys())

    review_by_subsystem: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    bugfix_files: collections.Counter[str] = collections.Counter()
    bugfix_subsystems: collections.Counter[str] = collections.Counter()
    bugfix_examples: List[Tuple[str, str, List[str]]] = []
    cochange_pairs: collections.Counter[Tuple[str, str]] = collections.Counter()
    revert_titles: List[str] = []

    for item in train_items:
        title = str(item.get("title", "")).strip()
        item_id = str(item.get("id", ""))
        item_ts = float(item.get("timestamp_epoch") or 0.0)
        files = [f for f in item.get("files", []) if not is_harness_path(f)]

        if REVERT_RE.search(title):
            revert_titles.append(f"- `{item_id}`: {title}")

        is_fix = bool(BUG_FIX_RE.search(title)) or bool(BUG_FIX_RE.search(str(item.get("body", ""))))
        if is_fix:
            prod_files = [f for f in files if classify_path(f) == "prod"]
            for f in prod_files:
                bugfix_files[f] += 1
                bugfix_subsystems[subsystem_for_path(f)] += 1
            if len(bugfix_examples) < 25 and prod_files:
                bugfix_examples.append((item_id, title, prod_files[:5]))

        subsystems = sorted({subsystem_for_path(f) for f in files if classify_path(f) == "prod"})
        if len(subsystems) >= 2 and len(subsystems) <= 8:
            for i in range(len(subsystems)):
                for j in range(i + 1, len(subsystems)):
                    cochange_pairs[(subsystems[i], subsystems[j])] += 1

        for rc in item.get("review_comments", []):
            body = str(rc.get("body") or "").strip()
            if len(body) < 15:
                continue
            sub = subsystem_for_path(rc.get("path", "") or "")
            review_by_subsystem[sub].append({
                "id": item_id,
                "path": rc.get("path", "") or "",
                "author": rc.get("author", "") or "",
                "is_resolved": bool(rc.get("is_resolved", False)),
                "timestamp_epoch": item_ts,
                "body": body,
            })

    cutoff_iso = (
        dt.datetime.fromtimestamp(cutoff_ts, tz=dt.timezone.utc).isoformat()
        if cutoff_ts > 0
        else "n/a"
    )

    lines: List[str] = [
        "# Repo Gym Training Digest",
        "",
        f"- **Source:** `{source_used}`",
        f"- **Training items:** {len(train_items)} (strictly older than holdout cutoff `{cutoff_iso}`)",
        f"- **Held-out items excluded:** {holdout_count} (sealed under `holdout.json` — do NOT inspect)",
        "",
        "## 1. Repo Tooling & Existing Harness",
        f"- Detected languages: {', '.join(hints['languages']) or 'unknown'}",
        f"- Test command hints: {', '.join(hints['test_hints']) or 'none detected'}",
        f"- Existing harness files: {', '.join(existing_harness) or 'none'}",
        "",
        "## 2. PR Review Lessons by Subsystem",
    ]

    if review_by_subsystem:
        for sub, comments in sorted(review_by_subsystem.items(), key=lambda kv: -len(kv[1]))[:12]:
            picked = select_representative_review_comments(comments, max_per_subsystem=max_review_comments_per_subsystem)
            if not picked:
                continue
            lines.append(f"\n### `{sub}` ({len(picked)} shown / {len(comments)} total)")
            for c in picked:
                loc = f"`{c['path']}`" if c["path"] else "(general)"
                badges: List[str] = []
                if c.get("recurrence_count", 1) > 1:
                    badges.append(f"[~{c['recurrence_count']} PRs]")
                if c.get("is_resolved"):
                    badges.append("[resolved]")
                badge_str = f" {' '.join(badges)}" if badges else ""
                lines.append(f"- `{c['id']}` {loc}{badge_str}: {c['compact']}")
    else:
        lines.append("- No inline PR review comments found (git-only history or unreviewed PRs).")

    lines.extend(["", "## 3. Bug-Fix & Revert Hotspots"])
    if bugfix_files:
        lines.append("### Most Frequently Fixed Files")
        for fpath, count in bugfix_files.most_common(15):
            lines.append(f"- `{fpath}` ({count} fix(es))")
        lines.append("\n### Recent Bug-Fix Summaries (Train Set)")
        for item_id, title, prod in bugfix_examples[:20]:
            lines.append(f"- `{item_id}`: {title} — files: {', '.join(f'`{p}`' for p in prod)}")
    else:
        lines.append("- No bug-fix commits/PRs identified in training window.")

    if revert_titles:
        lines.append("\n### Reverts")
        lines.extend(revert_titles[:10])

    lines.extend(["", "## 4. Co-Change Clusters (Hidden Cross-File Dependencies)"])
    if cochange_pairs:
        for (a, b), count in cochange_pairs.most_common(15):
            if count >= 1:
                lines.append(f"- `{a}` <-> `{b}` ({count} shared PR(s)/commit(s))")
    else:
        lines.append("- No cross-subsystem co-change clusters detected.")

    if learnings_result is not None:
        lstats = learnings_result["stats"]
        lines.extend([
            "",
            "## 5. Distilled Review-Bot Learnings (Pre-Cutoff, Filtered)",
            f"- **Scanned:** {lstats['total_scanned']} | **Kept:** {lstats['kept_count']} | **Included below:** {lstats['selected_count']} "
            f"(excluded: other_repo={lstats['excluded_other_repo']}, meta={lstats['excluded_meta']}, "
            f"holdout_pr={lstats['excluded_holdout_pr']}, post_cutoff={lstats['excluded_post_cutoff']}, "
            f"undated={lstats['excluded_undated']})",
        ])
        topic_counts = learnings_result.get("topic_counts") or []
        if topic_counts:
            lines.extend([
                "",
                "### Top Recurring Bug Themes",
                "| Topic | Count | Cross-Repo |",
                "| :--- | :---: | :---: |",
            ])
            for topic, count, cross_count in topic_counts[:15]:
                lines.append(f"| `{topic}` | {count} | {cross_count} |")

        selected = learnings_result.get("selected") or []
        if selected:
            lines.extend(["", "### Prioritized Invariants"])
            by_topic: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
            for entry in selected:
                by_topic[entry["primary_topic"]].append(entry)
            for topic, _count, _cross in topic_counts:
                entries = by_topic.get(topic)
                if not entries:
                    continue
                lines.append(f"\n#### `{topic}` ({len(entries)} shown)")
                for entry in entries:
                    badge = " `[cross-repo]`" if entry["is_cross_repo"] else ""
                    date_label = entry["created_date"] or "undated"
                    summary_parts: List[str] = []
                    if entry["what"]:
                        summary_parts.append(entry["what"])
                    if entry["action"]:
                        summary_parts.append(f"**Do instead:** {entry['action']}")
                    hint_str = f" — paths: {', '.join(f'`{p}`' for p in entry['path_hints'][:3])}" if entry["path_hints"] else ""
                    detail = " ".join(summary_parts) if summary_parts else "(see filtered index)"
                    lines.append(f"- `{entry['slug']}` ({date_label}){badge}: {detail}{hint_str}")
        else:
            lines.append("- No pre-cutoff coding learnings matched the target repo filter.")

    lines.append("")
    return "\n".join(lines)


def cmd_mine(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    holdout_dir = state_dir / "holdout"
    holdout_dir.mkdir(parents=True, exist_ok=True)

    since_date: Optional[str] = getattr(args, "since", None)
    if not since_date and getattr(args, "days", None):
        days = max(1, int(args.days))
        since_date = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=days)).isoformat()

    source_req = args.source
    source_used = "git"
    items: List[Dict[str, Any]] = []

    if source_req in ("auto", "github"):
        gh_repo = parse_github_repo(git_remote_url(repo))
        gh_ok = (
            gh_repo is not None
            and run_cmd(["gh", "--version"]).returncode == 0
            and run_cmd(["gh", "auth", "status"]).returncode == 0
        )
        if gh_ok and gh_repo is not None:
            try:
                items = _mine_github_prs(repo, gh_repo[0], gh_repo[1], limit=args.limit, since_date=since_date)
                source_used = "github"
            except RepoGymError as exc:
                if source_req == "github":
                    raise
                sys.stderr.write(f"warning: GitHub PR mining failed ({exc}); falling back to git log.\n")
        elif source_req == "github":
            raise RepoGymError("GitHub source requested, but gh CLI auth or GitHub remote is unavailable.", code="GH_UNAVAILABLE")

    if not items:
        items = _mine_git_commits(repo, limit=args.limit, since_date=since_date)
        source_used = "git"

    include_e2e = bool(getattr(args, "include_e2e", False))
    holdout_raw, train_items, cutoff_ts = select_holdout_and_train(
        items,
        holdout_count=args.holdout_count,
        max_files=args.max_files,
        max_diff_lines=args.max_diff_lines,
        include_e2e=include_e2e,
    )

    # Clear old holdout patches before writing new ones
    for old_patch in holdout_dir.glob("*.test.patch"):
        old_patch.unlink()

    max_prompt_chars = max(200, int(getattr(args, "max_prompt_chars", 3000) or 3000))
    state_warn = state_dir_claude_warning(repo, state_dir)
    if state_warn and not args.json:
        sys.stderr.write(f"warning: {state_warn}\n")

    sealed_tasks: List[Dict[str, Any]] = []
    truncated_ticket_prompts = 0
    for item in holdout_raw:
        item_id = str(item["id"])
        base = item["base_commit"]
        head = item["head_commit"]
        files = item.get("files", [])
        prod_files = [f for f in files if classify_path(f) == "prod"]
        test_files = [f for f in files if classify_path(f) == "test"]
        if not include_e2e:
            test_files = [f for f in test_files if not is_e2e_test_path(f)]
        if not test_files:
            continue

        diff_proc = run_cmd(["git", "diff", base, head, "--", *test_files], cwd=repo)
        patch_text = diff_proc.stdout
        if not patch_text.strip():
            continue
        patch_path = holdout_dir / f"{item_id}.test.patch"
        patch_path.write_text(patch_text, encoding="utf-8")
        patch_sha = sha256_text(patch_text)

        prod_diff_proc = run_cmd(["git", "diff", base, head, "--", *prod_files], cwd=repo)
        leak_text = extract_added_diff_lines(patch_text) + "\n" + extract_added_diff_lines(prod_diff_proc.stdout)
        leak_ngrams = sorted(extract_word_ngrams(leak_text, n=5))[:200]

        exist_at_base = {tf: git_file_exists_at(repo, base, tf) for tf in test_files}
        pr_prompt = sanitize_prompt(item.get("title", ""), item.get("body", ""), style="pr", max_body_chars=max_prompt_chars)
        ticket_prompt = sanitize_prompt(item.get("title", ""), item.get("body", ""), style="ticket", max_body_chars=max_prompt_chars)
        ticket_truncated = "\n...(truncated)" in ticket_prompt
        if ticket_truncated:
            truncated_ticket_prompts += 1
        base_prod_chunks: List[str] = []
        for pf in prod_files[:10]:
            bp = run_cmd(["git", "show", f"{base}:{pf}"], cwd=repo)
            if bp.returncode == 0 and bp.stdout:
                base_prod_chunks.append(bp.stdout[:20000])
        underspec = detect_unmentioned_test_literals(patch_text, pr_prompt, "\n".join(base_prod_chunks))

        sealed_tasks.append({
            "id": item_id,
            "pr_number": item.get("pr_number"),
            "title": item.get("title", ""),
            "timestamp": item.get("timestamp", ""),
            "base_commit": base,
            "head_commit": head,
            "prompt": pr_prompt,
            "ticket_prompt": ticket_prompt,
            "ticket_prompt_truncated": ticket_truncated,
            "underspecified_literals": underspec,
            "prod_files": prod_files,
            "test_files": test_files,
            "test_files_exist_at_base": exist_at_base,
            "test_patch_path": str(patch_path),
            "test_patch_sha256": patch_sha,
            "leak_ngrams": leak_ngrams,
        })

    holdout_manifest = {
        "version": VERSION,
        "repo": str(repo),
        "source": source_used,
        "cutoff_ts": cutoff_ts,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_mined": len(items),
        "train_count": len(train_items),
        "holdout_count": len(sealed_tasks),
        "truncated_ticket_prompts": truncated_ticket_prompts,
        "tasks": sealed_tasks,
    }
    write_json(state_dir / "holdout.json", holdout_manifest)

    learnings_result: Optional[Dict[str, Any]] = None
    filtered_index_path: Optional[pathlib.Path] = None
    if getattr(args, "learnings_dir", None):
        learnings_path = pathlib.Path(args.learnings_dir).expanduser().resolve()
        if getattr(args, "learnings_repo", None):
            target_repos = [r.strip() for r in str(args.learnings_repo).split(",") if r.strip()]
        else:
            gh_info = parse_github_repo(git_remote_url(repo))
            target_repos = [gh_info[1]] if gh_info else [repo.name]
        holdout_pr_numbers = {
            int(t["pr_number"]) for t in sealed_tasks if t.get("pr_number") is not None
        }
        learnings_result = mine_learnings_dir(
            learnings_dir=learnings_path,
            target_repos=target_repos,
            cutoff_ts=cutoff_ts,
            holdout_pr_numbers=holdout_pr_numbers,
            include_meta=bool(getattr(args, "include_meta_learnings", False)),
            allow_undated=bool(getattr(args, "allow_undated_learnings", False)),
            max_learnings=int(getattr(args, "max_learnings", 60)),
        )
        filtered_index_path = state_dir / "filtered_learnings_index.md"
        filtered_index_path.write_text(build_filtered_learnings_index(learnings_result), encoding="utf-8")

    # Export all strictly pre-cutoff review comments for subagent sampling
    comments_jsonl_path = state_dir / "train_review_comments.jsonl"
    review_comment_count = 0
    with comments_jsonl_path.open("w", encoding="utf-8") as fh:
        for item in train_items:
            item_id = str(item.get("id", ""))
            item_ts = str(item.get("timestamp", ""))
            for rc in item.get("review_comments", []):
                body = str(rc.get("body") or "").strip()
                if not body:
                    continue
                row = {
                    "id": item_id,
                    "timestamp": item_ts,
                    "subsystem": subsystem_for_path(rc.get("path", "") or ""),
                    "path": rc.get("path", "") or "",
                    "author": rc.get("author", "") or "",
                    "is_resolved": bool(rc.get("is_resolved", False)),
                    "body": body,
                }
                fh.write(json.dumps(row) + "\n")
                review_comment_count += 1

    digest_md = build_train_digest(
        repo,
        train_items,
        len(sealed_tasks),
        cutoff_ts,
        source_used,
        learnings_result=learnings_result,
        max_review_comments_per_subsystem=int(getattr(args, "max_review_comments", 15)),
    )
    digest_path = state_dir / "train_digest.md"
    digest_path.write_text(digest_md, encoding="utf-8")

    train_graph = build_train_graph(train_items)
    train_graph_path = state_dir / "train_graph.json"
    write_json(train_graph_path, train_graph)

    summary: Dict[str, Any] = {
        "source": source_used,
        "state_dir": str(state_dir),
        "train_digest_path": str(digest_path),
        "train_graph_path": str(train_graph_path),
        "train_review_comments_path": str(comments_jsonl_path),
        "train_review_comment_count": review_comment_count,
        "holdout_manifest_path": str(state_dir / "holdout.json"),
        "total_mined": len(items),
        "train_count": len(train_items),
        "holdout_count": len(sealed_tasks),
        "truncated_ticket_prompts": truncated_ticket_prompts,
        "cutoff_ts": cutoff_ts,
        "warnings": [state_warn] if state_warn else [],
    }
    if learnings_result is not None and filtered_index_path is not None:
        summary["learnings_stats"] = learnings_result["stats"]
        summary["filtered_learnings_index_path"] = str(filtered_index_path)

    if args.json:
        print(json.dumps(summary, indent=2))
    elif args.markdown:
        print(f"### repo-gym mine ({source_used})")
        print(f"- Total mined: **{len(items)}**")
        print(f"- Training set: **{len(train_items)}** -> `{digest_path}`")
        print(f"- Sealed holdout set: **{len(sealed_tasks)}** (do NOT open `holdout/` or inspect holdout diffs)")
        if learnings_result is not None and filtered_index_path is not None:
            ls = learnings_result["stats"]
            print(
                f"- Learnings ingested: **{ls['kept_count']}** kept / {ls['total_scanned']} scanned "
                f"({ls['selected_count']} summarized in digest) -> `{filtered_index_path}`"
            )
    else:
        print(f"Mined {len(items)} item(s) via {source_used}: {len(train_items)} train, {len(sealed_tasks)} sealed holdout.")
        print(f"Training digest: {digest_path}")
        if learnings_result is not None and filtered_index_path is not None:
            ls = learnings_result["stats"]
            print(f"Learnings: {ls['kept_count']} kept / {ls['total_scanned']} scanned -> {filtered_index_path}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: audit-harness
# ---------------------------------------------------------------------------

def _added_lines_diff(old_text: str, new_text: str) -> str:
    """Return only added lines comparing snapshot text to candidate text."""
    diff = difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), n=0)
    added: List[str] = []
    for line in diff:
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return "\n".join(added)


# ---------------------------------------------------------------------------
# Symbol/Path Freshness & Spatio-Temporal Navigation Graph
# ---------------------------------------------------------------------------

_PY_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\b")
_PY_CLS_RE = re.compile(r"^\s*class\s+([A-Za-z_]\w*)\b")
_JS_FN_RE = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$]\w*)\b")
_JS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?(?:class|interface|type)\s+([A-Za-z_$]\w*)\b")
_JS_VAR_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*=")
_EX_MOD_RE = re.compile(r"^\s*(?:defmodule|defprotocol)\s+([A-Za-z0-9_.]+)\b")
_EX_DEF_RE = re.compile(r"^\s*def(?:p|macro|macrop|guard|guardp|delegate)?\s+([a-z_][A-Za-z0-9_]*[!?]?)(?=$|\s|\(|/|,)")
_JS_METHOD_RE = re.compile(r"^\s*(?:(?:public|private|protected|static|async|readonly|override)\s+)*([A-Za-z_$]\w*)\s*(?:<[^>{}()]*>)?\s*\(")
_JS_METHOD_SKIP = frozenset({"if", "for", "while", "switch", "catch", "return", "constructor", "super", "function", "typeof", "delete", "throw", "await"})
_GO_FN_RE = re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\b")
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\b")
_RS_FN_RE = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\b")
_RS_TYPE_RE = re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)\b")
_RB_DEF_RE = re.compile(r"^\s*(?:def|class|module)\s+(?:self\.)?([A-Za-z_]\w*[!?]?)(?=$|\s|\(|;)")

_INLINE_CODE_RE = re.compile(r"`([^`\n]{2,180})`")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
_CALL_REF_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*[!?]?)\s*\(")
_ARITY_REF_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*[!?]?)/(\d+)$")
_DOTTED_MOD_REF_RE = re.compile(r"^([A-Z][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*[!?]?)+)$")


def build_head_symbol_index(
    repo: pathlib.Path,
    tracked: Sequence[str],
    max_files: Optional[int] = None,
) -> Dict[str, Any]:
    """Index defined symbols and modules from tracked source files at HEAD."""
    symbols: Set[str] = set()
    modules: Set[str] = set()
    by_file: Dict[str, Set[str]] = {}
    scanned = 0
    truncated = False
    for rel in tracked:
        if max_files is not None and scanned >= max_files:
            truncated = True
            break
        ext = pathlib.Path(rel).suffix.lower()
        if ext not in SOURCE_CODE_EXTS:
            continue
        p = repo / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        file_syms: Set[str] = set()
        current_ex_mod = ""
        for line in text.splitlines():
            if ext == ".py":
                m = _PY_DEF_RE.match(line) or _PY_CLS_RE.match(line)
                if m:
                    name = m.group(1)
                    file_syms.add(name)
                    if _PY_CLS_RE.match(line):
                        modules.add(name)
            elif ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
                m = _JS_FN_RE.match(line) or _JS_TYPE_RE.match(line) or _JS_VAR_RE.match(line)
                if m:
                    name = m.group(1)
                    file_syms.add(name)
                    if _JS_TYPE_RE.match(line):
                        modules.add(name)
                else:
                    mm_js = _JS_METHOD_RE.match(line)
                    if mm_js and mm_js.group(1) not in _JS_METHOD_SKIP:
                        file_syms.add(mm_js.group(1))
            elif ext in (".ex", ".exs"):
                mm = _EX_MOD_RE.match(line)
                if mm:
                    current_ex_mod = mm.group(1)
                    modules.add(current_ex_mod)
                    file_syms.add(current_ex_mod)
                    short = current_ex_mod.split(".")[-1]
                    modules.add(short)
                    file_syms.add(short)
                    continue
                md = _EX_DEF_RE.match(line)
                if md:
                    fname = md.group(1)
                    file_syms.add(fname)
                    if current_ex_mod:
                        file_syms.add(f"{current_ex_mod}.{fname}")
                        file_syms.add(f"{current_ex_mod.split('.')[-1]}.{fname}")
            elif ext == ".go":
                m = _GO_FN_RE.match(line) or _GO_TYPE_RE.match(line)
                if m:
                    file_syms.add(m.group(1))
                    if _GO_TYPE_RE.match(line):
                        modules.add(m.group(1))
            elif ext == ".rs":
                m = _RS_FN_RE.match(line) or _RS_TYPE_RE.match(line)
                if m:
                    file_syms.add(m.group(1))
                    if _RS_TYPE_RE.match(line):
                        modules.add(m.group(1))
            elif ext == ".rb":
                m = _RB_DEF_RE.match(line)
                if m:
                    file_syms.add(m.group(1))
        if file_syms:
            by_file[rel] = file_syms
            symbols.update(file_syms)
    return {"symbols": symbols, "modules": modules, "by_file": by_file, "truncated": truncated}


def extract_harness_code_refs(markdown_text: str) -> Tuple[List[str], List[str]]:
    """Extract inline-backticked repo paths and callable/qualified symbol refs."""
    cleaned = FENCED_BLOCK_RE.sub("", markdown_text)
    path_refs: List[str] = []
    sym_refs: List[str] = []
    seen_p: Set[str] = set()
    seen_s: Set[str] = set()

    for m in _INLINE_CODE_RE.finditer(cleaned):
        raw = m.group(1).strip()
        if not raw or "://" in raw or " " in raw:
            continue
        if raw.startswith(("/", ".claude/", ".git/", "~")):
            continue
        # 1. Path ref check
        cand_path = _LINE_SUFFIX_RE.sub("", raw)
        if "/" in cand_path and not any(ch in cand_path for ch in ("*", "?", "{", "}", "(", ")", "<", ">")):
            ext = pathlib.Path(cand_path).suffix.lower()
            if ext in SOURCE_CODE_EXTS:
                if cand_path not in seen_p:
                    seen_p.add(cand_path)
                    path_refs.append(cand_path)
                continue
        # 2. Symbol ref checks (call syntax, Elixir arity, PascalCase dotted module/fn)
        sym: Optional[str] = None
        mc = _CALL_REF_RE.match(raw)
        ma = _ARITY_REF_RE.match(raw)
        md = _DOTTED_MOD_REF_RE.match(raw)
        if ma:
            sym = ma.group(1)
        elif mc:
            sym = mc.group(1)
        elif md:
            ext = pathlib.Path(md.group(1)).suffix.lower()
            if ext not in SOURCE_CODE_EXTS and ext not in DOC_OR_CONFIG_EXTS:
                sym = md.group(1)
        if not sym:
            continue
        root_tok = sym.split(".")[0]
        full_prefix = ".".join(sym.split(".")[:2]) if "." in sym else ""
        if sym in IGNORED_SYMBOL_NAMES or root_tok in IGNORED_SYMBOL_NAMES or (full_prefix and full_prefix in IGNORED_SYMBOL_NAMES):
            continue
        if sym.startswith(("test_", "_")) or len(sym) < 3:
            continue
        if sym not in seen_s:
            seen_s.add(sym)
            sym_refs.append(sym)
    return path_refs, sym_refs


def build_train_graph(train_items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Build holdout-safe file hotspot and co-change graph from training items."""
    file_bugfixes: collections.Counter[str] = collections.Counter()
    file_reverts: collections.Counter[str] = collections.Counter()
    file_touches: collections.Counter[str] = collections.Counter()
    cochange_raw: Dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    train_prs: List[Dict[str, Any]] = []

    for item in train_items:
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "")
        item_id = str(item.get("id") or "")
        prod_files = sorted({
            f for f in (item.get("files") or [])
            if not is_harness_path(f) and classify_path(f) == "prod"
        })
        if not prod_files:
            continue
        is_fix = bool(BUG_FIX_RE.search(title)) or bool(BUG_FIX_RE.search(body))
        is_rev = bool(REVERT_RE.search(title))
        for f in prod_files:
            file_touches[f] += 1
            if is_fix:
                file_bugfixes[f] += 1
            if is_rev:
                file_reverts[f] += 1
        if 2 <= len(prod_files) <= 12:
            for i in range(len(prod_files)):
                for j in range(i + 1, len(prod_files)):
                    a, b = prod_files[i], prod_files[j]
                    cochange_raw[a][b] += 1
                    cochange_raw[b][a] += 1
        if len(train_prs) < 500:
            train_prs.append({
                "id": item_id,
                "title": title[:160],
                "files": prod_files[:10],
                "is_fix": is_fix,
            })

    cochange: Dict[str, Dict[str, int]] = {}
    for f, ctr in cochange_raw.items():
        cochange[f] = dict(ctr.most_common(15))

    return {
        "version": VERSION,
        "file_bugfixes": dict(file_bugfixes),
        "file_reverts": dict(file_reverts),
        "file_touches": dict(file_touches),
        "cochange": cochange,
        "train_prs": train_prs,
    }


def audit_harness(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    max_claude_md_lines: int = 150,
    check_symbols: bool = True,
    strict_symbols: bool = False,
    check_all: bool = False,
    check_hooks: bool = True,
) -> Dict[str, Any]:
    files = collect_harness_files(repo)
    backup_files = _load_backup_harness(state_dir)
    tracked = git_tracked_files(repo)
    findings: List[Dict[str, str]] = []
    unchanged_files: List[str] = []

    def add(severity: str, code: str, path: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "path": path, "message": message})

    for rel, raw in files.items():
        if rel in backup_files and backup_files[rel] == raw:
            unchanged_files.append(rel)

    # 0. Warn on state_dir under ~/.claude or <repo>/.claude
    state_warn = state_dir_claude_warning(repo, state_dir)
    if state_warn:
        add("WARN", "STATE_DIR_UNDER_CLAUDE", str(state_dir), state_warn)

    # 0b. Warn on gitignored harness paths
    for ignored_rel in check_gitignored_harness_paths(repo):
        add(
            "WARN",
            "HARNESS_GITIGNORED",
            ignored_rel,
            f"`{ignored_rel}` matches .gitignore; commit or unignore it if you want teammates/CI to receive harness updates.",
        )

    # 1. CLAUDE.md / AGENTS.md bloat check (skip unchanged snapshot files)
    for root_name in ROOT_HARNESS_FILES:
        if root_name not in files or root_name in unchanged_files:
            continue
        text = files[root_name].decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        if line_count > max_claude_md_lines:
            add("ERROR", "CLAUDE_MD_BLOAT", root_name, f"{root_name} has {line_count} lines (max {max_claude_md_lines}). Move subsystem details to .claude/rules/.")
        elif line_count > 120:
            add("WARN", "CLAUDE_MD_BLOAT", root_name, f"{root_name} has {line_count} lines (>120 warning threshold). Consider trimming.")
        tree_lines = sum(1 for ln in text.splitlines() if TREE_LINE_RE.search(ln))
        if tree_lines > 15:
            add("ERROR", "CLAUDE_MD_BLOAT", root_name, f"{root_name} contains {tree_lines} directory-tree dump lines (>15). Keep only non-obvious architecture notes.")

    # 2. Rule frontmatter & dead glob check
    for rel, raw in files.items():
        if rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md"):
            if rel in unchanged_files:
                continue
            text = raw.decode("utf-8", errors="replace")
            fm, _body, err = parse_simple_frontmatter(text)
            if err:
                add("ERROR", "RULE_FRONTMATTER", rel, err)
                continue
            if fm and "paths" in fm:
                paths_val = fm["paths"]
                if isinstance(paths_val, str):
                    patterns = [paths_val]
                elif isinstance(paths_val, list):
                    patterns = [str(p) for p in paths_val]
                else:
                    patterns = []
                if not patterns:
                    add("ERROR", "RULE_FRONTMATTER", rel, "Frontmatter declares empty 'paths:' list.")
                elif tracked and not any(glob_matches_any(p, tracked) for p in patterns):
                    add("ERROR", "RULE_FRONTMATTER", rel, f"No tracked files match paths: {patterns} (dead rule).")

    # 3. Skill frontmatter check
    for rel, raw in files.items():
        if rel.startswith(HARNESS_SKILL_GLOB + "/") and rel.endswith("/SKILL.md"):
            if rel in unchanged_files:
                continue
            text = raw.decode("utf-8", errors="replace")
            fm, _body, err = parse_simple_frontmatter(text)
            if err:
                add("ERROR", "SKILL_FRONTMATTER", rel, err)
                continue
            if not fm:
                add("ERROR", "SKILL_FRONTMATTER", rel, "SKILL.md is missing YAML frontmatter.")
                continue
            if not str(fm.get("name", "")).strip():
                add("ERROR", "SKILL_FRONTMATTER", rel, "SKILL.md frontmatter missing 'name'.")
            if not str(fm.get("description", "")).strip():
                add("ERROR", "SKILL_FRONTMATTER", rel, "SKILL.md frontmatter missing 'description'.")

    # 4. Holdout leakage check (diff-aware against snapshot: only scan new/changed text)
    holdout_path = state_dir / "holdout.json"
    if holdout_path.is_file():
        holdout = read_json(holdout_path)
        for task in holdout.get("tasks", []):
            task_id = str(task.get("id", ""))
            pr_num = task.get("pr_number")
            head_sha = str(task.get("head_commit", "")).lower()
            base_sha = str(task.get("base_commit", "")).lower()
            holdout_ngrams = set(task.get("leak_ngrams") or [])

            for rel, raw in files.items():
                if rel in unchanged_files:
                    continue
                new_text = raw.decode("utf-8", errors="replace")
                if rel in backup_files:
                    old_text = backup_files[rel].decode("utf-8", errors="replace")
                    scan_text = _added_lines_diff(old_text, new_text)
                else:
                    scan_text = new_text
                if not scan_text.strip():
                    continue
                if pr_num is not None:
                    pr_pat = re.compile(rf"(?:#{pr_num}\b|\bPR\s+{pr_num}\b)", re.IGNORECASE)
                    if pr_pat.search(scan_text):
                        add("ERROR", "HOLDOUT_LEAKAGE", rel, f"References holdout PR #{pr_num} ({task_id}).")
                for sha_label, sha_val in (("head", head_sha), ("base", base_sha)):
                    if len(sha_val) >= 7:
                        prefix = sha_val[:7]
                        if re.search(rf"\b{re.escape(prefix)}[0-9a-f]*\b", scan_text, re.IGNORECASE):
                            add("ERROR", "HOLDOUT_LEAKAGE", rel, f"References holdout {sha_label} commit SHA {prefix} ({task_id}).")
                if holdout_ngrams:
                    harness_ngrams = extract_word_ngrams(scan_text, n=5)
                    overlap = sorted(harness_ngrams & holdout_ngrams)
                    if overlap:
                        add("ERROR", "HOLDOUT_LEAKAGE", rel, f"5-gram overlap with holdout task {task_id}: '{overlap[0]}'.")

    # 5. Automated path & symbol freshness check against HEAD
    if check_symbols and tracked:
        sym_index = build_head_symbol_index(repo, tracked)
        all_syms: Set[str] = sym_index["symbols"]
        all_mods: Set[str] = sym_index["modules"]
        all_syms_list: List[str] = sorted(all_syms)
        tracked_set = set(tracked)
        stale_sev = "WARN" if sym_index.get("truncated") else ("ERROR" if strict_symbols else "WARN")
        if sym_index.get("truncated"):
            add("WARN", "SYMBOL_INDEX_TRUNCATED", ".", "Symbol index hit file limit; downgrading stale symbol refs to WARN.")
        for rel, raw in files.items():
            if not check_all and rel in unchanged_files:
                continue
            if not rel.endswith(".md"):
                continue
            new_text = raw.decode("utf-8", errors="replace")
            if not check_all and rel in backup_files:
                old_text = backup_files[rel].decode("utf-8", errors="replace")
                scan_text = _added_lines_diff(old_text, new_text)
            else:
                scan_text = new_text
            if not scan_text.strip():
                continue
            path_refs, sym_refs = extract_harness_code_refs(scan_text)
            for pref in path_refs:
                if not path_exists_in_repo(pref, repo, tracked, tracked_set):
                    add(
                        stale_sev,
                        "STALE_PATH_REF",
                        rel,
                        f"Referenced path `{pref}` does not exist at HEAD.",
                    )
            for sref in sym_refs:
                bare = sref.split(".")[-1]
                mod_prefix = sref.split(".")[0]
                if sref in all_syms or sref in all_mods:
                    continue
                if "." in sref and (bare in all_syms or mod_prefix in all_mods):
                    if bare in all_syms and mod_prefix in all_mods:
                        continue
                suggestions = difflib.get_close_matches(bare, all_syms_list, n=1, cutoff=0.75)
                hint = f" Did you mean `{suggestions[0]}`?" if suggestions else ""
                add(
                    stale_sev,
                    "STALE_SYMBOL_REF",
                    rel,
                    f"Referenced symbol `{sref}` was not found in tracked source files.{hint}",
                )

    # 6. Compiled checks self-test & hook latency audit
    if check_hooks:
        pat_rel = f"{HARNESS_CHECKS_GLOB}/patterns.json"
        if pat_rel in files:
            try:
                pdoc = json.loads(files[pat_rel].decode("utf-8", errors="replace"))
                rules_list = pdoc.get("rules") if isinstance(pdoc, dict) else []
                if not isinstance(rules_list, list):
                    add("ERROR", "CHECK_SELF_TEST_FAILED", pat_rel, "'rules' must be a JSON array.")
                else:
                    for rule in rules_list:
                        if not isinstance(rule, dict):
                            add("ERROR", "CHECK_SELF_TEST_FAILED", pat_rel, "Rule entry must be a JSON object.")
                            continue
                        vr = repo_gym_compiler.verify_compiled_rule(
                            rule,
                            repo=repo,
                            tracked_files=tracked,
                            glob_match_fn=glob_matches_any,
                            glob_single_fn=glob_match_single,
                            allow_existing_hits=True,
                        )
                        if vr["status"] == "SELF_TEST_FAILED":
                            add(
                                "ERROR",
                                "CHECK_SELF_TEST_FAILED",
                                pat_rel,
                                f"Rule `{vr['id']}` failed self-test: {'; '.join(vr['errors'])}",
                            )
                        elif vr["status"] == "SKIPPED_ENGINE_MISSING":
                            add(
                                "WARN",
                                "CHECK_ENGINE_MISSING",
                                pat_rel,
                                f"Rule `{vr['id']}` skipped: {'; '.join(vr['errors'])}",
                            )
            except ValueError as exc:
                add("ERROR", "CHECK_SELF_TEST_FAILED", pat_rel, f"Invalid JSON: {exc}")

        if HARNESS_SETTINGS_FILE in files:
            s_raw = files[HARNESS_SETTINGS_FILE].decode("utf-8", errors="replace")
            if "repo_gym_hook.py" in s_raw:
                hook_rel = f"{HARNESS_HOOKS_GLOB}/repo_gym_hook.py"
                hook_path = repo / hook_rel
                if not hook_path.is_file():
                    add("ERROR", "HOOK_MISSING", HARNESS_SETTINGS_FILE, f"References `{hook_rel}` but file does not exist.")
                else:
                    st_cmd = [sys.executable, str(hook_path), "self-test", "--repo", str(repo)]
                    sample_prod = next((f for f in tracked if classify_path(f) == "prod"), None)
                    if sample_prod:
                        st_cmd.extend(["--sample-file", sample_prod])
                    try:
                        h_proc = run_cmd(st_cmd, cwd=repo, timeout=15)
                        if h_proc.returncode != 0:
                            add("ERROR", "CHECK_SELF_TEST_FAILED", hook_rel, f"Hook self-test failed: {(h_proc.stderr or h_proc.stdout).strip()[:240]}")
                        elif h_proc.stdout.strip():
                            h_res = json.loads(h_proc.stdout)
                            pm_ms = float(h_res.get("post_edit_ms") or 0.0)
                            if pm_ms > 2000.0:
                                add("WARN", "HOOK_TOO_SLOW", hook_rel, f"PostToolUse hook took {pm_ms:.0f}ms (>2000ms budget).")
                    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
                        add("WARN", "HOOK_SELF_TEST_ERROR", hook_rel, f"Could not run hook self-test: {exc}")

    errors = [f for f in findings if f["severity"] == "ERROR"]
    warnings = [f for f in findings if f["severity"] == "WARN"]
    fingerprint = compute_harness_fingerprint(files)
    result = {
        "repo": str(repo),
        "harness_files": sorted(files.keys()),
        "unchanged_files": sorted(unchanged_files),
        "harness_fingerprint": fingerprint,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "passed": len(errors) == 0,
        "findings": findings,
    }
    write_json(state_dir / "audit.json", result)
    return result


def cmd_audit_harness(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    result = audit_harness(
        repo,
        state_dir,
        max_claude_md_lines=args.max_claude_md_lines,
        check_symbols=bool(args.check_symbols),
        strict_symbols=bool(args.strict_symbols),
        check_all=bool(args.check_all),
        check_hooks=bool(args.check_hooks),
    )

    if args.json:
        print(json.dumps(result, indent=2))
    elif args.markdown:
        status = "PASS" if result["passed"] else "FAIL"
        print(f"### repo-gym audit-harness: {status}")
        print(f"- Harness files: {len(result['harness_files'])} | Fingerprint: `{result['harness_fingerprint'][:12]}`")
        for f in result["findings"]:
            print(f"- **[{f['severity']}:{f['code']}]** `{f['path']}` — {f['message']}")
    else:
        status = "PASS" if result["passed"] else "FAIL"
        print(f"audit-harness: {status} ({result['error_count']} error(s), {result['warning_count']} warning(s))")
        for f in result["findings"]:
            print(f"  [{f['severity']}:{f['code']}] {f['path']}: {f['message']}")

    if args.strict and not result["passed"]:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Subcommand: eval
# ---------------------------------------------------------------------------

def _load_backup_harness(state_dir: pathlib.Path) -> Dict[str, bytes]:
    manifest_path = state_dir / "backup" / "manifest.json"
    if not manifest_path.is_file():
        return {}
    manifest = read_json(manifest_path)
    files_dir = state_dir / "backup" / "files"
    out: Dict[str, bytes] = {}
    for entry in manifest.get("files", []):
        rel = entry["path"]
        src = files_dir / rel
        if src.is_file():
            out[rel] = src.read_bytes()
    return dict(sorted(out.items()))


def _clear_harness_from_worktree(worktree: pathlib.Path) -> None:
    for exact_rel in HARNESS_EXACT_FILES:
        exact_file = worktree / exact_rel
        if exact_file.is_file():
            exact_file.unlink()
    for sub in HARNESS_DIRS:
        d = worktree / sub
        if d.is_dir():
            shutil.rmtree(d)


def _overlay_harness(worktree: pathlib.Path, files: Dict[str, bytes]) -> Set[str]:
    _clear_harness_from_worktree(worktree)
    written: Set[str] = set()
    for rel, raw in files.items():
        dst = worktree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        norm_rel = rel.replace("\\", "/")
        if norm_rel.startswith(HARNESS_HOOKS_GLOB + "/") and norm_rel.endswith((".py", ".sh")):
            try:
                dst.chmod(dst.stat().st_mode | 0o111)
            except OSError:
                pass
        written.add(norm_rel)
    return written


def _create_sandbox(repo: pathlib.Path, sandbox_path: pathlib.Path, rev: str, isolation: str = "archive") -> None:
    if sandbox_path.exists():
        run_cmd(["git", "worktree", "remove", "--force", str(sandbox_path)], cwd=repo)
        if sandbox_path.exists():
            shutil.rmtree(sandbox_path, ignore_errors=True)
    sandbox_path.parent.mkdir(parents=True, exist_ok=True)

    if isolation == "worktree":
        with _GIT_WORKTREE_LOCK:
            run_cmd(["git", "worktree", "add", "--detach", str(sandbox_path), rev], cwd=repo, check=True)
        return

    # Archive isolation: extract snapshot with zero future commits in .git
    sandbox_path.mkdir(parents=True, exist_ok=True)
    arch_proc = subprocess.run(
        ["git", "archive", "--format=tar", rev],
        cwd=str(repo),
        capture_output=True,
    )
    if arch_proc.returncode != 0:
        raise RepoGymError(
            f"git archive failed for {rev}: {arch_proc.stderr.decode('utf-8', errors='replace').strip()}",
            code="ARCHIVE_FAILED",
        )
    with tarfile.open(fileobj=io.BytesIO(arch_proc.stdout), mode="r:") as tf:
        tf.extractall(path=str(sandbox_path))

    # Initialize a clean single-commit repo so git status/diff/checkout work without future history
    run_cmd(["git", "init", "-b", "base"], cwd=sandbox_path, check=True)
    run_cmd(["git", "config", "user.name", "repo-gym"], cwd=sandbox_path, check=True)
    run_cmd(["git", "config", "user.email", "repo-gym@local"], cwd=sandbox_path, check=True)
    run_cmd(["git", "add", "-A"], cwd=sandbox_path, check=True)
    run_cmd(["git", "commit", "-q", "-m", "base snapshot"], cwd=sandbox_path, check=True)


def _remove_sandbox(repo: pathlib.Path, sandbox_path: pathlib.Path, isolation: str = "archive") -> None:
    if isolation == "worktree":
        with _GIT_WORKTREE_LOCK:
            run_cmd(["git", "worktree", "remove", "--force", str(sandbox_path)], cwd=repo)
            if sandbox_path.exists():
                shutil.rmtree(sandbox_path, ignore_errors=True)
            run_cmd(["git", "worktree", "prune"], cwd=repo)
    else:
        if sandbox_path.exists():
            shutil.rmtree(sandbox_path, ignore_errors=True)


def _run_teardown(
    teardown_cmd: Optional[str],
    sandbox_path: pathlib.Path,
    timeout: int,
    task_label: str = "",
    arm_name: str = "",
    trial_idx: int = 0,
    worker_id: int = 1,
) -> None:
    if not teardown_cmd or not sandbox_path.exists():
        return
    env = dict(os.environ)
    env["REPO_GYM_SANDBOX_DIR"] = str(sandbox_path)
    env["REPO_GYM_TASK_INDEX"] = task_label
    env["REPO_GYM_ARM"] = arm_name
    env["REPO_GYM_TRIAL"] = str(trial_idx)
    env["REPO_GYM_WORKER_ID"] = str(worker_id)
    try:
        run_shell(teardown_cmd, cwd=sandbox_path, env=env, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"warning: teardown_cmd failed ({task_label}/{arm_name}/t{trial_idx}): {exc}\n")
        sys.stderr.flush()


def _format_test_cmd(template: str, test_files: Sequence[str]) -> str:
    if "{test_files}" not in template:
        return template
    quoted = " ".join(shlex.quote(f) for f in test_files)
    return template.replace("{test_files}", quoted)


def _restore_test_files(sandbox: pathlib.Path, task: Dict[str, Any]) -> None:
    exist_map = task.get("test_files_exist_at_base") or {}
    for tf in task.get("test_files", []):
        existed = exist_map.get(tf)
        if existed is None:
            existed = git_file_exists_at(sandbox, "HEAD", tf)
        target = sandbox / tf
        if existed:
            run_cmd(["git", "checkout", "HEAD", "--", tf], cwd=sandbox)
        else:
            if target.is_file():
                target.unlink()


_RULE_PATH_MENTION_RE = re.compile(r"\.claude/rules/[A-Za-z0-9._/-]+\.md")
_FILE_ACCESS_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"})
_CONFLICT_TERM_RE = re.compile(
    r"\b(?:conflict(?:s|ing|ed)?|contradict(?:s|ing|ed|ion)?|inconsisten(?:t|cy)|"
    r"mismatch(?:es|ed)?|disagree(?:s|d)?|clash(?:es|ing)?|mutually\s+exclusive|"
    r"incompatible|contrary\s+to|outdated\s+rule|stale\s+rule|incorrect\s+rule)\b",
    re.IGNORECASE,
)
_RULE_REF_RE = re.compile(
    r"(?:\.claude/rules/|\bCLAUDE\.md\b|\bAGENTS\.md\b|\brules?\b|\bguidelines?\b|\binstructions?\b|\bharness\b)",
    re.IGNORECASE,
)


def _normalize_repo_rel_path(raw_path: str, wt_path: Optional[pathlib.Path] = None) -> Optional[str]:
    text = str(raw_path or "").strip()
    if not text:
        return None
    norm = text.replace("\\", "/")
    if wt_path is not None:
        try:
            rel = pathlib.Path(text).resolve().relative_to(wt_path.resolve()).as_posix()
            while rel.startswith("./"):
                rel = rel[2:]
            return rel
        except (ValueError, OSError):
            pass
    if os.path.isabs(text):
        return None
    while norm.startswith("./"):
        norm = norm[2:]
    return norm or None


def _strip_dot_slash(path_str: str) -> str:
    norm = path_str.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _detect_loaded_rules(
    harness_files: Dict[str, bytes],
    explicit_rules_loaded: Sequence[str],
    accessed_files: Sequence[str],
    edited_files: Sequence[str],
) -> Dict[str, List[str]]:
    """Determine which .claude/rules/*.md actually loaded (explicit, unconditional, or triggered)."""
    explicit_set = {_strip_dot_slash(p) for p in (explicit_rules_loaded or []) if p}
    touched_files = sorted({_strip_dot_slash(p) for p in list(accessed_files) + list(edited_files) if p})
    explicit_out: List[str] = []
    uncond_out: List[str] = []
    triggered_out: List[str] = []

    for rel, raw in sorted(harness_files.items()):
        if not (rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md")):
            continue
        if rel in explicit_set:
            explicit_out.append(rel)
            continue
        text = raw.decode("utf-8", errors="replace")
        fm, _body, err = parse_simple_frontmatter(text)
        if err:
            continue
        if not fm or "paths" not in fm:
            uncond_out.append(rel)
            continue
        raw_pats = fm["paths"]
        pats = [raw_pats] if isinstance(raw_pats, str) else [str(p) for p in raw_pats]
        if touched_files and any(glob_matches_any(p, touched_files) for p in pats):
            triggered_out.append(rel)

    all_loaded = sorted(set(explicit_out) | set(uncond_out) | set(triggered_out))
    return {
        "rules_loaded": all_loaded,
        "rules_loaded_explicit": sorted(explicit_out),
        "rules_loaded_unconditional": sorted(uncond_out),
        "rules_loaded_triggered": sorted(triggered_out),
    }


def _extract_rule_conflicts(
    texts: Sequence[str],
    harness_files: Optional[Dict[str, bytes]] = None,
) -> List[str]:
    """Surface sentences where the agent reported a conflict/contradiction involving harness rules."""
    rule_stems: Set[str] = set()
    for rel in (harness_files or {}).keys():
        if rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md"):
            stem = pathlib.Path(rel).stem.lower()
            if len(stem) >= 4:
                rule_stems.add(stem)

    found: List[str] = []
    seen: Set[str] = set()
    for block in texts or []:
        if not block:
            continue
        for raw_line in str(block).splitlines():
            for sent in re.split(r"(?<=[.!?])\s+", raw_line.strip()):
                s = " ".join(sent.split())
                if len(s) < 12 or not _CONFLICT_TERM_RE.search(s):
                    continue
                low = s.lower()
                has_ref = bool(_RULE_REF_RE.search(s)) or any(st in low for st in rule_stems)
                if not has_ref:
                    continue
                excerpt = s[:240]
                if excerpt.lower() not in seen:
                    seen.add(excerpt.lower())
                    found.append(excerpt)
                    if len(found) >= 3:
                        return found
    return found


def _parse_agent_output(stdout: str, wt_path: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """Parse Claude CLI stream-json (NDJSON) or single-object JSON output accurately."""
    parsed: Dict[str, Any] = {
        "num_turns": None,
        "reported_num_turns": None,
        "assistant_turns": 0,
        "effective_turns": None,
        "tool_calls": 0,
        "cost_usd": None,
        "duration_ms": None,
        "usage": None,
        "is_error": False,
        "result_text": "",
        "accessed_files": [],
        "explicit_rules_loaded": [],
        "assistant_texts": [],
    }
    text = (stdout or "").strip()
    if not text:
        return parsed

    events: List[Dict[str, Any]] = []
    # First try single JSON object
    try:
        whole = json.loads(text)
        if isinstance(whole, dict):
            events.append(whole)
    except ValueError:
        for line in text.splitlines():
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                events.append(obj)

    if not events:
        parsed["result_text"] = text
        parsed["assistant_texts"] = [text[:8000]]
        parsed["explicit_rules_loaded"] = sorted(set(_RULE_PATH_MENTION_RE.findall(text)))
        return parsed

    result_obj: Optional[Dict[str, Any]] = None
    assistant_turns = 0
    tool_calls = 0
    accessed_files: Set[str] = set()
    explicit_rules: Set[str] = set()
    assistant_texts: List[str] = []

    for ev in events:
        ev_raw = json.dumps(ev)
        for m in _RULE_PATH_MENTION_RE.findall(ev_raw):
            explicit_rules.add(m)
        ev_type = str(ev.get("type") or "").lower()
        if ev_type == "assistant":
            assistant_turns += 1
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            content = msg.get("content") if isinstance(msg.get("content"), list) else ev.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        tool_calls += 1
                        tname = str(block.get("name") or "")
                        t_in = block.get("input") if isinstance(block.get("input"), dict) else {}
                        if tname in _FILE_ACCESS_TOOLS:
                            fp = t_in.get("file_path") or t_in.get("path")
                            rel = _normalize_repo_rel_path(str(fp), wt_path=wt_path) if fp else None
                            if rel and not is_harness_path(rel):
                                accessed_files.add(rel)
                    elif btype == "text":
                        txt = str(block.get("text") or "").strip()
                        if txt:
                            assistant_texts.append(txt[:8000])
        elif ev_type == "result":
            result_obj = ev

    if result_obj is None and len(events) == 1:
        result_obj = events[0]

    reported_turns: Optional[int] = None
    if result_obj is not None:
        raw_turns = result_obj.get("num_turns")
        if isinstance(raw_turns, (int, float)):
            reported_turns = int(raw_turns)
        parsed["cost_usd"] = (
            result_obj.get("total_cost_usd")
            if result_obj.get("total_cost_usd") is not None
            else result_obj.get("cost_usd")
        )
        parsed["duration_ms"] = result_obj.get("duration_ms")
        parsed["usage"] = result_obj.get("usage")
        parsed["is_error"] = bool(result_obj.get("is_error", False))
        res_txt = str(result_obj.get("result") or "")
        parsed["result_text"] = res_txt
        if res_txt.strip():
            assistant_texts.append(res_txt[:8000])

    effective_turns: Optional[int] = None
    if reported_turns is not None or assistant_turns > 0:
        effective_turns = max(reported_turns or 0, assistant_turns)

    parsed["reported_num_turns"] = reported_turns
    parsed["assistant_turns"] = assistant_turns
    parsed["effective_turns"] = effective_turns
    parsed["num_turns"] = effective_turns
    parsed["tool_calls"] = tool_calls
    parsed["accessed_files"] = sorted(accessed_files)
    parsed["explicit_rules_loaded"] = sorted(explicit_rules)
    parsed["assistant_texts"] = assistant_texts
    return parsed


def _verify_holdout_integrity(holdout: Dict[str, Any]) -> None:
    for task in holdout.get("tasks", []):
        patch_path = pathlib.Path(task["test_patch_path"])
        if not patch_path.is_file():
            raise RepoGymError(f"Missing sealed test patch: {patch_path}", code="HOLDOUT_TAMPERED")
        actual = sha256_file(patch_path)
        expected = task.get("test_patch_sha256", "")
        if actual != expected:
            raise RepoGymError(
                f"Sealed test patch SHA-256 mismatch for {task['id']}: expected {expected[:12]}, got {actual[:12]}.",
                code="HOLDOUT_TAMPERED",
            )


def _run_preflight_task(
    repo: pathlib.Path,
    run_wt_root: pathlib.Path,
    task: Dict[str, Any],
    test_cmd_tmpl: str,
    setup_cmd: Optional[str],
    teardown_cmd: Optional[str],
    verify_gold: bool,
    isolation: str,
    setup_timeout: int,
    test_timeout: int,
    task_label: str = "",
) -> Tuple[str, str]:
    task_id = task["id"]
    wt_base = run_wt_root / f"{task_id}-preflight-base"
    wt_head = run_wt_root / f"{task_id}-preflight-head"
    test_cmd = _format_test_cmd(test_cmd_tmpl, task["test_files"])

    try:
        _create_sandbox(repo, wt_base, task["base_commit"], isolation=isolation)
        if setup_cmd:
            s_proc = run_shell(setup_cmd, cwd=wt_base, timeout=setup_timeout)
            if s_proc.returncode != 0:
                return "SKIPPED_ENV_BROKEN", f"setup_cmd failed at base: {s_proc.stderr.strip() or s_proc.stdout.strip()}"

        _restore_test_files(wt_base, task)
        apply_proc = run_cmd(["git", "apply", task["test_patch_path"]], cwd=wt_base)
        if apply_proc.returncode != 0:
            return "SKIPPED_PATCH_CONFLICT", apply_proc.stderr.strip()

        t_proc = run_shell(test_cmd, cwd=wt_base, timeout=test_timeout)
        if t_proc.returncode == 0:
            return "SKIPPED_ALREADY_PASSES", "test_cmd passed on base commit with test patch applied."
    finally:
        _run_teardown(teardown_cmd, wt_base, timeout=setup_timeout, task_label=task_label, arm_name="preflight-base", trial_idx=0)
        _remove_sandbox(repo, wt_base, isolation=isolation)

    if verify_gold:
        try:
            _create_sandbox(repo, wt_head, task["head_commit"], isolation=isolation)
            if setup_cmd:
                s_proc = run_shell(setup_cmd, cwd=wt_head, timeout=setup_timeout)
                if s_proc.returncode != 0:
                    return "SKIPPED_ENV_BROKEN", f"setup_cmd failed at head: {s_proc.stderr.strip() or s_proc.stdout.strip()}"
            t_proc = run_shell(test_cmd, cwd=wt_head, timeout=test_timeout)
            if t_proc.returncode != 0:
                tail = (t_proc.stderr + "\n" + t_proc.stdout).strip()[-500:]
                return "SKIPPED_ENV_BROKEN", f"test_cmd failed at head commit ({t_proc.returncode}): {tail}"
        finally:
            _run_teardown(teardown_cmd, wt_head, timeout=setup_timeout, task_label=task_label, arm_name="preflight-head", trial_idx=0)
            _remove_sandbox(repo, wt_head, isolation=isolation)

    return "VALID", ""


def _capture_sandbox_diff(wt_path: pathlib.Path, overlaid: Set[str]) -> str:
    """Capture tracked + untracked non-harness changes made by the agent."""
    diff_proc = run_cmd(
        ["git", "diff", "--binary", "--", ".", *harness_git_pathspec_excludes()],
        cwd=wt_path,
    )
    parts: List[str] = [diff_proc.stdout] if diff_proc.stdout.strip() else []
    st_proc = run_cmd(["git", "ls-files", "--others", "--exclude-standard"], cwd=wt_path)
    for rel in st_proc.stdout.splitlines():
        rel_n = rel.strip().replace("\\", "/")
        if not rel_n or rel_n in overlaid or is_harness_path(rel_n):
            continue
        p = wt_path / rel_n
        if not p.is_file():
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        udiff = "".join(difflib.unified_diff([], text.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{rel_n}"))
        if udiff:
            parts.append(f"diff --git a/{rel_n} b/{rel_n}\nnew file mode 100644\n{udiff}")
    return "\n".join(parts)


def _run_single_trial(
    repo: pathlib.Path,
    wt_path: pathlib.Path,
    task: Dict[str, Any],
    task_label: str,
    arm_name: str,
    trial_idx: int,
    harness_files: Dict[str, bytes],
    test_cmd_tmpl: str,
    setup_cmd: Optional[str],
    teardown_cmd: Optional[str],
    claude_cmd: str,
    max_turns: int,
    agent_timeout: int,
    setup_timeout: int,
    test_timeout: int,
    permission_mode: str,
    allowed_tools: Optional[str],
    model: Optional[str],
    isolation: str,
    isolate_claude: bool,
    empty_mcp_path: pathlib.Path,
    keep_worktrees: bool,
    worker_id: int = 1,
    workers_total: int = 1,
    prompt_style: str = "pr",
    diffs_dir: Optional[pathlib.Path] = None,
    transcripts_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    start = time.monotonic()
    test_cmd = _format_test_cmd(test_cmd_tmpl, task["test_files"])
    hook_env = dict(os.environ)
    hook_env["REPO_GYM_WORKER_ID"] = str(worker_id)
    if workers_total > 1 and "mix" in test_cmd_tmpl and "MIX_TEST_PARTITION" not in hook_env:
        hook_env["MIX_TEST_PARTITION"] = str(worker_id)
    try:
        _create_sandbox(repo, wt_path, task["base_commit"], isolation=isolation)
        overlaid = _overlay_harness(wt_path, harness_files)

        if setup_cmd:
            s_proc = run_shell(setup_cmd, cwd=wt_path, env=hook_env, timeout=setup_timeout)
            if s_proc.returncode != 0:
                return {
                    "arm": arm_name,
                    "trial": trial_idx,
                    "passed": False,
                    "error": f"setup_cmd failed: {(s_proc.stderr or s_proc.stdout).strip()[-400:]}",
                    "duration_sec": round(time.monotonic() - start, 2),
                    "num_turns": None,
                    "reported_num_turns": None,
                    "assistant_turns": 0,
                    "effective_turns": None,
                    "tool_calls": 0,
                    "cost_usd": None,
                    "files_edited": [],
                    "file_recall": 0.0,
                    "test_exit_code": None,
                    "test_log_tail": "",
                    "diff_stat": "",
                }

        cmd: List[str] = [
            claude_cmd,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--max-turns",
            str(max_turns),
            "--permission-mode",
            permission_mode,
        ]
        if isolate_claude:
            cmd.extend([
                "--setting-sources",
                "project,local",
                "--strict-mcp-config",
                "--mcp-config",
                str(empty_mcp_path),
            ])
        if allowed_tools:
            cmd.extend(["--allowedTools", allowed_tools])
        if model:
            cmd.extend(["--model", model])

        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        env["REPO_GYM_WORKER_ID"] = str(worker_id)
        if workers_total > 1 and "mix" in test_cmd_tmpl and "MIX_TEST_PARTITION" not in env:
            env["MIX_TEST_PARTITION"] = str(worker_id)

        hook_log_path: Optional[pathlib.Path] = None
        if transcripts_dir is not None:
            transcripts_dir.mkdir(parents=True, exist_ok=True)
            hook_log_path = transcripts_dir / f"{task['id']}-{arm_name}-t{trial_idx}.hooks.jsonl"
            if hook_log_path.exists():
                hook_log_path.unlink()
            env["REPO_GYM_HOOK_LOG"] = str(hook_log_path)

        timed_out = False
        agent_stdout = ""
        agent_stderr = ""
        agent_rc = 0
        prompt_text = task.get("ticket_prompt") if (prompt_style == "ticket" and task.get("ticket_prompt")) else task["prompt"]
        try:
            a_proc = run_cmd(cmd, cwd=wt_path, env=env, timeout=agent_timeout, input_text=prompt_text)
            agent_stdout = a_proc.stdout
            agent_stderr = a_proc.stderr
            agent_rc = a_proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            agent_stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            agent_stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            agent_rc = -1

        transcript_path_str: Optional[str] = None
        stderr_path_str: Optional[str] = None
        if transcripts_dir is not None:
            transcripts_dir.mkdir(parents=True, exist_ok=True)
            t_file = transcripts_dir / f"{task['id']}-{arm_name}-t{trial_idx}.jsonl"
            t_file.write_text(agent_stdout, encoding="utf-8")
            transcript_path_str = str(t_file)
            if agent_stderr.strip():
                e_file = transcripts_dir / f"{task['id']}-{arm_name}-t{trial_idx}.stderr.log"
                e_file.write_text(agent_stderr, encoding="utf-8")
                stderr_path_str = str(e_file)

        parsed = _parse_agent_output(agent_stdout, wt_path=wt_path)

        # Capture edited files excluding overlaid harness paths
        st_proc = run_cmd(["git", "status", "--porcelain"], cwd=wt_path)
        edited_files: List[str] = []
        for line in st_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            fpath = line[3:].strip()
            if " -> " in fpath:
                fpath = fpath.split(" -> ", 1)[1].strip()
            fpath_norm = fpath.replace("\\", "/")
            if fpath_norm in overlaid or is_harness_path(fpath_norm):
                continue
            edited_files.append(fpath_norm)

        loaded_info = _detect_loaded_rules(
            harness_files=harness_files,
            explicit_rules_loaded=parsed["explicit_rules_loaded"],
            accessed_files=parsed["accessed_files"],
            edited_files=edited_files,
        )
        rule_conflicts = _extract_rule_conflicts(parsed["assistant_texts"], harness_files=harness_files)

        prod_set = set(task.get("prod_files") or [])
        file_recall = (
            round(len(prod_set & set(edited_files)) / len(prod_set), 3)
            if prod_set
            else 0.0
        )

        # Parse optional hook telemetry emitted during this trial
        hooks_fired = 0
        hooks_blocked = 0
        hook_rules_triggered: Set[str] = set()
        hook_durations: List[float] = []
        if hook_log_path is not None and hook_log_path.is_file():
            try:
                for h_line in hook_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    h_line = h_line.strip()
                    if not h_line:
                        continue
                    try:
                        h_rec = json.loads(h_line)
                    except ValueError:
                        continue
                    if not isinstance(h_rec, dict):
                        continue
                    hooks_fired += 1
                    if h_rec.get("blocked"):
                        hooks_blocked += 1
                    for hr in h_rec.get("rule_ids") or []:
                        hook_rules_triggered.add(str(hr))
                    if isinstance(h_rec.get("duration_ms"), (int, float)):
                        hook_durations.append(float(h_rec["duration_ms"]))
            except OSError:
                pass

        # Diff stat & full patch capture (saved by default before test restoration & cleanup)
        diff_args = ["git", "diff", "--stat", "--", ".", *harness_git_pathspec_excludes()]
        diff_stat_proc = run_cmd(diff_args, cwd=wt_path)
        diff_path_str: Optional[str] = None
        if diffs_dir is not None:
            diffs_dir.mkdir(parents=True, exist_ok=True)
            diff_file = diffs_dir / f"{task['id']}-{arm_name}-t{trial_idx}.patch"
            diff_file.write_text(_capture_sandbox_diff(wt_path, overlaid), encoding="utf-8")
            diff_path_str = str(diff_file)

        # Anti-cheat grading: restore test files & apply sealed test patch
        _restore_test_files(wt_path, task)
        apply_proc = run_cmd(["git", "apply", task["test_patch_path"]], cwd=wt_path)
        if apply_proc.returncode != 0:
            test_rc = -2
            test_tail = f"Failed to apply sealed test patch: {apply_proc.stderr.strip()}"
            passed = False
        else:
            t_proc = run_shell(test_cmd, cwd=wt_path, env=hook_env, timeout=test_timeout)
            test_rc = t_proc.returncode
            passed = test_rc == 0
            test_tail = (t_proc.stderr + "\n" + t_proc.stdout).strip()[-800:]

        error_msg = ""
        if timed_out:
            error_msg = f"agent timed out after {agent_timeout}s"
        elif agent_rc != 0 and not passed:
            error_msg = agent_stderr.strip()[-400:] or f"agent exited with {agent_rc}"

        return {
            "arm": arm_name,
            "trial": trial_idx,
            "passed": passed,
            "timed_out": timed_out,
            "agent_exit_code": agent_rc,
            "agent_is_error": parsed["is_error"],
            "error": error_msg,
            "duration_sec": round(time.monotonic() - start, 2),
            "num_turns": parsed["effective_turns"],
            "reported_num_turns": parsed["reported_num_turns"],
            "assistant_turns": parsed["assistant_turns"],
            "effective_turns": parsed["effective_turns"],
            "tool_calls": parsed["tool_calls"],
            "cost_usd": parsed["cost_usd"],
            "duration_ms": parsed["duration_ms"],
            "usage": parsed["usage"],
            "files_edited": sorted(set(edited_files)),
            "file_recall": file_recall,
            "test_exit_code": test_rc,
            "test_log_tail": test_tail,
            "diff_stat": diff_stat_proc.stdout.strip(),
            "diff_path": diff_path_str,
            "transcript_path": transcript_path_str,
            "stderr_path": stderr_path_str,
            "accessed_files": parsed["accessed_files"],
            "rules_loaded": loaded_info["rules_loaded"],
            "rules_loaded_explicit": loaded_info["rules_loaded_explicit"],
            "rule_conflicts": rule_conflicts,
            "hooks_fired": hooks_fired,
            "hooks_blocked": hooks_blocked,
            "hook_rules_triggered": sorted(hook_rules_triggered),
            "hook_mean_ms": round(statistics.fmean(hook_durations), 2) if hook_durations else None,
        }
    finally:
        _run_teardown(
            teardown_cmd,
            wt_path,
            timeout=setup_timeout,
            task_label=task_label,
            arm_name=arm_name,
            trial_idx=trial_idx,
            worker_id=worker_id,
        )
        if not keep_worktrees:
            _remove_sandbox(repo, wt_path, isolation=isolation)


def _aggregate_arm_trials(arm_name: str, trials: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(trials)
    passed_count = sum(1 for t in trials if t.get("passed"))
    majority_passed = (passed_count > 0) if total == 1 else (passed_count * 2 > total)
    turns_vals = [_turn_metric(t) for t in trials if _turn_metric(t) is not None]
    tool_vals = [float(t["tool_calls"]) for t in trials if t.get("tool_calls") is not None]
    dur_vals = [float(t["duration_sec"]) for t in trials if t.get("duration_sec") is not None]
    cost_vals = [float(t["cost_usd"]) for t in trials if t.get("cost_usd") is not None]
    recall_vals = [float(t["file_recall"]) for t in trials if t.get("file_recall") is not None]
    last = trials[-1] if trials else {}

    return {
        "arm": arm_name,
        "passed": majority_passed,
        "trials_total": total,
        "trials_passed": passed_count,
        "pass_rate": round(passed_count / float(total), 3) if total > 0 else 0.0,
        "num_turns": _safe_mean(turns_vals),  # type: ignore[arg-type]
        "effective_turns": _safe_mean(turns_vals),  # type: ignore[arg-type]
        "tool_calls": _safe_mean(tool_vals),
        "duration_sec": _safe_mean(dur_vals),  # type: ignore[arg-type]
        "cost_usd": _safe_mean(cost_vals),
        "file_recall": _safe_mean(recall_vals),
        "files_edited": sorted({f for t in trials for f in (t.get("files_edited") or [])}),
        "test_log_tail": last.get("test_log_tail", ""),
        "error": last.get("error", ""),
        "trials": trials,
    }


def _arm_zero_edit_count(arm: Optional[Dict[str, Any]]) -> int:
    trials = _arm_trials_list(arm)
    return sum(1 for t in trials if "files_edited" in t and not t.get("files_edited"))


def _redact_report(full_report: Dict[str, Any]) -> Dict[str, Any]:
    redacted_results: List[Dict[str, Any]] = []
    for idx, r in enumerate(full_report.get("results", []), start=1):
        label = r.get("label") or f"Task {idx}"
        redacted_results.append({
            "id": label,
            "label": label,
            "baseline": r.get("baseline"),
            "treated": r.get("treated"),
        })
    redacted_skipped: List[Dict[str, Any]] = []
    for idx, sk in enumerate(full_report.get("skipped", []), start=1):
        reason = sk["reason"]
        detail = (
            "Redacted to prevent sealed test leakage (see fairness_private.json)."
            if reason in ("SKIPPED_UNFAIR_PROMPT", "SKIPPED_FAIRNESS_UNREADABLE")
            else sk["detail"]
        )
        redacted_skipped.append({"id": f"Skipped {idx}", "reason": reason, "detail": detail})
    return {
        **full_report,
        "redacted": True,
        "results": redacted_results,
        "skipped": redacted_skipped,
    }


def _changed_rule_files(repo: pathlib.Path, state_dir: pathlib.Path) -> Dict[str, List[str]]:
    """Return {rule_rel_path: [path_globs]} for new or modified .claude/rules/*.md vs snapshot."""
    backup_files = _load_backup_harness(state_dir)
    current = collect_harness_files(repo)
    changed: Dict[str, List[str]] = {}
    fallback: Dict[str, List[str]] = {}
    for rel, raw in current.items():
        if not (rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md")):
            continue
        text = raw.decode("utf-8", errors="replace")
        fm, _body, err = parse_simple_frontmatter(text)
        if err or not fm or "paths" not in fm:
            pats = ["**"]
        else:
            raw_pats = fm["paths"]
            pats = [raw_pats] if isinstance(raw_pats, str) else [str(p) for p in raw_pats]
        fallback[rel] = pats
        if rel not in backup_files or backup_files[rel] != raw:
            changed[rel] = pats
    return changed if changed else fallback


def _matching_rules_for_task(task: Dict[str, Any], rule_globs: Dict[str, List[str]]) -> List[str]:
    prod_files = task.get("prod_files") or []
    matched: List[str] = []
    for rel, pats in sorted(rule_globs.items()):
        if any(glob_matches_any(p, prod_files) for p in pats):
            matched.append(rel)
    return matched


def _compute_rule_coverage(
    validated: Sequence[Tuple[str, Dict[str, Any]]],
    rule_globs: Dict[str, List[str]],
    results: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    per_rule: Dict[str, int] = {rel: 0 for rel in sorted(rule_globs.keys())}
    tasks_matching = 0
    for _lbl, task in validated:
        matched = _matching_rules_for_task(task, rule_globs)
        if matched:
            tasks_matching += 1
        for r in matched:
            per_rule[r] = per_rule.get(r, 0) + 1
    unmatched = [r for r, cnt in sorted(per_rule.items()) if cnt == 0]
    out: Dict[str, Any] = {
        "validated_count": len(validated),
        "tasks_matching_rules": tasks_matching,
        "per_rule": per_rule,
        "unmatched_rules": unmatched,
    }
    if results is not None:
        actual_per_rule: Dict[str, int] = {rel: 0 for rel in sorted(rule_globs.keys())}
        explicit_per_rule: Dict[str, int] = {rel: 0 for rel in sorted(rule_globs.keys())}
        treated_trials_total = 0
        actual_trials_loaded = 0
        for row in results:
            t_trials = _arm_trials_list(row.get("treated"))
            for tt in t_trials:
                treated_trials_total += 1
                loaded = set(tt.get("rules_loaded") or [])
                explicit = set(tt.get("rules_loaded_explicit") or [])
                hit_any = False
                for rel in rule_globs.keys():
                    if rel in loaded:
                        actual_per_rule[rel] = actual_per_rule.get(rel, 0) + 1
                        hit_any = True
                    if rel in explicit:
                        explicit_per_rule[rel] = explicit_per_rule.get(rel, 0) + 1
                if hit_any:
                    actual_trials_loaded += 1
        out["treated_trials_total"] = treated_trials_total
        out["actual_trials_loaded"] = actual_trials_loaded
        out["actual_per_rule"] = actual_per_rule
        out["explicit_per_rule"] = explicit_per_rule
        out["never_loaded_rules"] = [r for r, cnt in sorted(actual_per_rule.items()) if cnt == 0]
    return out


def render_scorecard_markdown(report: Dict[str, Any]) -> str:
    sc = report["scorecard"]
    turns_delta = _format_delta_pct(sc["turns_reduction_pct"], kind="count")
    tools_delta = _format_delta_pct(sc["tool_calls_reduction_pct"], kind="count")
    dur_delta = _format_delta_pct(sc["duration_reduction_pct"], kind="duration")
    mean_b_turns = sc["mean_baseline_turns"] if sc["mean_baseline_turns"] is not None else "n/a"
    mean_t_turns = sc["mean_treated_turns"] if sc["mean_treated_turns"] is not None else "n/a"
    mean_b_tools = sc["mean_baseline_tool_calls"] if sc["mean_baseline_tool_calls"] is not None else "n/a"
    mean_t_tools = sc["mean_treated_tool_calls"] if sc["mean_treated_tool_calls"] is not None else "n/a"
    mean_b_dur = sc["mean_baseline_duration_sec"] if sc["mean_baseline_duration_sec"] is not None else "n/a"
    mean_t_dur = sc["mean_treated_duration_sec"] if sc["mean_treated_duration_sec"] is not None else "n/a"
    mean_b_rec = sc["mean_baseline_file_recall"] if sc["mean_baseline_file_recall"] is not None else "n/a"
    mean_t_rec = sc["mean_treated_file_recall"] if sc["mean_treated_file_recall"] is not None else "n/a"

    b_ci = sc.get("baseline_ci_95") or [0.0, 0.0]
    t_ci = sc.get("treated_ci_95") or [0.0, 0.0]
    redacted = bool(report.get("redacted", True))
    paired_total = sc.get("total_paired_trials", sc["validated_count"])
    task_p = sc.get("task_permutation_p", sc.get("mcnemar_p", 1.0))
    disc = sc.get("discriminating_tasks", 0)
    ap = sc.get("always_pass_tasks", 0)
    af = sc.get("always_fail_tasks", 0)
    ze = sc.get("zero_edit_tasks", 0)
    ze_suffix = f", {ze} zero-edit" if ze > 0 else ""

    cal_sum = report.get("calibration_summary") or {}
    cal_cost = float(cal_sum.get("cost_usd") or sc.get("calibration_cost_usd") or 0.0)
    eval_cost = float(sc.get("eval_cost_usd") if sc.get("eval_cost_usd") is not None else sc.get("total_cost_usd", 0.0))
    total_cost = float(sc.get("total_cost_usd", 0.0))
    if cal_sum.get("runs", 0) > 0:
        cost_str = f"`${total_cost:.4f}` (eval `${eval_cost:.4f}` + screening `${cal_cost:.4f}` across {cal_sum['runs']} run(s))"
    else:
        cost_str = f"`${total_cost:.4f}`"

    mode_suffix = " | **Mode:** `no-harm`" if report.get("no_harm") else ""
    lines: List[str] = [
        f"### repo-gym eval Scorecard — **{sc['verdict']}**",
        "",
        f"- **Run ID:** `{report['run_id']}` | **Isolation:** `{report.get('isolation', 'archive')}` | **Trials/task:** {report.get('trials', 1)} | **Prompt:** `{report.get('prompt_style', 'pr')}`{mode_suffix}",
        f"- **Validated F2P tasks:** {sc['validated_count']} ({disc} discriminating, {ap} always-pass, {af} always-fail{ze_suffix}; {paired_total} paired trial(s), skipped: {len(report.get('skipped', []))})",
        f"- **Baseline fingerprint:** `{report['baseline_fingerprint'][:12]}` | **Treated fingerprint:** `{report['treated_fingerprint'][:12]}`",
        f"- **Task-level permutation p-value:** `{task_p}` (trial McNemar p=`{sc['mcnemar_p']}`) | **Total cost:** {cost_str}",
        "",
        "| Metric | Baseline | Treated | Delta |",
        "| :--- | :---: | :---: | :---: |",
        f"| Trial pass rate | {sc['baseline_trial_passes']}/{paired_total} (CI {b_ci[0]:.0%}–{b_ci[1]:.0%}) | {sc['treated_trial_passes']}/{paired_total} (CI {t_ci[0]:.0%}–{t_ci[1]:.0%}) | {sc['treated_trial_passes'] - sc['baseline_trial_passes']:+d} |",
        f"| Mean effective turns* | {mean_b_turns} | {mean_t_turns} | {turns_delta} |",
        f"| Mean tool calls | {mean_b_tools} | {mean_t_tools} | {tools_delta} |",
        f"| Mean duration (s) | {mean_b_dur} | {mean_t_dur} | {dur_delta} |",
        f"| Mean file recall | {mean_b_rec} | {mean_t_rec} | — |",
        "",
        f"- Tasks: **{sc.get('tasks_improved', 0)}** improved, **{sc.get('tasks_regressed', 0)}** regressed, **{sc.get('tasks_tied', 0)}** tied | "
        f"Trials: {sc['fixed_by_harness']} fixed, {sc['regressed_by_harness']} regressed, {sc['both_pass']} both pass, {sc['both_fail']} both fail",
        "- *Effective turns count each assistant message in stream-json (including parallel tool-use messages), which can exceed Claude CLI's `--max-turns` counter.",
    ]
    rcov = report.get("rule_coverage")
    if isinstance(rcov, dict) and rcov.get("per_rule"):
        t_tot = int(rcov.get("treated_trials_total") or 0)
        if t_tot > 0:
            lines.append(
                f"- **Rule coverage:** {rcov.get('tasks_matching_rules', 0)}/{rcov.get('validated_count', 0)} validated task(s) path-matched; "
                f"**{rcov.get('actual_trials_loaded', 0)}/{t_tot}** treated trial(s) actually loaded a changed rule"
            )
            act_map = rcov.get("actual_per_rule") or {}
            exp_map = rcov.get("explicit_per_rule") or {}
            for rname, cnt in sorted((rcov.get("per_rule") or {}).items()):
                ac = int(act_map.get(rname, 0))
                ec = int(exp_map.get(rname, 0))
                exp_s = f", {ec} explicit" if ec > 0 else ""
                lines.append(f"  - `{rname}`: path-matched {cnt} task(s), loaded in {ac}/{t_tot} treated trial(s){exp_s}")
            never_l = rcov.get("never_loaded_rules") or []
            if never_l:
                lines.append(f"  - **Warning:** Never actually loaded in any treated trial: {', '.join(f'`{r}`' for r in never_l)}")
        else:
            lines.append(f"- **Rule coverage:** {rcov.get('tasks_matching_rules', 0)}/{rcov.get('validated_count', 0)} validated task(s) touched changed `.claude/rules/*.md` files")
            for rname, cnt in sorted((rcov.get("per_rule") or {}).items()):
                lines.append(f"  - `{rname}`: {cnt} task(s)")
        if rcov.get("tasks_matching_rules", 0) == 0:
            lines.append("  - **Warning:** No evaluated task exercised the new/modified rules — this eval cannot measure them.")
    if report.get("no_harm") and sc.get("regressed_by_harness", 0) > 0:
        lines.append(
            f"- **Warning (`--no-harm`):** Treated harness regressed {sc['regressed_by_harness']} trial(s) that baseline passed."
        )
    htel = report.get("hook_telemetry")
    if isinstance(htel, dict) and htel.get("total_fired", 0) > 0:
        rules_map = htel.get("rules_triggered") or {}
        top_rules = ", ".join(f"`{k}` ({v}x)" for k, v in sorted(rules_map.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
        suffix = f" | Rules: {top_rules}" if top_rules else ""
        mean_ms = f" | Avg `{htel['mean_ms']}ms`" if htel.get("mean_ms") is not None else ""
        lines.append(
            f"- **Hook telemetry (treated):** {htel['total_fired']} fired, {htel['total_blocked']} blocked across "
            f"{htel.get('treated_trials_with_hooks', 0)} trial(s){mean_ms}{suffix}"
        )
    for w_msg in report.get("warnings") or []:
        lines.append(f"- **Warning:** {w_msg}")
    for note in sc.get("notes", []):
        lines.append(f"- Note: {note}")

    if report.get("results"):
        lines.append("")
        if redacted:
            lines.extend([
                "| Task | Baseline | Treated |",
                "| :--- | :---: | :---: |",
            ])
        else:
            lines.extend([
                "| Task | Title | Baseline | Treated |",
                "| :--- | :--- | :---: | :---: |",
            ])
        for r in report["results"]:
            b_arm = r.get("baseline") or {}
            t_arm = r.get("treated") or {}
            bp = f"{b_arm.get('trials_passed', int(bool(b_arm.get('passed'))))}/{b_arm.get('trials_total', 1)}" if b_arm else "n/a"
            tp = f"{t_arm.get('trials_passed', int(bool(t_arm.get('passed'))))}/{t_arm.get('trials_total', 1)}" if t_arm else "n/a"
            b_ze = _arm_zero_edit_count(b_arm) if b_arm else 0
            t_ze = _arm_zero_edit_count(t_arm) if t_arm else 0
            if b_ze > 0:
                bp += f" ({b_ze} no-edit)"
            if t_ze > 0:
                tp += f" ({t_ze} no-edit)"
            if redacted:
                lines.append(f"| `{r['id']}` | {bp} | {tp} |")
            else:
                short_title = (r.get("title") or "")[:60]
                lines.append(f"| `{r['id']}` | {short_title} | {bp} | {tp} |")

    if report.get("rule_conflicts"):
        lines.extend(["", "#### Rule Conflicts Reported by Agent"])
        for cf in report["rule_conflicts"]:
            lines.append(f"- `{cf['task']}` ({cf['arm']} t{cf['trial']}): {cf['excerpt']}")

    if report.get("skipped"):
        lines.extend(["", "#### Skipped During Preflight"])
        for sk in report["skipped"]:
            lines.append(f"- `{sk['id']}`: **{sk['reason']}** — {sk['detail'][:160]}")

    return "\n".join(lines)


def cmd_eval(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    holdout_path = state_dir / "holdout.json"
    if not holdout_path.is_file():
        raise RepoGymError(f"Holdout manifest not found at {holdout_path}. Run `repo-gym mine` first.", code="NO_HOLDOUT")

    holdout = read_json(holdout_path)
    _verify_holdout_integrity(holdout)

    baseline_files = _load_backup_harness(state_dir)
    treated_files = collect_harness_files(repo)
    baseline_fp = compute_harness_fingerprint(baseline_files)
    treated_fp = compute_harness_fingerprint(treated_files)

    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    resume_arg = getattr(args, "resume", None)
    force_resume = bool(getattr(args, "force_resume", False))
    workers = max(1, int(getattr(args, "workers", 1) or 1))
    arms_to_run = ["baseline", "treated"] if args.arms == "both" else [args.arms]
    num_trials = max(1, int(args.trials))
    prompt_style = str(getattr(args, "prompt_style", "pr") or "pr")
    skip_underspec = bool(getattr(args, "skip_underspecified", False))
    prefer_rule_covered = bool(getattr(args, "prefer_rule_covered", True))
    calibrate_k = max(0, int(getattr(args, "calibrate_baseline", 0) or 0))
    fail_fast_setup = bool(getattr(args, "fail_fast_setup", True))
    run_review_after = bool(getattr(args, "blind_review", False))

    empty_mcp_path = state_dir / "empty_mcp.json"
    empty_mcp_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    agent_timeout = int(args.agent_timeout if args.agent_timeout is not None else args.timeout)
    setup_timeout = int(args.setup_timeout if args.setup_timeout is not None else min(args.timeout, 600))
    test_timeout = int(args.test_timeout if args.test_timeout is not None else min(args.timeout, 600))

    allowed_tools = args.allowed_tools
    if not allowed_tools and args.permission_mode == "acceptEdits" and args.auto_allow_test_cmd:
        allowed_tools = derive_default_allowed_tools(args.test_cmd)

    def log_progress(msg: str) -> None:
        if not args.json:
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()

    eval_warnings: List[str] = []
    state_warn = state_dir_claude_warning(repo, state_dir)
    if state_warn:
        eval_warnings.append(state_warn)
        log_progress(f"warning: {state_warn}")

    hints = detect_tooling_hints(repo)
    if args.isolation == "archive" and (hints.get("has_test_db_risk") or workers > 1):
        log_progress(
            "warning: --isolation archive creates standalone /tmp repos (not git worktrees). "
            "If your test setup creates per-worktree databases, key them off REPO_GYM_SANDBOX_DIR "
            "or REPO_GYM_WORKER_ID (MIX_TEST_PARTITION) to avoid colliding on one shared test DB."
        )

    rule_globs = _changed_rule_files(repo, state_dir)
    all_holdout_tasks = list(holdout.get("tasks", []))
    if prefer_rule_covered and rule_globs:
        all_holdout_tasks.sort(
            key=lambda t: (-len(_matching_rules_for_task(t, rule_globs)), 0),
        )

    validated: List[Tuple[str, Dict[str, Any]]] = []
    skipped: List[Dict[str, Any]] = []
    existing_trials: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    tasks_by_id = {str(t.get("id")): t for t in holdout.get("tasks", [])}

    if resume_arg:
        runs_root = state_dir / "runs"
        if resume_arg == "latest":
            candidates = sorted(
                [d for d in runs_root.iterdir() if d.is_dir() and ((d / "run_meta.json").is_file() or (d / "partial.jsonl").is_file())],
                key=lambda p: p.name,
                reverse=True,
            ) if runs_root.is_dir() else []
            if not candidates:
                raise RepoGymError("No previous run found to resume under runs/.", code="NO_RESUME_RUN")
            run_dir = candidates[0]
            run_id = run_dir.name
        else:
            run_id = str(resume_arg)
            run_dir = runs_root / run_id
            if not run_dir.is_dir():
                raise RepoGymError(f"Resume run directory not found: {run_dir}", code="NO_RESUME_RUN")

        meta_path = run_dir / "run_meta.json"
        if meta_path.is_file():
            meta = read_json(meta_path)
            if not force_resume:
                if meta.get("baseline_fingerprint") != baseline_fp or meta.get("treated_fingerprint") != treated_fp:
                    raise RepoGymError(
                        "Harness fingerprint changed since the interrupted run; pass --force-resume to continue anyway.",
                        code="RESUME_MISMATCH",
                    )
            for idx_v, tid in enumerate(meta.get("validated_task_ids") or [], start=1):
                if tid in tasks_by_id:
                    validated.append((f"Task {idx_v}", tasks_by_id[tid]))
            skipped = list(meta.get("skipped") or [])

        partial_path = run_dir / "partial.jsonl"
        if partial_path.is_file():
            for raw_line in partial_path.read_text(encoding="utf-8", errors="replace").splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    row_p = json.loads(raw_line)
                except ValueError:
                    continue
                tid = str(row_p.get("task_id") or "")
                arm_p = str(row_p.get("arm") or "")
                tr_p = int(row_p.get("trial") or 0)
                if tid and arm_p and tr_p > 0:
                    existing_trials[(tid, arm_p, tr_p)] = row_p
        log_progress(f"[resume] Resuming run {run_id}: {len(existing_trials)} trial(s) already complete.")
        run_wt_root = state_dir / "worktrees" / run_id
    else:
        run_wt_root = state_dir / "worktrees" / run_id
        run_dir = state_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        partial_path = run_dir / "partial.jsonl"

    diffs_dir = run_dir / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    cal_diffs_dir = run_dir / "calibration_diffs"
    transcripts_dir = run_dir / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    cal_transcripts_dir = run_dir / "calibration_transcripts"

    no_harm = bool(getattr(args, "no_harm", False))
    drop_always_pass = False if no_harm else bool(getattr(args, "drop_always_pass", True))
    drop_always_fail = bool(getattr(args, "drop_always_fail", False))
    use_fairness_check = bool(getattr(args, "fairness_check", False))
    max_cost = float(args.max_cost) if getattr(args, "max_cost", None) is not None else None

    calibration_runs = 0
    calibration_no_edit_runs = 0
    calibration_duration_sec = 0.0
    calibration_cost_usd = 0.0
    fairness_cost_usd = 0.0
    fairness_private_records: List[Dict[str, Any]] = []
    cumulative_cost_usd = 0.0
    budget_stopped = False
    consecutive_no_edit_tasks = 0
    stopped_early_setup = False

    if not validated:
        for idx, task in enumerate(all_holdout_tasks, start=1):
            if len(validated) >= args.limit:
                break
            if max_cost is not None and cumulative_cost_usd >= max_cost:
                budget_stopped = True
                stop_b = f"Stopping screening early at ${cumulative_cost_usd:.4f} (reached --max-cost ${max_cost:.2f})."
                eval_warnings.append(stop_b)
                log_progress(f"[budget] {stop_b}")
                break
            if skip_underspec and task.get("underspecified_literals"):
                lits = task["underspecified_literals"]
                log_progress(f"[preflight] Candidate {idx}: SKIPPED_UNDERSPECIFIED_LITERALS ({len(lits)} literal(s))")
                skipped.append({
                    "id": task["id"],
                    "reason": "SKIPPED_UNDERSPECIFIED_LITERALS",
                    "detail": f"Test asserts {len(lits)} exact string(s) absent from prompt & base code.",
                })
                continue
            if use_fairness_check:
                fc = _check_task_fairness(
                    repo=repo,
                    state_dir=state_dir,
                    task=task,
                    prompt_style=prompt_style,
                    claude_cmd=args.claude_cmd,
                    model=args.model,
                    empty_mcp_path=empty_mcp_path,
                    timeout=min(agent_timeout, 120),
                )
                if fc.get("cost_usd"):
                    fairness_cost_usd += float(fc["cost_usd"])
                    cumulative_cost_usd += float(fc["cost_usd"])
                fairness_private_records.append({
                    "candidate_idx": idx,
                    "task_id": task["id"],
                    "verdict": fc.get("verdict"),
                    "reason": fc.get("reason", ""),
                    "cached": bool(fc.get("cached")),
                    "cost_usd": float(fc.get("cost_usd") or 0.0),
                })
                write_json(run_dir / "fairness_private.json", {"records": fairness_private_records})
                if fc["verdict"] == "UNDERSPECIFIED":
                    log_progress(f"[fairness] Candidate {idx}: SKIPPED_UNFAIR_PROMPT (details saved to fairness_private.json)")
                    skipped.append({
                        "id": task["id"],
                        "reason": "SKIPPED_UNFAIR_PROMPT",
                        "detail": fc["reason"],
                    })
                    continue
                if fc["verdict"] == "UNREADABLE":
                    log_progress(f"[fairness] Candidate {idx}: SKIPPED_FAIRNESS_UNREADABLE (details saved to fairness_private.json)")
                    skipped.append({
                        "id": task["id"],
                        "reason": "SKIPPED_FAIRNESS_UNREADABLE",
                        "detail": fc["reason"],
                    })
                    continue
            task_label = f"Task {len(validated) + 1}"
            log_progress(f"[preflight] Checking candidate {idx}...")
            status, detail = _run_preflight_task(
                repo=repo,
                run_wt_root=run_wt_root,
                task=task,
                test_cmd_tmpl=args.test_cmd,
                setup_cmd=args.setup_cmd,
                teardown_cmd=args.teardown_cmd,
                verify_gold=args.verify_gold,
                isolation=args.isolation,
                setup_timeout=setup_timeout,
                test_timeout=test_timeout,
                task_label=f"candidate-{idx}",
            )
            if status != "VALID":
                log_progress(f"[preflight] Candidate {idx}: {status}")
                skipped.append({"id": task["id"], "reason": status, "detail": detail})
                continue
            if calibrate_k > 0 and args.arms == "both" and not resume_arg:
                cal_passes = 0
                cal_no_edits = 0
                for c_idx in range(1, calibrate_k + 1):
                    if max_cost is not None and cumulative_cost_usd >= max_cost:
                        budget_stopped = True
                        break
                    cal_wt = run_wt_root / f"{task['id']}-calibrate-t{c_idx}"
                    cal_res = _run_single_trial(
                        repo=repo,
                        wt_path=cal_wt,
                        task=task,
                        task_label=f"calibrate-{idx}",
                        arm_name="baseline",
                        trial_idx=c_idx,
                        harness_files=baseline_files,
                        test_cmd_tmpl=args.test_cmd,
                        setup_cmd=args.setup_cmd,
                        teardown_cmd=args.teardown_cmd,
                        claude_cmd=args.claude_cmd,
                        max_turns=args.max_turns,
                        agent_timeout=agent_timeout,
                        setup_timeout=setup_timeout,
                        test_timeout=test_timeout,
                        permission_mode=args.permission_mode,
                        allowed_tools=allowed_tools,
                        model=args.model,
                        isolation=args.isolation,
                        isolate_claude=args.isolate_claude,
                        empty_mcp_path=empty_mcp_path,
                        keep_worktrees=False,
                        worker_id=1,
                        workers_total=1,
                        prompt_style=prompt_style,
                        diffs_dir=cal_diffs_dir,
                        transcripts_dir=cal_transcripts_dir,
                    )
                    calibration_runs += 1
                    calibration_duration_sec += float(cal_res.get("duration_sec") or 0.0)
                    if cal_res.get("cost_usd") is not None:
                        c_val = float(cal_res["cost_usd"])
                        calibration_cost_usd += c_val
                        cumulative_cost_usd += c_val
                    if not cal_res.get("files_edited"):
                        cal_no_edits += 1
                        calibration_no_edit_runs += 1
                    if cal_res.get("passed"):
                        cal_passes += 1
                if budget_stopped:
                    stop_b = f"Stopping calibration early at ${cumulative_cost_usd:.4f} (reached --max-cost ${max_cost:.2f})."
                    eval_warnings.append(stop_b)
                    log_progress(f"[budget] {stop_b}")
                    break
                if cal_passes == 0 and cal_no_edits == calibrate_k:
                    consecutive_no_edit_tasks += 1
                    log_progress(
                        f"[calibrate] Candidate {idx}: SKIPPED_SETUP_NO_EDITS "
                        f"(0/{calibrate_k} edited files — likely setup/permission problem)"
                    )
                    skipped.append({
                        "id": task["id"],
                        "reason": "SKIPPED_SETUP_NO_EDITS",
                        "detail": (
                            f"Baseline edited 0 files across all {calibrate_k} calibration run(s) "
                            "— likely a permission/sandbox/setup issue, not task difficulty."
                        ),
                    })
                    if fail_fast_setup and consecutive_no_edit_tasks >= 3:
                        stopped_early_setup = True
                        stop_msg = (
                            f"Stopping calibration early after {consecutive_no_edit_tasks} consecutive "
                            "zero-edit tasks. Check --state-dir, permissions, or --setup-cmd "
                            "(pass --no-fail-fast-setup to disable early stop)."
                        )
                        eval_warnings.append(stop_msg)
                        log_progress(f"warning: {stop_msg}")
                        break
                    continue
                consecutive_no_edit_tasks = 0
                if cal_passes == calibrate_k:
                    if drop_always_pass:
                        log_progress(f"[calibrate] Candidate {idx}: SKIPPED_SATURATED_ALWAYS_PASS ({cal_passes}/{calibrate_k})")
                        skipped.append({
                            "id": task["id"],
                            "reason": "SKIPPED_SATURATED_ALWAYS_PASS",
                            "detail": f"Baseline passed all {calibrate_k} calibration run(s).",
                        })
                        continue
                    log_progress(f"[calibrate] {task_label}: baseline {cal_passes}/{calibrate_k} — keeping (--no-harm check)")
                if cal_passes == 0:
                    if drop_always_fail:
                        log_progress(f"[calibrate] Candidate {idx}: SKIPPED_SATURATED_ALWAYS_FAIL (0/{calibrate_k})")
                        skipped.append({
                            "id": task["id"],
                            "reason": "SKIPPED_SATURATED_ALWAYS_FAIL",
                            "detail": f"Baseline failed all {calibrate_k} calibration run(s) (--drop-always-fail).",
                        })
                        continue
                    log_progress(f"[calibrate] {task_label}: baseline 0/{calibrate_k} — keeping (treated harness may solve it)")
                else:
                    log_progress(f"[calibrate] {task_label}: discriminating ({cal_passes}/{calibrate_k} baseline) — using fresh paired trials")
            log_progress(f"[preflight] {task_label}: VALID")
            validated.append((task_label, task))

    rule_coverage = _compute_rule_coverage(validated, rule_globs) if rule_globs else None

    write_json(run_dir / "run_meta.json", {
        "run_id": run_id,
        "baseline_fingerprint": baseline_fp,
        "treated_fingerprint": treated_fp,
        "validated_task_ids": [t["id"] for _lbl, t in validated],
        "skipped": skipped,
        "arms": arms_to_run,
        "trials": num_trials,
        "test_cmd": args.test_cmd,
    })

    total_runs = len(validated) * len(arms_to_run) * num_trials
    trial_results_map: Dict[Tuple[str, str, int], Dict[str, Any]] = dict(existing_trials)
    pending: List[Tuple[str, Dict[str, Any], str, int]] = []
    for task_label, task in validated:
        for arm in arms_to_run:
            for t_idx in range(1, num_trials + 1):
                key = (task["id"], arm, t_idx)
                if key not in trial_results_map:
                    pending.append((task_label, task, arm, t_idx))

    completed_runs = total_runs - len(pending)
    io_lock = threading.Lock()
    open_mode = "a" if (resume_arg and partial_path.is_file()) else "w"
    eval_costs_seen: List[float] = []
    projected_logged = False
    main_consecutive_no_edits = 0
    main_no_edit_warned = False
    proj_threshold = min(4, max(2, total_runs // 4)) if total_runs > 1 else 1

    with partial_path.open(open_mode, encoding="utf-8") as partial_fh:
        def _exec_item(item: Tuple[str, Dict[str, Any], str, int], wid: int) -> None:
            nonlocal completed_runs, cumulative_cost_usd, budget_stopped, projected_logged
            nonlocal main_consecutive_no_edits, main_no_edit_warned
            with io_lock:
                if max_cost is not None and cumulative_cost_usd >= max_cost:
                    if not budget_stopped:
                        budget_stopped = True
                        stop_b = f"Stopping early at ${cumulative_cost_usd:.4f} (reached --max-cost ${max_cost:.2f}; resume with --resume latest)."
                        eval_warnings.append(stop_b)
                        log_progress(f"[budget] {stop_b}")
                    return
            task_label, task, arm, t_idx = item
            h_files = baseline_files if arm == "baseline" else treated_files
            wt_path = run_wt_root / f"{task['id']}-{arm}-t{t_idx}"
            trial_res = _run_single_trial(
                repo=repo,
                wt_path=wt_path,
                task=task,
                task_label=task_label,
                arm_name=arm,
                trial_idx=t_idx,
                harness_files=h_files,
                test_cmd_tmpl=args.test_cmd,
                setup_cmd=args.setup_cmd,
                teardown_cmd=args.teardown_cmd,
                claude_cmd=args.claude_cmd,
                max_turns=args.max_turns,
                agent_timeout=agent_timeout,
                setup_timeout=setup_timeout,
                test_timeout=test_timeout,
                permission_mode=args.permission_mode,
                allowed_tools=allowed_tools,
                model=args.model,
                isolation=args.isolation,
                isolate_claude=args.isolate_claude,
                empty_mcp_path=empty_mcp_path,
                keep_worktrees=args.keep_worktrees,
                worker_id=wid,
                workers_total=workers,
                prompt_style=prompt_style,
                diffs_dir=diffs_dir,
                transcripts_dir=transcripts_dir,
            )
            with io_lock:
                trial_results_map[(task["id"], arm, t_idx)] = trial_res
                completed_runs += 1
                if trial_res.get("cost_usd") is not None:
                    tc = float(trial_res["cost_usd"])
                    cumulative_cost_usd += tc
                    eval_costs_seen.append(tc)
                no_edit_flag = ""
                if not trial_res.get("files_edited"):
                    no_edit_flag = " [0 EDITS!]"
                    main_consecutive_no_edits += 1
                    if main_consecutive_no_edits >= 3 and not main_no_edit_warned:
                        main_no_edit_warned = True
                        ne_msg = f"{main_consecutive_no_edits} consecutive main eval trials edited 0 files — inspect transcripts under {transcripts_dir}."
                        eval_warnings.append(ne_msg)
                        log_progress(f"warning: {ne_msg}")
                else:
                    main_consecutive_no_edits = 0
                verdict_lbl = "PASS" if trial_res["passed"] else "FAIL"
                conflict_flag = " [RULE CONFLICT!]" if trial_res.get("rule_conflicts") else ""
                cost_lbl = f"${trial_res['cost_usd']:.2f}" if trial_res.get("cost_usd") is not None else "n/a"
                w_lbl = f" [w{wid}]" if workers > 1 else ""
                log_progress(
                    f"[{completed_runs}/{total_runs}]{w_lbl} {task_label} (t{t_idx}/{num_trials}) {arm}: {verdict_lbl}{no_edit_flag}{conflict_flag} | "
                    f"turns={trial_res.get('effective_turns')} tools={trial_res.get('tool_calls')} "
                    f"{trial_res['duration_sec']}s {cost_lbl}"
                )
                if not projected_logged and len(eval_costs_seen) >= proj_threshold and completed_runs < total_runs:
                    projected_logged = True
                    avg_c = statistics.fmean(eval_costs_seen)
                    rem_c = avg_c * (total_runs - completed_runs)
                    est_tot = cumulative_cost_usd + rem_c
                    log_progress(f"[cost] Avg ${avg_c:.2f}/run -> projected remaining ~${rem_c:.2f} (est. total ~${est_tot:.2f})")
                partial_fh.write(json.dumps({"task_id": task["id"], "task_label": task_label, **trial_res}) + "\n")
                partial_fh.flush()

        if workers <= 1 or len(pending) <= 1:
            for item in pending:
                _exec_item(item, 1)
        else:
            wid_q: "queue.Queue[int]" = queue.Queue()
            for wid in range(1, workers + 1):
                wid_q.put(wid)

            def _pool_task(item: Tuple[str, Dict[str, Any], str, int]) -> None:
                wid = wid_q.get()
                try:
                    _exec_item(item, wid)
                finally:
                    wid_q.put(wid)

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_pool_task, it) for it in pending]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()

    results: List[Dict[str, Any]] = []
    for task_label, task in validated:
        p_used = task.get("ticket_prompt") if (prompt_style == "ticket" and task.get("ticket_prompt")) else task.get("prompt", "")
        row: Dict[str, Any] = {
            "id": task["id"],
            "label": task_label,
            "title": task.get("title", ""),
            "prompt": p_used,
            "prod_files": task.get("prod_files", []),
            "baseline": None,
            "treated": None,
        }
        for arm in arms_to_run:
            arm_trials = [
                trial_results_map[(task["id"], arm, t_idx)]
                for t_idx in range(1, num_trials + 1)
                if (task["id"], arm, t_idx) in trial_results_map
            ]
            row[arm] = _aggregate_arm_trials(arm, arm_trials)
        results.append(row)

    if rule_globs:
        rule_coverage = _compute_rule_coverage(validated, rule_globs, results=results)
    rule_conflicts_all: List[Dict[str, Any]] = []
    ht_fired = 0
    ht_blocked = 0
    ht_trials_with_hooks = 0
    ht_rules_counter: collections.Counter[str] = collections.Counter()
    ht_durations: List[float] = []
    for row in results:
        lbl = str(row.get("label") or row.get("id") or "")
        for arm_k in arms_to_run:
            for tt in _arm_trials_list(row.get(arm_k)):
                for excerpt in tt.get("rule_conflicts") or []:
                    rule_conflicts_all.append({
                        "task": lbl,
                        "arm": arm_k,
                        "trial": int(tt.get("trial") or 1),
                        "excerpt": excerpt,
                    })
                if arm_k == "treated":
                    hf = int(tt.get("hooks_fired") or 0)
                    hb = int(tt.get("hooks_blocked") or 0)
                    if hf > 0:
                        ht_trials_with_hooks += 1
                    ht_fired += hf
                    ht_blocked += hb
                    for hr in tt.get("hook_rules_triggered") or []:
                        ht_rules_counter[str(hr)] += 1
                    if tt.get("hook_mean_ms") is not None:
                        ht_durations.append(float(tt["hook_mean_ms"]))
    hook_telemetry = {
        "treated_trials_with_hooks": ht_trials_with_hooks,
        "total_fired": ht_fired,
        "total_blocked": ht_blocked,
        "mean_ms": round(statistics.fmean(ht_durations), 2) if ht_durations else None,
        "rules_triggered": dict(ht_rules_counter),
    }

    scorecard = compute_scorecard(results)
    eval_cost_usd = round(float(scorecard.get("total_cost_usd") or 0.0), 4)
    cal_cost_rounded = round(calibration_cost_usd, 4)
    fair_cost_rounded = round(fairness_cost_usd, 4)
    scorecard["eval_cost_usd"] = eval_cost_usd
    scorecard["calibration_cost_usd"] = cal_cost_rounded
    scorecard["fairness_cost_usd"] = fair_cost_rounded
    scorecard["calibration_runs"] = calibration_runs
    scorecard["total_cost_usd"] = round(eval_cost_usd + cal_cost_rounded + fair_cost_rounded, 4)
    calibration_summary = {
        "runs": calibration_runs,
        "no_edit_runs": calibration_no_edit_runs,
        "duration_sec": round(calibration_duration_sec, 1),
        "cost_usd": cal_cost_rounded,
        "stopped_early_setup": stopped_early_setup,
    }
    full_report = {
        "version": VERSION,
        "run_id": run_id,
        "repo": str(repo),
        "test_cmd": args.test_cmd,
        "setup_cmd": args.setup_cmd,
        "teardown_cmd": args.teardown_cmd,
        "isolation": args.isolation,
        "isolate_claude": args.isolate_claude,
        "workers": workers,
        "resumed": bool(resume_arg),
        "trials": num_trials,
        "prompt_style": prompt_style,
        "calibrate_baseline": calibrate_k,
        "calibration_summary": calibration_summary,
        "fairness_check": use_fairness_check,
        "no_harm": no_harm,
        "budget_stopped": budget_stopped,
        "max_cost_usd": max_cost,
        "warnings": eval_warnings,
        "rule_coverage": rule_coverage,
        "rule_conflicts": rule_conflicts_all,
        "hook_telemetry": hook_telemetry,
        "diffs_dir": str(diffs_dir),
        "transcripts_dir": str(transcripts_dir),
        "allowed_tools": allowed_tools,
        "arms": args.arms,
        "redacted": False,
        "baseline_fingerprint": baseline_fp,
        "treated_fingerprint": treated_fp,
        "skipped": skipped,
        "results": results,
        "scorecard": scorecard,
    }
    redacted_report = _redact_report(full_report)

    write_json(run_dir / "report_unredacted.json", full_report)
    write_json(run_dir / "report.json", redacted_report)
    write_json(state_dir / "runs" / "latest.json", redacted_report)
    write_json(state_dir / "runs" / "latest_unredacted.json", full_report)

    blind_review_res: Optional[Dict[str, Any]] = None
    if run_review_after and args.arms == "both":
        blind_review_res = run_blind_review(
            repo=repo,
            state_dir=state_dir,
            run_id=run_id,
            claude_cmd=args.claude_cmd,
            model=args.model,
            timeout=min(agent_timeout, 300),
        )

    display_report = full_report if args.show_titles else redacted_report
    if args.json:
        out_obj = dict(display_report)
        if blind_review_res is not None:
            out_obj["blind_review"] = blind_review_res
        print(json.dumps(out_obj, indent=2))
    else:
        print(render_scorecard_markdown(display_report))
        if blind_review_res is not None:
            print("")
            print(render_blind_review_markdown(blind_review_res))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: diagnose
# ---------------------------------------------------------------------------

def _active_rules_for_paths(repo: pathlib.Path, paths: Sequence[str]) -> List[str]:
    active: List[str] = []
    rules_dir = repo / HARNESS_RULE_GLOB
    if not rules_dir.is_dir():
        return active
    for rule_file in sorted(rules_dir.glob("*.md")):
        rel = rule_file.relative_to(repo).as_posix()
        fm, _body, err = parse_simple_frontmatter(rule_file.read_text(encoding="utf-8", errors="replace"))
        if err:
            continue
        if not fm or "paths" not in fm:
            active.append(rel)
            continue
        raw_pats = fm["paths"]
        pats = [raw_pats] if isinstance(raw_pats, str) else [str(p) for p in raw_pats]
        if any(glob_matches_any(p, paths) for p in pats):
            active.append(rel)
    return active


def cmd_diagnose(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    want_unredacted = bool(getattr(args, "show_titles", False))
    if args.run_id == "latest":
        cand = state_dir / "runs" / ("latest_unredacted.json" if want_unredacted else "latest.json")
        report_path = cand if cand.is_file() else (state_dir / "runs" / "latest.json")
    else:
        cand = state_dir / "runs" / args.run_id / ("report_unredacted.json" if want_unredacted else "report.json")
        report_path = cand if cand.is_file() else (state_dir / "runs" / args.run_id / "report.json")

    if not report_path.is_file():
        raise RepoGymError(f"Eval report not found at {report_path}", code="NO_REPORT")

    report = read_json(report_path)
    sc = report["scorecard"]
    redacted = not want_unredacted
    items: List[Dict[str, Any]] = []

    for r in report.get("results", []):
        base = r.get("baseline") or {}
        treat = r.get("treated") or {}
        bp = bool(base.get("passed"))
        tp = bool(treat.get("passed"))
        if bp and tp:
            continue
        category = "REGRESSED" if (bp and not tp) else "STILL_FAILING"
        touched = sorted(set((treat.get("files_edited") or []) + (r.get("prod_files") or [])))
        active_rules = _active_rules_for_paths(repo, touched)
        t_conflicts: List[str] = []
        for tt in _arm_trials_list(treat):
            for ex in tt.get("rule_conflicts") or []:
                if ex not in t_conflicts:
                    t_conflicts.append(ex)
        entry: Dict[str, Any] = {
            "id": r.get("label") if redacted else r["id"],
            "category": category,
            "baseline_passed": bp,
            "treated_passed": tp,
            "baseline_turns": base.get("effective_turns", base.get("num_turns")),
            "treated_turns": treat.get("effective_turns", treat.get("num_turns")),
            "baseline_recall": base.get("file_recall"),
            "treated_recall": treat.get("file_recall"),
            "active_rules": active_rules,
            "rule_conflicts": t_conflicts,
            "treated_error_tail": (treat.get("test_log_tail") or treat.get("error") or "")[-400:],
        }
        if not redacted:
            entry["title"] = r.get("title", "")
        items.append(entry)

    payload = {
        "run_id": report["run_id"],
        "verdict": sc["verdict"],
        "redacted": redacted,
        "items": items,
        "guidance": (
            "Refine using GENERAL repository principles only (never add hints for specific holdout tasks). "
            "Prune noisy or conflicting rules in CLAUDE.md / AGENTS.md / .claude/rules/. "
            "Limit to 1 pruning pass; if still REGRESSED, run `repo-gym rollback`."
        ),
    }

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"### repo-gym diagnose (`{payload['run_id']}` — **{payload['verdict']}**)")
        print()
        if not items:
            print("- No regressions or failing tasks to diagnose.")
        for it in items:
            print(f"#### `{it['id']}` — {it['category']}")
            if not redacted and it.get("title"):
                print(f"- Title: {it['title']}")
            print(f"- Baseline: {'PASS' if it['baseline_passed'] else 'FAIL'} (turns={it['baseline_turns']}, recall={it['baseline_recall']}) | Treated: {'PASS' if it['treated_passed'] else 'FAIL'} (turns={it['treated_turns']}, recall={it['treated_recall']})")
            print(f"- Active rules: {', '.join(f'`{r}`' for r in it['active_rules']) or 'none'}")
            if it["treated_error_tail"]:
                snippet = " ".join(it["treated_error_tail"].splitlines()[-4:])[:280]
                print(f"- Error tail: `{snippet}`")
            print()
        print(f"> **Pruning rule:** {payload['guidance']}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: review (Blind A/B Diff Judge)
# ---------------------------------------------------------------------------

def _strip_json_fences(text: str) -> str:
    cleaned = (text or "").strip()
    lines = cleaned.splitlines()
    if lines and lines[0].lstrip().startswith("```") and lines[-1].strip().startswith("```"):
        cleaned = "\n".join(lines[1:-1]).strip()
    return cleaned


def _extract_json_object(text: str, required_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Extract the first valid JSON dict (brace-safe across `{}` inside quoted code strings)."""
    cleaned = _strip_json_fences(text)
    if not cleaned:
        return None
    try:
        whole = json.loads(cleaned)
        if isinstance(whole, dict) and (required_key is None or required_key in whole):
            return whole
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    idx = 0
    length = len(cleaned)
    while idx < length:
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict) and (required_key is None or required_key in obj):
                return obj
            idx = max(brace + 1, end)
        except ValueError:
            idx = brace + 1
    return None


def _parse_review_json(raw_stdout: str) -> Dict[str, Any]:
    parsed = _parse_agent_output(raw_stdout)
    text = (parsed.get("result_text") or raw_stdout or "").strip()
    obj = _extract_json_object(text, required_key="winner")
    if obj is not None:
        w = str(obj.get("winner") or "").upper().strip()
        if w in ("A", "B", "TIE"):
            return {"winner": w, "reason": str(obj.get("reason") or "")[:300], "readable": True}
    return {"winner": "UNREADABLE", "reason": "Unreadable reviewer verdict", "readable": False}


def _detect_cli_providers(claude_cmd: str = "claude") -> Dict[str, Optional[str]]:
    """Detect available CLI model providers (claude, codex, gemini)."""
    claude_path = shutil.which(claude_cmd)
    if not claude_path and pathlib.Path(claude_cmd).is_file():
        claude_path = str(pathlib.Path(claude_cmd).resolve())
    return {
        "claude": claude_path,
        "codex": shutil.which("codex"),
        "gemini": shutil.which("gemini"),
    }


def _resolve_provider_slots(
    count: int,
    claude_cmd: str = "claude",
    providers: Optional[Sequence[str]] = None,
) -> List[Tuple[str, str]]:
    """Resolve a round-robin list of (provider_name, binary_path) slots."""
    total = max(1, int(count))
    if not providers:
        return [("claude", claude_cmd)] * total
    avail = _detect_cli_providers(claude_cmd=claude_cmd)
    req = [p.strip().lower() for p in providers if p and p.strip()]
    if "auto" in req or "all" in req:
        active = [(p, str(avail[p])) for p in ("claude", "codex", "gemini") if avail.get(p)]
    else:
        active = [(p, str(avail[p])) for p in req if avail.get(p)]
    if not active:
        return [("claude", claude_cmd)] * total
    return [active[i % len(active)] for i in range(total)]


def _run_prompt_with_provider(
    provider: str,
    bin_path: str,
    prompt: str,
    cwd: pathlib.Path,
    empty_mcp_path: pathlib.Path,
    model: Optional[str] = None,
    timeout: int = 180,
    disable_tools: bool = True,
    clean_cwd: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run an isolated single-turn read-only prompt on claude, codex, or gemini."""
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)

    def _invoke(target_cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        if provider == "codex":
            cmd = [bin_path, "exec", "--sandbox", "read-only"]
            if model:
                cmd.extend(["-m", model])
            cmd.append(prompt)
            return run_cmd(cmd, cwd=target_cwd, env=env, timeout=timeout)
        if provider == "gemini":
            cmd = [bin_path, "-p", prompt]
            if model:
                cmd.extend(["-m", model])
            return run_cmd(cmd, cwd=target_cwd, env=env, timeout=timeout)
        cmd = [
            bin_path, "-p",
            "--output-format", "json",
            "--no-session-persistence",
            "--setting-sources", "" if clean_cwd else "project,local",
            "--strict-mcp-config",
            "--mcp-config", str(empty_mcp_path),
            "--max-turns", "1",
        ]
        if disable_tools:
            cmd.extend(["--tools", ""])
        if model:
            cmd.extend(["--model", model])
        return run_cmd(cmd, cwd=target_cwd, env=env, timeout=timeout, input_text=prompt)

    if clean_cwd:
        with tempfile.TemporaryDirectory(prefix="repo-gym-isolated-") as tmp_empty:
            return _invoke(pathlib.Path(tmp_empty))
    return _invoke(cwd)


def _check_task_fairness(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    task: Dict[str, Any],
    prompt_style: str,
    claude_cmd: str,
    model: Optional[str],
    empty_mcp_path: pathlib.Path,
    timeout: int = 120,
) -> Dict[str, Any]:
    """Cached single-turn LLM fairness check: does the prompt fairly specify what the sealed tests assert?"""
    cache_path = state_dir / "fairness_cache.json"
    cache: Dict[str, Any] = read_json(cache_path) if cache_path.is_file() else {}
    cache_key = sha256_text(f"{task.get('id', '')}:{task.get('test_patch_sha256', '')}:{prompt_style}")
    if cache_key in cache and isinstance(cache[cache_key], dict):
        cached = dict(cache[cache_key])
        cached["cached"] = True
        cached["cost_usd"] = 0.0
        return cached

    task_prompt = task.get("ticket_prompt") if (prompt_style == "ticket" and task.get("ticket_prompt")) else task.get("prompt", "")
    patch_text = ""
    pp = task.get("test_patch_path")
    if pp and pathlib.Path(str(pp)).is_file():
        patch_text = pathlib.Path(str(pp)).read_text(encoding="utf-8", errors="replace")[:10000]

    eval_prompt = (
        "You are checking whether an automated coding benchmark task is FAIR.\n"
        "Compare the task description below against what the hidden test patch asserts.\n"
        "Rate `FAIR` if a competent engineer reading the task description and existing repo could reasonably satisfy the tests.\n"
        "Rate `UNDERSPECIFIED` ONLY if the tests require exact arbitrary wording, undocumented magic values, or hidden requirements absent from the task description.\n\n"
        'Reply with ONLY a JSON object: {"verdict": "FAIR" | "UNDERSPECIFIED", "reason": "<1 sentence>"}\n\n'
        f"--- TASK DESCRIPTION ---\n{task_prompt[:4000]}\n\n"
        f"--- HIDDEN TEST PATCH ---\n{patch_text}\n"
    )
    cost = 0.0
    for _attempt in range(2):
        proc = _run_prompt_with_provider(
            provider="claude",
            bin_path=claude_cmd,
            prompt=eval_prompt,
            cwd=repo,
            empty_mcp_path=empty_mcp_path,
            model=model,
            timeout=timeout,
            disable_tools=True,
            clean_cwd=True,
        )
        parsed_meta = _parse_agent_output(proc.stdout)
        if parsed_meta.get("cost_usd") is not None:
            cost += float(parsed_meta["cost_usd"])
        text = (parsed_meta.get("result_text") or proc.stdout or "").strip()
        obj = _extract_json_object(text, required_key="verdict") if proc.returncode == 0 else None
        if obj is not None:
            v = str(obj.get("verdict") or "").upper().strip()
            if v in ("FAIR", "UNDERSPECIFIED"):
                reason = str(obj.get("reason") or "")[:240]
                entry = {"verdict": v, "reason": reason}
                cache[cache_key] = entry
                write_json(cache_path, cache)
                return {"verdict": v, "reason": reason, "cost_usd": cost, "cached": False}
    return {
        "verdict": "UNREADABLE",
        "reason": "Unreadable fairness response.",
        "cost_usd": cost,
        "cached": False,
    }


def run_blind_review(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    run_id: str = "latest",
    claude_cmd: str = "claude",
    model: Optional[str] = None,
    timeout: int = 180,
    votes: int = 3,
    workers: int = 3,
    providers: Optional[Sequence[str]] = None,
    max_diff_chars: int = 40000,
) -> Dict[str, Any]:
    """Compare saved baseline vs treated diffs blindly in clean isolated cwd with task context & multi-vote swapping."""
    if run_id == "latest":
        cand = state_dir / "runs" / "latest_unredacted.json"
        report_path = cand if cand.is_file() else (state_dir / "runs" / "latest.json")
    else:
        cand = state_dir / "runs" / run_id / "report_unredacted.json"
        report_path = cand if cand.is_file() else (state_dir / "runs" / run_id / "report.json")
    if not report_path.is_file():
        raise RepoGymError(f"Eval report not found at {report_path}", code="NO_REPORT")

    eff_votes = max(1, int(votes))
    eff_workers = max(1, int(workers))
    eff_max_diff = max(500, int(max_diff_chars))
    slots = _resolve_provider_slots(eff_votes, claude_cmd=claude_cmd, providers=providers)

    report = read_json(report_path)
    actual_run_id = str(report.get("run_id") or run_id)
    run_dir = state_dir / "runs" / actual_run_id
    prompt_style = str(report.get("prompt_style") or "pr")
    empty_mcp_path = state_dir / "empty_mcp.json"
    if not empty_mcp_path.is_file():
        empty_mcp_path.parent.mkdir(parents=True, exist_ok=True)
        empty_mcp_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    # Load task descriptions from holdout.json (only for blind grading, never authoring)
    holdout_prompts: Dict[str, str] = {}
    holdout_path = state_dir / "holdout.json"
    if holdout_path.is_file():
        try:
            ho = read_json(holdout_path)
            for t in ho.get("tasks") or []:
                tid = str(t.get("id") or "")
                if tid:
                    holdout_prompts[tid] = str(
                        t.get("ticket_prompt") if (prompt_style == "ticket" and t.get("ticket_prompt")) else t.get("prompt", "")
                    )
        except Exception:
            holdout_prompts = {}

    pairs: List[Dict[str, Any]] = []
    treated_wins = 0
    baseline_wins = 0
    ties = 0
    unreadable_pairs = 0
    unreadable_votes = 0
    truncated_pairs = 0
    identical_pairs = 0
    total_cost_usd = 0.0

    for row in report.get("results", []):
        task_id = str(row.get("id") or "")
        label = str(row.get("label") or task_id)
        task_prompt = str(row.get("prompt") or holdout_prompts.get(task_id) or row.get("title") or "").strip()
        b_trials = _arm_trials_list(row.get("baseline"))
        t_trials = _arm_trials_list(row.get("treated"))
        for i in range(min(len(b_trials), len(t_trials))):
            bp = b_trials[i].get("diff_path")
            tp = t_trials[i].get("diff_path")
            if not bp or not tp:
                continue
            b_file = pathlib.Path(str(bp))
            t_file = pathlib.Path(str(tp))
            if not b_file.is_file() or not t_file.is_file():
                continue
            b_diff = b_file.read_text(encoding="utf-8", errors="replace")
            t_diff = t_file.read_text(encoding="utf-8", errors="replace")
            if b_diff.strip() == t_diff.strip():
                ties += 1
                identical_pairs += 1
                pairs.append({
                    "label": label,
                    "trial": i + 1,
                    "winner": "TIE",
                    "identical": True,
                    "truncated": False,
                    "baseline_diff_chars": len(b_diff),
                    "treated_diff_chars": len(t_diff),
                    "votes_total": 0,
                    "votes_treated": 0,
                    "votes_baseline": 0,
                    "votes_tie": 0,
                    "votes_unreadable": 0,
                    "position_consistent": None,
                    "vote_details": [],
                    "reason": "Byte-identical diffs",
                })
                continue

            trunc_b = len(b_diff) > eff_max_diff
            trunc_t = len(t_diff) > eff_max_diff
            pair_truncated = trunc_b or trunc_t
            if pair_truncated:
                truncated_pairs += 1
            b_shown = (b_diff[:eff_max_diff] + f"\n... [TRUNCATED: showing {eff_max_diff}/{len(b_diff)} chars]") if trunc_b else b_diff
            t_shown = (t_diff[:eff_max_diff] + f"\n... [TRUNCATED: showing {eff_max_diff}/{len(t_diff)} chars]") if trunc_t else t_diff

            digest = int(sha256_text(f"{actual_run_id}:{task_id}:{i + 1}")[:8], 16)

            def _exec_vote(v_idx: int) -> Dict[str, Any]:
                swap = ((digest + v_idx) % 2) == 1
                diff_a, diff_b = (t_shown, b_shown) if swap else (b_shown, t_shown)
                prov_name, prov_bin = slots[v_idx]
                task_section = f"--- TASK DESCRIPTION ---\n{task_prompt[:4000]}\n\n" if task_prompt else ""
                trunc_note = "Note: One or both diffs are truncated.\n" if pair_truncated else ""
                prompt = (
                    "You are a blind senior code reviewer comparing two anonymous candidate patches (Solution A vs Solution B) "
                    "for the same repository task. Judge task completeness, correctness, adherence to conventions, error handling, edge cases, "
                    "and simplicity. Do NOT assume either is better.\n"
                    f"{trunc_note}\n"
                    "Reply with ONLY a JSON object: {\"winner\": \"A\" | \"B\" | \"TIE\", \"reason\": \"<1 sentence>\"}\n\n"
                    f"{task_section}"
                    f"--- SOLUTION A ---\n{diff_a}\n\n"
                    f"--- SOLUTION B ---\n{diff_b}\n"
                )
                vote_cost = 0.0
                verdict: Dict[str, Any] = {"winner": "UNREADABLE", "reason": "No response", "readable": False}
                for _attempt in range(2):
                    proc = _run_prompt_with_provider(
                        provider=prov_name,
                        bin_path=prov_bin,
                        prompt=prompt,
                        cwd=repo,
                        empty_mcp_path=empty_mcp_path,
                        model=model,
                        timeout=timeout,
                        disable_tools=True,
                        clean_cwd=True,
                    )
                    parsed_meta = _parse_agent_output(proc.stdout)
                    if parsed_meta.get("cost_usd") is not None:
                        vote_cost += float(parsed_meta["cost_usd"])
                    if proc.returncode == 0:
                        verdict = _parse_review_json(proc.stdout)
                        if verdict.get("readable"):
                            break
                    else:
                        verdict = {"winner": "UNREADABLE", "reason": f"Judge exited {proc.returncode}", "readable": False}

                raw_w = verdict["winner"]
                if raw_w == "UNREADABLE":
                    mapped = "UNREADABLE"
                elif raw_w == "TIE":
                    mapped = "TIE"
                elif (raw_w == "A" and swap) or (raw_w == "B" and not swap):
                    mapped = "TREATED"
                else:
                    mapped = "BASELINE"
                return {
                    "vote": v_idx + 1,
                    "provider": prov_name,
                    "swapped": swap,
                    "raw_winner": raw_w,
                    "winner": mapped,
                    "readable": bool(verdict.get("readable")),
                    "reason": verdict["reason"],
                    "cost_usd": vote_cost if vote_cost > 0 else None,
                }

            vote_details: List[Dict[str, Any]] = []
            if eff_workers <= 1 or eff_votes <= 1:
                for v_idx in range(eff_votes):
                    vote_details.append(_exec_vote(v_idx))
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(eff_workers, eff_votes)) as ex:
                    futs = [ex.submit(_exec_vote, v_idx) for v_idx in range(eff_votes)]
                    for fut in futs:
                        vote_details.append(fut.result())

            v_treated = sum(1 for vd in vote_details if vd["winner"] == "TREATED")
            v_baseline = sum(1 for vd in vote_details if vd["winner"] == "BASELINE")
            v_tie = sum(1 for vd in vote_details if vd["winner"] == "TIE")
            v_unreadable = sum(1 for vd in vote_details if vd["winner"] == "UNREADABLE")
            unreadable_votes += v_unreadable
            for vd in vote_details:
                if vd.get("cost_usd") is not None:
                    total_cost_usd += float(vd["cost_usd"])

            valid_votes = eff_votes - v_unreadable
            if valid_votes <= 0:
                pair_winner = "UNREADABLE"
                unreadable_pairs += 1
            else:
                majority = (valid_votes // 2) + 1
                if v_treated > v_baseline and v_treated >= majority:
                    pair_winner = "TREATED"
                    treated_wins += 1
                elif v_baseline > v_treated and v_baseline >= majority:
                    pair_winner = "BASELINE"
                    baseline_wins += 1
                else:
                    pair_winner = "TIE"
                    ties += 1

            pos_consistent: Optional[bool] = None
            if valid_votes >= 2:
                non_swapped = {vd["winner"] for vd in vote_details if not vd["swapped"] and vd["winner"] not in ("TIE", "UNREADABLE")}
                swapped = {vd["winner"] for vd in vote_details if vd["swapped"] and vd["winner"] not in ("TIE", "UNREADABLE")}
                if non_swapped and swapped:
                    pos_consistent = (non_swapped == swapped and len(non_swapped) == 1)
                elif non_swapped or swapped:
                    pos_consistent = False

            winning_reasons = [
                vd["reason"] for vd in vote_details if vd["winner"] == pair_winner and vd["reason"]
            ]
            rep_reason = winning_reasons[0] if winning_reasons else (vote_details[0]["reason"] if vote_details else "")
            pairs.append({
                "label": label,
                "trial": i + 1,
                "winner": pair_winner,
                "identical": False,
                "truncated": pair_truncated,
                "baseline_diff_chars": len(b_diff),
                "treated_diff_chars": len(t_diff),
                "votes_total": eff_votes,
                "votes_treated": v_treated,
                "votes_baseline": v_baseline,
                "votes_tie": v_tie,
                "votes_unreadable": v_unreadable,
                "position_consistent": pos_consistent,
                "vote_details": vote_details,
                "reason": rep_reason,
            })

    review_out = {
        "run_id": actual_run_id,
        "votes_per_pair": eff_votes,
        "max_diff_chars": eff_max_diff,
        "total_cost_usd": round(total_cost_usd, 4),
        "pairs_reviewed": len(pairs),
        "identical_pairs": identical_pairs,
        "truncated_pairs": truncated_pairs,
        "unreadable_pairs": unreadable_pairs,
        "unreadable_votes": unreadable_votes,
        "treated_wins": treated_wins,
        "baseline_wins": baseline_wins,
        "ties": ties,
        "sign_test_p": exact_mcnemar_p(treated_wins, baseline_wins),
        "pairs": pairs,
    }
    write_json(run_dir / "blind_review.json", review_out)
    return review_out


def render_blind_review_markdown(rev: Dict[str, Any]) -> str:
    votes_pp = rev.get("votes_per_pair", 1)
    cost_usd = float(rev.get("total_cost_usd") or 0.0)
    unred = int(rev.get("unreadable_pairs") or 0)
    trunc = int(rev.get("truncated_pairs") or 0)
    unred_s = f" | **Unreadable:** **{unred}**" if unred > 0 else ""
    trunc_s = f" | **Truncated diffs:** {trunc}" if trunc > 0 else ""
    lines = [
        f"### repo-gym review (Blind A/B Diff Judge — `{rev['run_id']}`)",
        "",
        f"- **Pairs reviewed:** {rev['pairs_reviewed']} ({rev['identical_pairs']} byte-identical) | **Votes/pair:** {votes_pp} | **Cost:** `${cost_usd:.4f}`{trunc_s}",
        f"- **Treated wins:** **{rev['treated_wins']}** | **Baseline wins:** **{rev['baseline_wins']}** | **Ties:** **{rev['ties']}**{unred_s} (exact sign test p=`{rev['sign_test_p']}`)",
    ]
    for p in rev.get("pairs", []):
        if p.get("identical"):
            vote_tag = "byte-identical"
        elif p["winner"] == "UNREADABLE":
            vote_tag = f"{p.get('votes_unreadable', 0)}/{p.get('votes_total', votes_pp)} unreadable"
        else:
            vt = p.get("votes_treated", 0)
            vb = p.get("votes_baseline", 0)
            vx = p.get("votes_tie", 0)
            vu = p.get("votes_unreadable", 0)
            tot = p.get("votes_total", votes_pp)
            if p["winner"] == "TREATED" and vt == tot:
                vote_tag = f"{vt}/{tot} votes"
            elif p["winner"] == "BASELINE" and vb == tot:
                vote_tag = f"{vb}/{tot} votes"
            else:
                vote_tag = f"{vt}T/{vb}B/{vx}tie" + (f"/{vu}unred" if vu else "")
            if p.get("position_consistent") is False:
                vote_tag += ", pos-inconsistent"
            if p.get("truncated"):
                vote_tag += ", truncated"
        lines.append(f"- `{p['label']}` (t{p['trial']}): **{p['winner']}** ({vote_tag}) — {p['reason']}")
    return "\n".join(lines)


def cmd_review(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    provs = [p.strip() for p in str(args.providers).split(",") if p.strip()] if getattr(args, "providers", None) else None
    res = run_blind_review(
        repo=repo,
        state_dir=state_dir,
        run_id=str(args.run_id),
        claude_cmd=str(args.claude_cmd),
        model=args.model,
        timeout=int(args.timeout),
        votes=int(getattr(args, "votes", 3) or 3),
        workers=int(getattr(args, "workers", 3) or 3),
        providers=provs,
        max_diff_chars=int(getattr(args, "max_diff_chars", 40000) or 40000),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(render_blind_review_markdown(res))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: synthesize (Offline Multi-Tree Rule Synthesis)
# ---------------------------------------------------------------------------

_SYNTH_SEVERITIES = ("critical", "important", "minor")
_SYNTH_SEV_RANK = {"critical": 0, "important": 1, "minor": 2}
_SYNTH_REC_RANK = {
    "CORE_ADD": 0,
    "KEEP_RARE_CRITICAL": 1,
    "VERIFY_RARE_CRITICAL": 2,
    "OPTIONAL_HYGIENE": 3,
    "LOW_PRIORITY": 4,
    "DROP_NUDGE_BLOAT": 5,
    "DROPPED_BY_CHECKER": 6,
    "DROP_STALE": 7,
    "DROP_OUTDATED_CLAIM": 8,
}

_DEP_ALIASES: Dict[str, Tuple[str, ...]] = {
    "phoenix.liveview": ("phoenix_live_view",),
    "liveview": ("phoenix_live_view",),
    "phoenix": ("phoenix",),
    "ecto": ("ecto", "ecto_sql"),
    "oban": ("oban",),
    "absinthe": ("absinthe",),
    "tesla": ("tesla",),
    "req": ("req",),
    "finch": ("finch",),
    "cachex": ("cachex",),
    "swoosh": ("swoosh",),
    "next.js": ("next",),
    "nextjs": ("next",),
    "nextresponse": ("next",),
    "nextrequest": ("next",),
    "react": ("react",),
    "tailwind": ("tailwindcss",),
    "tailwindcss": ("tailwindcss",),
    "typescript": ("typescript",),
    "prisma": ("prisma", "@prisma/client"),
    "drizzle": ("drizzle-orm",),
    "vitest": ("vitest",),
    "zod": ("zod",),
    "playwright": ("@playwright/test", "playwright"),
    "elixir": ("elixir",),
}

_LIB_CLAIM_CUE_RE = re.compile(
    r"\b(?:doesn'?t\s+support|does\s+not\s+support|not\s+supported|unsupported|limitation|"
    r"workaround|deprecated|removed|defaults?\s+to|by\s+default|bug\s+in|broken\s+in|"
    r"version|upgrade|requires|incompatible)\b|\bv\d+(?:\.\d+)*\b",
    re.IGNORECASE,
)


def extract_installed_deps(repo: pathlib.Path) -> Dict[str, Any]:
    """Extract resolved library and runtime versions from lockfiles/manifests (stdlib only)."""
    packages: Dict[str, str] = {}
    runtimes: Dict[str, str] = {}
    sources: List[str] = []

    def _read_txt(p: pathlib.Path) -> str:
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    # 1. Elixir: mix.lock (exact) then mix.exs (fallback + runtime)
    mix_lock = repo / "mix.lock"
    if mix_lock.is_file():
        sources.append("mix.lock")
        ml_txt = _read_txt(mix_lock)
        for m in re.finditer(r'"([a-z0-9_]+)"\s*:\s*\{:hex,\s*:[a-z0-9_]+,\s*"([^"]+)"', ml_txt):
            packages[m.group(1)] = m.group(2)
    mix_exs = repo / "mix.exs"
    if mix_exs.is_file():
        sources.append("mix.exs")
        me_txt = _read_txt(mix_exs)
        em = re.search(r'\belixir\s*:\s*"([^"]+)"', me_txt)
        if em:
            runtimes["elixir"] = em.group(1)
        for m in re.finditer(r'\{:([a-z0-9_]+)\s*,\s*"([^"]+)"', me_txt):
            packages.setdefault(m.group(1), m.group(2).lstrip("~> ").strip())

    # 2. JS/TS: package.json baseline, overridden by package-lock.json / pnpm-lock.yaml / yarn.lock
    pkg_json = repo / "package.json"
    if pkg_json.is_file():
        sources.append("package.json")
        try:
            pdata = json.loads(_read_txt(pkg_json))
            for sec in ("dependencies", "devDependencies", "peerDependencies"):
                sec_map = pdata.get(sec)
                if isinstance(sec_map, dict):
                    for k, v in sec_map.items():
                        if isinstance(v, str):
                            packages.setdefault(str(k), v.lstrip("^~>=< ").strip())
            eng = pdata.get("engines")
            if isinstance(eng, dict) and isinstance(eng.get("node"), str):
                runtimes.setdefault("node", eng["node"])
        except ValueError:
            pass

    pkg_lock = repo / "package-lock.json"
    if pkg_lock.is_file():
        sources.append("package-lock.json")
        try:
            ldata = json.loads(_read_txt(pkg_lock))
            lpkgs = ldata.get("packages")
            if isinstance(lpkgs, dict):
                for key, info in lpkgs.items():
                    if not isinstance(info, dict) or not info.get("version"):
                        continue
                    if key.startswith("node_modules/") and key.count("node_modules/") == 1:
                        name = key[len("node_modules/"):]
                        packages[name] = str(info["version"])
            ldeps = ldata.get("dependencies")
            if isinstance(ldeps, dict):
                for name, info in ldeps.items():
                    if isinstance(info, dict) and info.get("version"):
                        packages[str(name)] = str(info["version"])
        except ValueError:
            pass

    pnpm_lock = repo / "pnpm-lock.yaml"
    if pnpm_lock.is_file():
        sources.append("pnpm-lock.yaml")
        pl_txt = _read_txt(pnpm_lock)
        cur_pkg: Optional[str] = None
        for ln in pl_txt.splitlines():
            pm = re.match(r"^\s{2,6}'?(@?[A-Za-z0-9_./-]+)'?:\s*$", ln)
            if pm:
                cur_pkg = pm.group(1)
                continue
            vm = re.match(r"^\s{4,10}version:\s*'?([0-9]+\.[0-9A-Za-z._-]+)", ln)
            if vm and cur_pkg:
                packages[cur_pkg] = vm.group(1)
                cur_pkg = None

    yarn_lock = repo / "yarn.lock"
    if yarn_lock.is_file():
        sources.append("yarn.lock")
        yl_txt = _read_txt(yarn_lock)
        cur_name: Optional[str] = None
        for ln in yl_txt.splitlines():
            hm = re.match(r'^"?(@?[^@"\s:]+)@', ln)
            if hm and not ln.startswith(" "):
                cur_name = hm.group(1)
                continue
            vm = re.match(r'^\s+version\s+"?([^"\s]+)"?', ln)
            if vm and cur_name:
                packages[cur_name] = vm.group(1)
                cur_name = None

    # 3. Python / Go / Rust / .tool-versions
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        sources.append("pyproject.toml")
        py_txt = _read_txt(pyproject)
        rm = re.search(r'requires-python\s*=\s*"([^"]+)"', py_txt)
        if rm:
            runtimes.setdefault("python", rm.group(1))
        for m in re.finditer(r'"([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:==|>=|~=)\s*([0-9][0-9A-Za-z._-]*)"', py_txt):
            packages.setdefault(m.group(1).lower(), m.group(2))

    go_mod = repo / "go.mod"
    if go_mod.is_file():
        sources.append("go.mod")
        gm_txt = _read_txt(go_mod)
        gm_v = re.search(r"^go\s+(\d+\.\d+(?:\.\d+)?)", gm_txt, re.MULTILINE)
        if gm_v:
            runtimes.setdefault("go", gm_v.group(1))
        for m in re.finditer(r"^\s*(?:require\s+)?([A-Za-z0-9._/-]+)\s+(v\d+\.\d+\.\d+[^\s]*)", gm_txt, re.MULTILINE):
            packages.setdefault(m.group(1), m.group(2))

    cargo_toml = repo / "Cargo.toml"
    if cargo_toml.is_file():
        sources.append("Cargo.toml")
        ct_txt = _read_txt(cargo_toml)
        for m in re.finditer(r'^([A-Za-z0-9_-]+)\s*=\s*"([^"]+)"', ct_txt, re.MULTILINE):
            packages.setdefault(m.group(1), m.group(2))

    tool_vers = repo / ".tool-versions"
    if tool_vers.is_file():
        sources.append(".tool-versions")
        for ln in _read_txt(tool_vers).splitlines():
            s = ln.split("#", 1)[0].strip()
            parts = s.split()
            if len(parts) >= 2:
                runtimes[parts[0].lower()] = parts[1]

    return {"packages": packages, "runtimes": runtimes, "sources": sources}


def match_rule_installed_deps(rule_text: str, installed_deps: Dict[str, Any]) -> Dict[str, str]:
    """Return {pkg_or_runtime: version} for installed libraries/runtimes referenced in rule_text."""
    pkgs: Dict[str, str] = installed_deps.get("packages") or {}
    runtimes: Dict[str, str] = installed_deps.get("runtimes") or {}
    if not pkgs and not runtimes:
        return {}
    blob = (rule_text or "").lower()
    matched: Dict[str, str] = {}

    for alias, targets in _DEP_ALIASES.items():
        if re.search(rf"(?<![a-z0-9_]){re.escape(alias)}(?![a-z0-9_])", blob):
            for t in targets:
                if t in pkgs:
                    matched[t] = pkgs[t]
                elif t in runtimes:
                    matched[t] = runtimes[t]

    for name, ver in pkgs.items():
        if name in matched:
            continue
        nl = name.lower()
        if len(nl) < 3 and not nl.startswith("@"):
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(nl)}(?![a-z0-9_])", blob):
            matched[name] = ver

    for rname, rver in runtimes.items():
        if rname in matched:
            continue
        rl = rname.lower()
        if len(rl) >= 3 and re.search(rf"(?<![a-z0-9_]){re.escape(rl)}(?![a-z0-9_])", blob):
            matched[rname] = rver

    return dict(sorted(matched.items()))


def _read_installed_dep_doc(repo: pathlib.Path, pkg: str, max_chars: int = 1200) -> str:
    candidates = [
        repo / "deps" / pkg / "README.md",
        repo / "deps" / pkg / "CHANGELOG.md",
        repo / "node_modules" / pkg / "README.md",
    ]
    for c in candidates:
        if c.is_file():
            try:
                return c.read_text(encoding="utf-8", errors="replace")[:max_chars]
            except OSError:
                continue
    return ""


def _verify_library_claims(
    repo: pathlib.Path,
    clusters: List[Dict[str, Any]],
    installed_deps: Dict[str, Any],
    empty_mcp_path: pathlib.Path,
    claude_cmd: str,
    model: Optional[str],
    timeout: int,
) -> float:
    """Verify library/runtime claims in CORE_ADD and KEEP_RARE_CRITICAL clusters against installed versions."""
    targets: List[Dict[str, Any]] = []
    for c in clusters:
        blob = f"{c.get('title', '')} {c.get('rule', '')} {' '.join(c.get('symbols') or [])}"
        matched = match_rule_installed_deps(blob, installed_deps)
        c["dep_versions_matched"] = matched
        c.setdefault("claim_verdict", None)
        c.setdefault("claim_reason", "")
        if c.get("recommendation") in ("CORE_ADD", "KEEP_RARE_CRITICAL") and matched:
            targets.append(c)
    targets = targets[:15]
    if not targets:
        return 0.0

    blocks: List[str] = []
    for c in targets:
        dep_lines = ", ".join(f"{k}=={v}" for k, v in (c.get("dep_versions_matched") or {}).items())
        doc_snips: List[str] = []
        for pkg in list((c.get("dep_versions_matched") or {}).keys())[:2]:
            doc = _read_installed_dep_doc(repo, pkg, max_chars=800)
            if doc:
                doc_snips.append(f"  Installed `{pkg}` doc excerpt:\n  {doc[:600]}")
        blocks.append(
            f"- ID: {c['id']}\n"
            f"  Agreement: {c.get('support_count', 0)}/{c.get('total_trees', 0)}\n"
            f"  Title: {c['title']}\n"
            f"  Rule: {c['rule']}\n"
            f"  Installed versions at HEAD: {dep_lines}\n"
            + ("\n".join(doc_snips) + "\n" if doc_snips else "")
        )

    prompt = (
        "You are fact-checking repository coding rules against the EXACT installed library/runtime versions at HEAD.\n"
        "IMPORTANT: High agreement across synthesis passes only reflects older PR comments — agreement does NOT mean "
        "a claim about a library is still true today.\n"
        "For each rule, reply with one verdict:\n"
        '- "verified": the claim/rule is still true for the installed version.\n'
        '- "outdated_claim": the claim is false, obsolete, or already fixed/supported in the installed version.\n'
        '- "unverifiable": you cannot confirm either way without external docs.\n'
        "Reply with ONLY a JSON array of objects:\n"
        '[{"id": "R01", "verdict": "verified" | "outdated_claim" | "unverifiable", "reason": "<1 sentence>"}]\n\n'
        + "\n".join(blocks)
    )
    proc = _run_prompt_with_provider(
        provider="claude",
        bin_path=claude_cmd,
        prompt=prompt,
        cwd=repo,
        empty_mcp_path=empty_mcp_path,
        model=model,
        timeout=min(timeout, 120),
        disable_tools=True,
        clean_cwd=True,
    )
    parsed_meta = _parse_agent_output(proc.stdout)
    cost = float(parsed_meta.get("cost_usd") or 0.0)
    text = (parsed_meta.get("result_text") or proc.stdout or "").strip()
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith("```") and lines[-1].strip().startswith("```"):
        text = "\n".join(lines[1:-1]).strip()
    verdicts: List[Any] = []
    try:
        loaded = json.loads(text)
        if isinstance(loaded, list):
            verdicts = loaded
    except ValueError:
        m = re.search(r"\[[\s\S]*\]", text)
        if m:
            try:
                loaded = json.loads(m.group(0))
                if isinstance(loaded, list):
                    verdicts = loaded
            except ValueError:
                verdicts = []

    by_id = {c["id"]: c for c in targets}
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        cid = str(v.get("id") or "").strip()
        if cid not in by_id:
            continue
        raw_v = str(v.get("verdict") or "").strip().lower()
        reason = str(v.get("reason") or "")[:240]
        by_id[cid]["claim_reason"] = reason
        if raw_v == "verified":
            by_id[cid]["claim_verdict"] = "verified"
        elif raw_v == "outdated_claim":
            by_id[cid]["claim_verdict"] = "outdated_claim"
            by_id[cid]["recommendation"] = "DROP_OUTDATED_CLAIM"
        else:
            by_id[cid]["claim_verdict"] = "unverifiable"
    return cost


def _norm_synth_severity(raw: Any) -> str:
    s = str(raw or "important").strip().lower()
    if s in _SYNTH_SEVERITIES:
        return s
    if s in ("blocker", "high", "severe"):
        return "critical"
    if s in ("low", "nit", "style"):
        return "minor"
    return "important"


def _parse_synthesized_rules_json(raw_stdout: str) -> List[Dict[str, Any]]:
    """Parse structured candidate rules JSON array/JSONL from a synthesis tree output."""
    parsed = _parse_agent_output(raw_stdout)
    text = (parsed.get("result_text") or raw_stdout or "").strip()
    if not text:
        return []
    # Strip outer markdown code fences if present
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith("```") and lines[-1].strip().startswith("```"):
        text = "\n".join(lines[1:-1]).strip()

    raw_items: List[Any] = []
    try:
        loaded = json.loads(text)
        if isinstance(loaded, list):
            raw_items = loaded
        elif isinstance(loaded, dict) and isinstance(loaded.get("rules"), list):
            raw_items = loaded["rules"]
    except ValueError:
        m = re.search(r"\[[\s\S]*\]", text)
        if m:
            try:
                loaded = json.loads(m.group(0))
                if isinstance(loaded, list):
                    raw_items = loaded
            except ValueError:
                raw_items = []
        if not raw_items:
            for ln in text.splitlines():
                s = ln.strip()
                if s.startswith("{") and s.endswith("}"):
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            raw_items.append(obj)
                    except ValueError:
                        continue

    out: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        rule = str(item.get("rule") or item.get("detail") or "").strip()
        if not title and not rule:
            continue
        if not title:
            title = rule[:80]
        if not rule:
            rule = title
        raw_paths = item.get("paths")
        if isinstance(raw_paths, str):
            paths = [raw_paths.strip()] if raw_paths.strip() else []
        elif isinstance(raw_paths, list):
            paths = [str(p).strip() for p in raw_paths if str(p).strip()]
        else:
            paths = []
        raw_syms = item.get("symbols")
        if isinstance(raw_syms, str):
            syms = [raw_syms.strip()] if raw_syms.strip() else []
        elif isinstance(raw_syms, list):
            syms = [str(s).strip() for s in raw_syms if str(s).strip()]
        else:
            syms = []
        out.append({
            "title": title[:160],
            "rule": rule[:600],
            "paths": paths[:10],
            "symbols": syms[:10],
            "severity": _norm_synth_severity(item.get("severity")),
            "evidence": str(item.get("evidence") or "")[:300],
        })
    return out


def _rule_tokens(rule_obj: Dict[str, Any]) -> Set[str]:
    text = f"{rule_obj.get('title', '')} {rule_obj.get('rule', '')}"
    return {
        t.lower()
        for t in WORD_TOKEN_RE.findall(text)
        if len(t) >= 3 and t.lower() not in STOP_TOKENS
    }


def verify_candidate_rule_against_head(
    repo: pathlib.Path,
    rule_obj: Dict[str, Any],
    tracked: Sequence[str],
    sym_index: Dict[str, Any],
) -> Dict[str, Any]:
    """Verify a candidate rule's paths/globs and symbol references against HEAD."""
    tracked_set = set(tracked)
    all_symbols: Set[str] = sym_index.get("symbols") or set()
    all_modules: Set[str] = sym_index.get("modules") or set()
    dead_globs: List[str] = []
    stale_refs: List[str] = []
    verified_refs: List[str] = []

    for pat in rule_obj.get("paths") or []:
        norm_pat = pat.replace("\\", "/").lstrip("./")
        if not norm_pat:
            continue
        if tracked:
            if path_exists_in_repo(norm_pat, repo, tracked, tracked_set):
                verified_refs.append(norm_pat)
            else:
                dead_globs.append(norm_pat)
        elif (repo / norm_pat.rstrip("/")).exists():
            verified_refs.append(norm_pat)

    path_refs, sym_refs = extract_harness_code_refs(f"{rule_obj.get('title', '')}\n{rule_obj.get('rule', '')}")
    for pr in path_refs:
        norm_pr = pr.replace("\\", "/").lstrip("./")
        if path_exists_in_repo(norm_pr, repo, tracked, tracked_set):
            if norm_pr not in verified_refs:
                verified_refs.append(norm_pr)
        else:
            if norm_pr not in stale_refs:
                stale_refs.append(norm_pr)

    explicit_syms = list(rule_obj.get("symbols") or []) + sym_refs
    for sym in explicit_syms:
        clean = sym.strip().strip("`")
        if not clean:
            continue
        base_sym = clean.split("/")[0].rstrip("()")
        if base_sym in IGNORED_SYMBOL_NAMES or base_sym.split(".")[0] in IGNORED_SYMBOL_NAMES:
            continue
        if base_sym in all_symbols or base_sym in all_modules or base_sym.split(".")[-1] in all_symbols:
            if base_sym not in verified_refs:
                verified_refs.append(base_sym)
        elif clean in rule_obj.get("symbols", []):
            if clean not in stale_refs:
                stale_refs.append(clean)

    grounded_ok = (len(dead_globs) == 0 and len(stale_refs) == 0)
    return {
        "grounded_ok": grounded_ok,
        "dead_globs": dead_globs,
        "stale_refs": stale_refs,
        "verified_refs": verified_refs[:10],
    }


def merge_synthesized_rules(
    tree_runs: Sequence[Dict[str, Any]],
    repo: pathlib.Path,
    tracked: Sequence[str],
    sym_index: Dict[str, Any],
    rare_share: float = 0.34,
) -> Dict[str, Any]:
    """Deterministically cluster candidate rules across isolated trees and rank by Agreement x Severity."""
    valid_runs = [r for r in tree_runs if r.get("ok")]
    total_trees = len(valid_runs)
    total_from_scratch = sum(1 for r in valid_runs if r.get("prompt_mode") == "from_scratch")
    total_review = sum(1 for r in valid_runs if r.get("prompt_mode") == "review")
    distinct_providers_used = sorted({str(r.get("provider") or "claude") for r in valid_runs})

    raw_clusters: List[Dict[str, Any]] = []
    for run in valid_runs:
        tree_id = str(run.get("tree_id") or "")
        pmode = str(run.get("prompt_mode") or "from_scratch")
        prov = str(run.get("provider") or "claude")
        for robj in run.get("rules") or []:
            toks = _rule_tokens(robj)
            r_paths = set(robj.get("paths") or [])
            matched: Optional[Dict[str, Any]] = None
            best_score = 0.0
            for cl in raw_clusters:
                c_toks = cl["tokens"]
                if not toks or not c_toks:
                    continue
                inter = len(toks & c_toks)
                if inter == 0:
                    continue
                union = len(toks | c_toks)
                jacc = inter / float(union)
                overlap = inter / float(min(len(toks), len(c_toks)))
                c_paths = set(cl["paths"])
                paths_compat = (not r_paths) or (not c_paths) or bool(r_paths & c_paths)
                if (jacc >= 0.35 or overlap >= 0.55) and (paths_compat or jacc >= 0.55):
                    score = max(jacc, overlap)
                    if score > best_score:
                        best_score = score
                        matched = cl

            if matched is None:
                raw_clusters.append({
                    "title": robj["title"],
                    "rule": robj["rule"],
                    "tokens": set(toks),
                    "paths": list(robj.get("paths") or []),
                    "symbols": list(robj.get("symbols") or []),
                    "evidences": [robj["evidence"]] if robj.get("evidence") else [],
                    "max_severity": robj["severity"],
                    "severity_votes": collections.Counter([robj["severity"]]),
                    "tree_ids": {tree_id} if tree_id else set(),
                    "from_scratch_trees": {tree_id} if (tree_id and pmode == "from_scratch") else set(),
                    "review_trees": {tree_id} if (tree_id and pmode == "review") else set(),
                    "providers": {prov},
                })
            else:
                matched["tokens"].update(toks)
                for p in robj.get("paths") or []:
                    if p not in matched["paths"]:
                        matched["paths"].append(p)
                for s in robj.get("symbols") or []:
                    if s not in matched["symbols"]:
                        matched["symbols"].append(s)
                ev = robj.get("evidence") or ""
                if ev and ev not in matched["evidences"] and len(matched["evidences"]) < 5:
                    matched["evidences"].append(ev)
                sev = robj["severity"]
                matched["severity_votes"][sev] += 1
                if _SYNTH_SEV_RANK[sev] < _SYNTH_SEV_RANK[matched["max_severity"]]:
                    matched["max_severity"] = sev
                    matched["title"] = robj["title"]
                    matched["rule"] = robj["rule"]
                if tree_id:
                    matched["tree_ids"].add(tree_id)
                    if pmode == "from_scratch":
                        matched["from_scratch_trees"].add(tree_id)
                    else:
                        matched["review_trees"].add(tree_id)
                matched["providers"].add(prov)

    clusters: List[Dict[str, Any]] = []
    for idx, cl in enumerate(raw_clusters, start=1):
        support_count = len(cl["tree_ids"])
        fs_count = len(cl["from_scratch_trees"])
        rv_count = len(cl["review_trees"])
        support_ratio = round(support_count / float(max(1, total_trees)), 3)
        provs = sorted(cl["providers"])
        is_rare = (support_ratio <= rare_share) or (
            total_trees >= 2 and len(distinct_providers_used) >= 2 and len(provs) == 1
        )
        review_only = (total_from_scratch > 0 and fs_count == 0 and rv_count > 0)
        max_sev = cl["max_severity"]
        grounding = verify_candidate_rule_against_head(
            repo,
            {"title": cl["title"], "rule": cl["rule"], "paths": cl["paths"], "symbols": cl["symbols"]},
            tracked,
            sym_index,
        )
        if not grounding["grounded_ok"]:
            rec = "DROP_STALE"
        elif review_only and max_sev == "minor":
            rec = "DROP_NUDGE_BLOAT"
        elif (not is_rare) and max_sev in ("critical", "important"):
            rec = "CORE_ADD"
        elif is_rare and max_sev == "critical":
            rec = "VERIFY_RARE_CRITICAL"
        elif (not is_rare) and max_sev == "minor":
            rec = "OPTIONAL_HYGIENE"
        else:
            rec = "LOW_PRIORITY"

        clusters.append({
            "id": f"R{idx:02d}",
            "title": cl["title"],
            "rule": cl["rule"],
            "paths": cl["paths"],
            "symbols": cl["symbols"],
            "evidences": cl["evidences"],
            "max_severity": max_sev,
            "critical_votes": int(cl["severity_votes"].get("critical", 0)),
            "important_votes": int(cl["severity_votes"].get("important", 0)),
            "minor_votes": int(cl["severity_votes"].get("minor", 0)),
            "support_count": support_count,
            "total_trees": total_trees,
            "support_ratio": support_ratio,
            "from_scratch_count": fs_count,
            "total_from_scratch": total_from_scratch,
            "review_count": rv_count,
            "total_review": total_review,
            "providers": provs,
            "is_rare": is_rare,
            "review_only": review_only,
            "grounding": grounding,
            "recommendation": rec,
            "checker_verdict": None,
            "checker_reason": "",
        })

    clusters.sort(
        key=lambda c: (
            _SYNTH_REC_RANK.get(c["recommendation"], 9),
            -c["support_count"],
            c["title"],
        )
    )
    return {
        "total_trees": total_trees,
        "total_from_scratch": total_from_scratch,
        "total_review": total_review,
        "providers_used": distinct_providers_used,
        "clusters": clusters,
    }


def _check_rare_critical_candidates(
    repo: pathlib.Path,
    clusters: List[Dict[str, Any]],
    empty_mcp_path: pathlib.Path,
    claude_cmd: str,
    model: Optional[str],
    timeout: int,
) -> float:
    """Ask a source-grounded checker to keep/drop VERIFY_RARE_CRITICAL candidates without majority-bias."""
    targets = [c for c in clusters if c.get("recommendation") == "VERIFY_RARE_CRITICAL"][:10]
    if not targets:
        return 0.0

    items_block: List[str] = []
    for c in targets:
        snippet_parts: List[str] = []
        for rel in (c.get("paths") or [])[:2]:
            p = repo / rel
            if p.is_file():
                try:
                    snippet_parts.append(f"  File `{rel}` (top lines):\n  " + "\n  ".join(p.read_text(encoding="utf-8", errors="ignore").splitlines()[:20]))
                except OSError:
                    continue
        items_block.append(
            f"- ID: {c['id']}\n"
            f"  Title: {c['title']}\n"
            f"  Rule: {c['rule']}\n"
            f"  Paths: {', '.join(c.get('paths') or []) or '(global)'}\n"
            + ("\n".join(snippet_parts) + "\n" if snippet_parts else "")
        )

    prompt = (
        "You are verifying RARE + CRITICAL repository rule candidates against the live repository.\n"
        "Rare does NOT mean wrong — subtle edge cases and footguns are often caught by only one tree.\n"
        "Vote `keep` if valid and worth remembering; vote `drop` only if `wrong`, `out_of_scope`, `duplicate`, or `weak`.\n"
        "Reply with ONLY a JSON array of objects: "
        '[{"id": "R01", "verdict": "keep" | "drop", "reason": "<1 sentence>"}]\n\n'
        + "\n".join(items_block)
    )
    proc = _run_prompt_with_provider(
        provider="claude",
        bin_path=claude_cmd,
        prompt=prompt,
        cwd=repo,
        empty_mcp_path=empty_mcp_path,
        model=model,
        timeout=timeout,
    )
    parsed_meta = _parse_agent_output(proc.stdout)
    cost = float(parsed_meta.get("cost_usd") or 0.0)
    text = (parsed_meta.get("result_text") or proc.stdout or "").strip()
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith("```") and lines[-1].strip().startswith("```"):
        text = "\n".join(lines[1:-1]).strip()

    verdicts: List[Any] = []
    try:
        loaded = json.loads(text)
        if isinstance(loaded, list):
            verdicts = loaded
    except ValueError:
        m = re.search(r"\[[\s\S]*\]", text)
        if m:
            try:
                loaded = json.loads(m.group(0))
                if isinstance(loaded, list):
                    verdicts = loaded
            except ValueError:
                verdicts = []

    by_id = {c["id"]: c for c in targets}
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        cid = str(v.get("id") or "").strip()
        if cid not in by_id:
            continue
        raw_v = str(v.get("verdict") or "").strip().lower()
        reason = str(v.get("reason") or "")[:240]
        if raw_v == "keep":
            by_id[cid]["checker_verdict"] = "kept"
            by_id[cid]["checker_reason"] = reason
            by_id[cid]["recommendation"] = "KEEP_RARE_CRITICAL"
        elif raw_v == "drop":
            by_id[cid]["checker_verdict"] = "dropped"
            by_id[cid]["checker_reason"] = reason
            by_id[cid]["recommendation"] = "DROPPED_BY_CHECKER"
        else:
            by_id[cid]["checker_verdict"] = "disputed"
            by_id[cid]["checker_reason"] = reason
    return cost


def _load_comment_slices(state_dir: pathlib.Path, num_trees: int, per_slice: int = 20) -> List[List[str]]:
    path = state_dir / "train_review_comments.jsonl"
    if not path.is_file():
        return [[] for _ in range(max(1, num_trees))]
    rows: List[str] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            sub = obj.get("subsystem") or ""
            body = " ".join(str(obj.get("body") or "").split())[:220]
            if body:
                rows.append(f"[{sub}] {body}")
    except OSError:
        return [[] for _ in range(max(1, num_trees))]
    if not rows:
        return [[] for _ in range(max(1, num_trees))]
    slices: List[List[str]] = []
    for t_idx in range(max(1, num_trees)):
        picked = [rows[i] for i in range(t_idx, len(rows), max(1, num_trees))][:per_slice]
        slices.append(picked)
    return slices


def run_synthesize(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    trees: int = 6,
    workers: int = 3,
    mode: str = "dual",
    providers: Optional[Sequence[str]] = None,
    claude_cmd: str = "claude",
    model: Optional[str] = None,
    timeout: int = 180,
    check_rare: bool = True,
    verify_claims: bool = True,
) -> Dict[str, Any]:
    """Run an offline multi-tree rule synthesis forest over train_digest.md (never reads holdout)."""
    digest_path = state_dir / "train_digest.md"
    if not digest_path.is_file():
        raise RepoGymError(f"Training digest not found at {digest_path}. Run `repo-gym mine` first.", code="NO_TRAIN_DIGEST")

    digest_text = digest_path.read_text(encoding="utf-8", errors="replace")[:20000]
    learnings_idx_path = state_dir / "filtered_learnings_index.md"
    learnings_text = learnings_idx_path.read_text(encoding="utf-8", errors="replace")[:8000] if learnings_idx_path.is_file() else ""
    installed_deps = extract_installed_deps(repo)
    dep_items: List[str] = [f"{k}=={v}" for k, v in sorted((installed_deps.get("runtimes") or {}).items())]
    dep_items.extend(f"{k}=={v}" for k, v in sorted((installed_deps.get("packages") or {}).items())[:40])
    deps_summary_block = ", ".join(dep_items)
    harness_files = collect_harness_files(repo)
    existing_harness_text = ""
    if harness_files:
        chunks = [f"### {rel}\n{raw.decode('utf-8', errors='replace')[:2000]}" for rel, raw in sorted(harness_files.items())[:8]]
        existing_harness_text = "\n\n".join(chunks)

    eff_trees = max(1, int(trees))
    eff_workers = max(1, int(workers))
    if mode == "dual" and harness_files and eff_trees >= 2:
        n_scratch = eff_trees // 2
        prompt_modes = ["from_scratch"] * n_scratch + ["review"] * (eff_trees - n_scratch)
    elif mode == "review" and harness_files:
        prompt_modes = ["review"] * eff_trees
    else:
        prompt_modes = ["from_scratch"] * eff_trees

    slots = _resolve_provider_slots(eff_trees, claude_cmd=claude_cmd, providers=providers)
    comment_slices = _load_comment_slices(state_dir, eff_trees, per_slice=20)

    synth_dir = state_dir / "synthesis"
    raw_dir = synth_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    empty_mcp_path = state_dir / "empty_mcp.json"
    if not empty_mcp_path.is_file():
        empty_mcp_path.parent.mkdir(parents=True, exist_ok=True)
        empty_mcp_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    def _exec_tree(idx: int) -> Dict[str, Any]:
        pmode = prompt_modes[idx]
        prov_name, prov_bin = slots[idx]
        tree_id = f"{prov_name}-{pmode}-{idx + 1}"
        slice_block = "\n".join(f"- {ln}" for ln in comment_slices[idx]) if comment_slices[idx] else "(none)"
        header = (
            "You are synthesizing concise, high-signal repository coding rules for CLAUDE.md / .claude/rules/.\n"
            "Do NOT suggest generic style fluff. Focus on concrete repo-specific invariants, traps, and recurring review findings.\n"
        )
        if pmode == "review" and existing_harness_text:
            header += (
                "Compare the training history against the EXISTING harness below and propose only rules that fill genuine gaps.\n\n"
                f"## Existing Harness\n{existing_harness_text}\n\n"
            )
        else:
            header += "Work FROM SCRATCH using only the training history below (ignore any existing CLAUDE.md).\n\n"

        prompt = (
            header
            + f"## Training Digest\n{digest_text}\n\n"
            + (f"## Installed Library & Runtime Versions at HEAD\n{deps_summary_block}\n\n" if deps_summary_block else "")
            + (f"## Filtered Learnings Index\n{learnings_text}\n\n" if learnings_text else "")
            + f"## Review Comment Sample (slice {idx + 1}/{eff_trees})\n{slice_block}\n\n"
            + "Reply with ONLY a JSON array of objects:\n"
            + '[{"title": "<short name>", "rule": "<concise actionable rule>", "paths": ["src/..."], '
            + '"symbols": ["OptionalSymbol"], "severity": "critical" | "important" | "minor", "evidence": "<why>"}]\n'
        )
        proc = _run_prompt_with_provider(
            provider=prov_name,
            bin_path=prov_bin,
            prompt=prompt,
            cwd=repo,
            empty_mcp_path=empty_mcp_path,
            model=model,
            timeout=timeout,
        )
        parsed_meta = _parse_agent_output(proc.stdout)
        rules = _parse_synthesized_rules_json(proc.stdout) if proc.returncode == 0 else []
        ok = proc.returncode == 0 and (len(rules) > 0 or bool((proc.stdout or "").strip()))
        rec = {
            "tree_id": tree_id,
            "prompt_mode": pmode,
            "provider": prov_name,
            "ok": ok,
            "exit_code": proc.returncode,
            "cost_usd": parsed_meta.get("cost_usd"),
            "rules": rules,
        }
        write_json(raw_dir / f"{tree_id}.json", rec)
        return rec

    tree_runs: List[Dict[str, Any]] = []
    if eff_workers <= 1 or eff_trees <= 1:
        for idx in range(eff_trees):
            tree_runs.append(_exec_tree(idx))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(eff_workers, eff_trees)) as ex:
            futs = [ex.submit(_exec_tree, idx) for idx in range(eff_trees)]
            for fut in futs:
                tree_runs.append(fut.result())

    tracked = git_tracked_files(repo)
    sym_index = build_head_symbol_index(repo, tracked)
    merged = merge_synthesized_rules(tree_runs, repo, tracked, sym_index)
    checker_cost = 0.0
    if check_rare:
        checker_cost += _check_rare_critical_candidates(
            repo=repo,
            clusters=merged["clusters"],
            empty_mcp_path=empty_mcp_path,
            claude_cmd=claude_cmd,
            model=model,
            timeout=timeout,
        )
    if verify_claims:
        checker_cost += _verify_library_claims(
            repo=repo,
            clusters=merged["clusters"],
            installed_deps=installed_deps,
            empty_mcp_path=empty_mcp_path,
            claude_cmd=claude_cmd,
            model=model,
            timeout=timeout,
        )
    else:
        for c in merged["clusters"]:
            blob = f"{c.get('title', '')} {c.get('rule', '')} {' '.join(c.get('symbols') or [])}"
            c["dep_versions_matched"] = match_rule_installed_deps(blob, installed_deps)
    merged["clusters"].sort(
        key=lambda c: (
            _SYNTH_REC_RANK.get(c["recommendation"], 9),
            -c["support_count"],
            c["title"],
        )
    )

    total_cost = checker_cost + sum(float(r["cost_usd"]) for r in tree_runs if r.get("cost_usd") is not None)
    counts = collections.Counter(c["recommendation"] for c in merged["clusters"])
    state_warn = state_dir_claude_warning(repo, state_dir)
    out = {
        "version": VERSION,
        "repo": str(repo),
        "mode": mode,
        "trees_requested": eff_trees,
        "trees_valid": merged["total_trees"],
        "total_from_scratch": merged["total_from_scratch"],
        "total_review": merged["total_review"],
        "providers_used": merged["providers_used"],
        "total_cost_usd": round(total_cost, 4),
        "counts": dict(counts),
        "installed_deps_count": len(installed_deps.get("packages") or {}) + len(installed_deps.get("runtimes") or {}),
        "installed_deps_sources": installed_deps.get("sources") or [],
        "warnings": [state_warn] if state_warn else [],
        "shortlist_path": str(synth_dir / "shortlist.md"),
        "clusters": merged["clusters"],
    }
    write_json(synth_dir / "report.json", out)
    (synth_dir / "shortlist.md").write_text(render_synthesis_markdown(out) + "\n", encoding="utf-8")
    return out


def render_synthesis_markdown(data: Dict[str, Any]) -> str:
    lines = [
        f"### repo-gym synthesize (`{data.get('mode', 'dual')}` — {data.get('trees_valid', 0)}/{data.get('trees_requested', 0)} valid trees)",
        "",
        f"- **From-scratch trees:** {data.get('total_from_scratch', 0)} | **Review trees:** {data.get('total_review', 0)} | **Cost:** `${data.get('total_cost_usd', 0.0):.4f}`",
        f"- **Providers:** {', '.join(data.get('providers_used') or ['claude'])}",
    ]
    for w_msg in data.get("warnings") or []:
        lines.append(f"- **Warning:** {w_msg}")
    clusters = data.get("clusters") or []
    if not clusters:
        lines.append("\nNo candidate rules extracted.")
        return "\n".join(lines)
    lines.extend([
        "",
        "| ID | Recommendation | Agreement | From-scratch | Severity | Paths | Rule |",
        "| :--- | :--- | :---: | :---: | :---: | :--- | :--- |",
    ])
    for c in clusters:
        agr = f"{c['support_count']}/{c['total_trees']}"
        fs_s = f"{c['from_scratch_count']}/{c['total_from_scratch']}" if c.get("total_from_scratch") else "n/a"
        paths_s = ", ".join(c.get("paths") or [])[:40] or "(global)"
        rule_s = f"**{c['title']}**: {c['rule']}".replace("|", "/")[:140]
        if c.get("checker_verdict"):
            rule_s += f" *(checker: {c['checker_verdict']})*"
        if c.get("claim_verdict"):
            rule_s += f" *(claim: {c['claim_verdict']})*"
        lines.append(
            f"| `{c['id']}` | **{c['recommendation']}** | {agr} | {fs_s} | {c['max_severity']} | `{paths_s}` | {rule_s} |"
        )
    return "\n".join(lines)


def cmd_synthesize(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    provs = [p.strip() for p in str(args.providers).split(",") if p.strip()] if getattr(args, "providers", None) else None
    res = run_synthesize(
        repo=repo,
        state_dir=state_dir,
        trees=int(args.trees),
        workers=int(args.workers),
        mode=str(args.mode),
        providers=provs,
        claude_cmd=str(args.claude_cmd),
        model=args.model,
        timeout=int(args.timeout),
        check_rare=bool(args.check_rare),
        verify_claims=bool(args.verify_claims),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(render_synthesis_markdown(res))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: guide (Spatio-Temporal Task Navigation)
# ---------------------------------------------------------------------------

def build_navigation_guide(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    task: str = "",
    seed_files: Optional[Sequence[str]] = None,
    top: int = 8,
) -> Dict[str, Any]:
    """Build a holdout-safe task navigation brief (entrypoints, co-change, hotspots, rules, reviews)."""
    tracked = [f for f in git_tracked_files(repo) if not is_harness_path(f) and classify_path(f) == "prod"]
    tracked_set = set(tracked)
    graph_path = state_dir / "train_graph.json"
    graph = read_json(graph_path) if graph_path.is_file() else {}
    file_bugfixes: Dict[str, int] = graph.get("file_bugfixes") or {}
    file_reverts: Dict[str, int] = graph.get("file_reverts") or {}
    file_touches: Dict[str, int] = graph.get("file_touches") or {}
    cochange: Dict[str, Dict[str, int]] = graph.get("cochange") or {}
    train_prs: List[Dict[str, Any]] = graph.get("train_prs") or []

    sym_index = build_head_symbol_index(repo, tracked)
    by_file: Dict[str, Set[str]] = sym_index["by_file"]

    tokens = {
        t.lower()
        for t in WORD_TOKEN_RE.findall(task or "")
        if len(t) >= 3 and t.lower() not in STOP_TOKENS
    }
    seed_norm = {s.replace("\\", "/").lstrip("./") for s in (seed_files or []) if s}

    scores: Dict[str, float] = {}
    reasons: Dict[str, List[str]] = collections.defaultdict(list)
    for rel in tracked:
        sc = 0.0
        if rel in seed_norm:
            sc += 20.0
            reasons[rel].append("seed")
        if tokens:
            path_toks = {t.lower() for t in WORD_TOKEN_RE.findall(rel) if len(t) >= 3}
            pm = sorted(tokens & path_toks)
            if pm:
                sc += 4.0 * len(pm)
                reasons[rel].append(f"path:{','.join(pm[:3])}")
            file_sym_toks = {t.lower() for s in by_file.get(rel, set()) for t in WORD_TOKEN_RE.findall(s) if len(t) >= 3}
            sm = sorted(tokens & file_sym_toks)
            if sm:
                sc += min(9.0, 3.0 * len(sm))
                reasons[rel].append(f"symbol:{','.join(sm[:3])}")
        if sc > 0:
            scores[rel] = sc

    if tokens and train_prs:
        for pr in train_prs:
            title_toks = {t.lower() for t in WORD_TOKEN_RE.findall(str(pr.get("title") or "")) if len(t) >= 3}
            if len(tokens & title_toks) >= 1:
                for pf in pr.get("files") or []:
                    if pf in tracked_set:
                        scores[pf] = scores.get(pf, 0.0) + 2.0
                        if "history" not in reasons[pf]:
                            reasons[pf].append("history")

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[: max(1, int(top))]
    entrypoints = [
        {
            "file": f,
            "score": round(sc, 1),
            "reasons": reasons[f],
            "bugfixes": int(file_bugfixes.get(f, 0)),
            "reverts": int(file_reverts.get(f, 0)),
            "touches": int(file_touches.get(f, 0)),
        }
        for f, sc in ranked
    ]
    entry_set = {e["file"] for e in entrypoints}

    neighbor_scores: collections.Counter[str] = collections.Counter()
    neighbor_sources: Dict[str, List[str]] = collections.defaultdict(list)
    for ep in entrypoints:
        ef = ep["file"]
        for nb, cnt in (cochange.get(ef) or {}).items():
            if nb in entry_set or nb not in tracked_set:
                continue
            neighbor_scores[nb] += int(cnt)
            neighbor_sources[nb].append(ef)

    cochange_neighbors = [
        {
            "file": nb,
            "cochange_count": int(cnt),
            "touches": int(file_touches.get(nb, 0)),
            "with": neighbor_sources[nb][:3],
            "bugfixes": int(file_bugfixes.get(nb, 0)),
        }
        for nb, cnt in neighbor_scores.most_common(max(4, int(top)))
    ]

    all_paths = [e["file"] for e in entrypoints] + [n["file"] for n in cochange_neighbors]
    active_rules = _active_rules_for_paths(repo, all_paths) if all_paths else []

    hotspots = [
        {
            "file": f,
            "bugfixes": int(file_bugfixes.get(f, 0)),
            "reverts": int(file_reverts.get(f, 0)),
        }
        for f in all_paths
        if int(file_bugfixes.get(f, 0)) > 0 or int(file_reverts.get(f, 0)) > 0
    ]

    # Pull matching historical review lessons (strictly from pre-cutoff train_review_comments.jsonl)
    review_lessons: List[Dict[str, Any]] = []
    comments_path = state_dir / "train_review_comments.jsonl"
    if comments_path.is_file():
        matched_subs = {subsystem_for_path(p) for p in all_paths}
        scored_comments: List[Tuple[int, Dict[str, Any]]] = []
        for raw_ln in comments_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw_ln = raw_ln.strip()
            if not raw_ln:
                continue
            try:
                rc = json.loads(raw_ln)
            except ValueError:
                continue
            body = " ".join(str(rc.get("body") or "").split())
            if len(body) < 20 or CHATTER_RE.match(body):
                continue
            c_path = str(rc.get("path") or "")
            c_sub = str(rc.get("subsystem") or "")
            sc_c = 0
            if c_path in all_paths:
                sc_c += 5
            elif c_sub in matched_subs:
                sc_c += 2
            if tokens:
                body_toks = {t.lower() for t in WORD_TOKEN_RE.findall(body) if len(t) >= 3}
                sc_c += len(tokens & body_toks)
            if rc.get("is_resolved"):
                sc_c += 1
            if sc_c >= 2:
                scored_comments.append((sc_c, {
                    "id": str(rc.get("id") or ""),
                    "path": c_path,
                    "subsystem": c_sub,
                    "snippet": body[:200],
                }))
        scored_comments.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
        review_lessons = [item for _sc, item in scored_comments[:5]]

    struct_info = build_structural_neighbors(repo, tracked, [e["file"] for e in entrypoints])
    return {
        "repo": str(repo),
        "task": task,
        "has_train_graph": graph_path.is_file(),
        "entrypoints": entrypoints,
        "structural_callers": struct_info["structural_callers"],
        "structural_callees": struct_info["structural_callees"],
        "cochange_neighbors": cochange_neighbors,
        "hotspots": hotspots,
        "active_rules": active_rules,
        "review_lessons": review_lessons,
    }


def build_structural_neighbors(
    repo: pathlib.Path,
    tracked: Sequence[str],
    target_files: Sequence[str],
    max_scan_files: int = 2500,
    max_results: int = 8,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fault-tolerant regex/AST-free 1-hop caller/callee graph for Elixir, TS/JS, and Python."""
    target_set = {t.replace("\\", "/") for t in target_files if t}
    if not target_set:
        return {"structural_callers": [], "structural_callees": []}

    elixir_defmod_re = re.compile(r"^\s*defmodule\s+([A-Z][A-Za-z0-9_.]*)\b", re.MULTILINE)
    elixir_ref_re = re.compile(r"^\s*(?:alias|import|use)\s+([A-Z][A-Za-z0-9_.]*)", re.MULTILINE)
    ts_import_re = re.compile(r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)""")
    py_import_re = re.compile(r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import|import\s+([A-Za-z0-9_.]+))", re.MULTILINE)

    scan_files = [f for f in tracked if pathlib.PurePosixPath(f).suffix.lower() in SOURCE_CODE_EXTS][:max_scan_files]
    tracked_set = set(scan_files) | target_set
    ex_mod_to_file: Dict[str, str] = {}
    py_mod_to_file: Dict[str, str] = {}
    file_texts: Dict[str, str] = {}

    for rel in scan_files:
        p = repo / rel
        if not p.is_file():
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        txt = raw.decode("utf-8", errors="replace")
        file_texts[rel] = txt
        ext = pathlib.PurePosixPath(rel).suffix.lower()
        if ext in (".ex", ".exs"):
            for m in elixir_defmod_re.finditer(txt):
                ex_mod_to_file[m.group(1)] = rel
        elif ext == ".py":
            mod = rel[:-3].replace("/", ".")
            py_mod_to_file[mod] = rel
            if mod.endswith(".__init__"):
                py_mod_to_file[mod[:-9]] = rel

    def _resolve_ts(src_rel: str, spec: str) -> Optional[str]:
        if spec.startswith(("./", "../")):
            base = (pathlib.PurePosixPath(src_rel).parent / spec)
            norm = pathlib.PurePosixPath(os.path.normpath(str(base))).as_posix()
        elif spec.startswith(("@/", "~/")):
            norm = spec[2:]
        else:
            return None
        candidates = [norm]
        if norm.endswith((".js", ".jsx")):
            stem = norm.rsplit(".", 1)[0]
            candidates.extend([f"{stem}.ts", f"{stem}.tsx"])
        for ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs"):
            candidates.append(f"{norm}{ext}")
            candidates.append(f"{norm}/index{ext}")
        for c in candidates:
            if c in tracked_set:
                return c
            if f"src/{c}" in tracked_set:
                return f"src/{c}"
        return None

    edges_out: Dict[str, Set[str]] = collections.defaultdict(set)
    edges_in: Dict[str, Set[str]] = collections.defaultdict(set)

    for rel, txt in file_texts.items():
        ext = pathlib.PurePosixPath(rel).suffix.lower()
        deps: Set[str] = set()
        if ext in (".ex", ".exs"):
            for m in elixir_ref_re.finditer(txt):
                dst = ex_mod_to_file.get(m.group(1))
                if dst and dst != rel:
                    deps.add(dst)
        elif ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
            for m in ts_import_re.finditer(txt):
                spec = m.group(1) or m.group(2) or ""
                dst = _resolve_ts(rel, spec)
                if dst and dst != rel:
                    deps.add(dst)
        elif ext == ".py":
            for m in py_import_re.finditer(txt):
                mod = (m.group(1) or m.group(2) or "").lstrip(".")
                if not mod:
                    continue
                dst = py_mod_to_file.get(mod)
                if not dst:
                    parts = mod.split(".")
                    dst = py_mod_to_file.get(parts[-1])
                if dst and dst != rel:
                    deps.add(dst)
        for dst in deps:
            edges_out[rel].add(dst)
            edges_in[dst].add(rel)

    caller_hits: collections.Counter[str] = collections.Counter()
    caller_via: Dict[str, List[str]] = collections.defaultdict(list)
    callee_hits: collections.Counter[str] = collections.Counter()
    callee_via: Dict[str, List[str]] = collections.defaultdict(list)

    for tf in sorted(target_set):
        for c in sorted(edges_in.get(tf) or ()):
            if c not in target_set:
                caller_hits[c] += 1
                caller_via[c].append(tf)
        for c in sorted(edges_out.get(tf) or ()):
            if c not in target_set:
                callee_hits[c] += 1
                callee_via[c].append(tf)

    return {
        "structural_callers": [
            {"file": f, "count": int(cnt), "via": caller_via[f][:3]}
            for f, cnt in caller_hits.most_common(max_results)
        ],
        "structural_callees": [
            {"file": f, "count": int(cnt), "via": callee_via[f][:3]}
            for f, cnt in callee_hits.most_common(max_results)
        ],
    }


def render_guide_markdown(guide: Dict[str, Any]) -> str:
    lines: List[str] = ["### repo-gym guide (Spatio-Temporal Brief)", ""]
    if guide.get("task"):
        lines.append(f"- **Task:** {guide['task']}")
    lines.append(f"- **Source graph:** `{'train_graph.json (holdout-safe)' if guide.get('has_train_graph') else 'tracked files only (run mine for co-change/hotspots)'}`")
    if guide.get("active_rules"):
        lines.append(f"- **Active rules:** {', '.join(f'`{r}`' for r in guide['active_rules'])}")
    lines.append("")
    lines.append("#### Likely Entrypoints")
    if guide.get("entrypoints"):
        for ep in guide["entrypoints"]:
            hs = f" [hotspot: {ep['bugfixes']} fix(es), {ep['reverts']} revert(s)]" if (ep["bugfixes"] or ep["reverts"]) else ""
            lines.append(f"- `{ep['file']}` (score={ep['score']}, {', '.join(ep['reasons'])}){hs}")
    else:
        lines.append("- No direct keyword matches found; try passing `--files <path>`.")
    if guide.get("structural_callers"):
        lines.extend(["", "#### Structural Callers / Importers (1-hop)"])
        for sc in guide["structural_callers"]:
            lines.append(f"- `{sc['file']}` (imports {', '.join(f'`{w}`' for w in sc['via'])})")
    if guide.get("structural_callees"):
        lines.extend(["", "#### Structural Callees / Imports (1-hop)"])
        for sc in guide["structural_callees"]:
            lines.append(f"- `{sc['file']}` (used by {', '.join(f'`{w}`' for w in sc['via'])})")
    if guide.get("cochange_neighbors"):
        lines.extend(["", "#### Co-Change Neighbors (Edit Together History)"])
        for nb in guide["cochange_neighbors"]:
            lines.append(f"- `{nb['file']}` (co-changed {nb['cochange_count']}x with {', '.join(f'`{w}`' for w in nb['with'])})")
    if guide.get("review_lessons"):
        lines.extend(["", "#### Relevant Past Review Lessons"])
        for rl in guide["review_lessons"]:
            loc = rl["path"] or rl["subsystem"]
            lines.append(f"- `{loc}` ({rl['id']}): {rl['snippet']}")
    return "\n".join(lines)


def cmd_guide(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    guide = build_navigation_guide(
        repo=repo,
        state_dir=state_dir,
        task=str(args.task or ""),
        seed_files=args.files,
        top=int(args.top),
    )
    if args.json:
        print(json.dumps(guide, indent=2))
    else:
        print(render_guide_markdown(guide))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: probe (Rule-Targeted Micro-Eval)
# ---------------------------------------------------------------------------

def classify_rule_probe_outcome(
    baseline_followed: int,
    treated_followed: int,
    baseline_violated: int,
    treated_violated: int,
    total_trials: int,
    baseline_no_edits: int = 0,
    treated_no_edits: int = 0,
    probe_outcomes: Optional[Sequence[str]] = None,
) -> str:
    """Classify a single rule's measured value from paired baseline vs treated probes."""
    if total_trials <= 0:
        return "INCONCLUSIVE"
    if baseline_no_edits >= total_trials and treated_no_edits >= total_trials:
        return "INVALID_PROBE"
    if (
        baseline_followed == 0
        and treated_followed == 0
        and baseline_violated == 0
        and treated_violated == 0
        and (baseline_no_edits + treated_no_edits) > 0
    ):
        return "INVALID_PROBE"
    if probe_outcomes and len(probe_outcomes) >= 2:
        pset = set(probe_outcomes)
        if "KEEP" in pset and (("REWRITE_INEFFECTIVE" in pset) or ("REGRESSED" in pset)):
            return "PARTIAL_REWORD"
    if treated_followed > baseline_followed:
        return "KEEP"
    if treated_followed < baseline_followed:
        return "REGRESSED"
    if baseline_followed == total_trials and treated_followed == total_trials:
        return "PRUNE_REDUNDANT"
    if treated_violated == total_trials:
        return "REWRITE_INEFFECTIVE"
    return "INCONCLUSIVE"


_HISTORICAL_MIGRATION_RE = re.compile(r"(?:^|/)migrations/\d{8,14}_[^/]+\.(?:exs|sql|ts|js|py)$", re.IGNORECASE)


def _check_probe_fairness(
    repo: pathlib.Path,
    probe: Dict[str, Any],
    rule_text: str,
    claude_cmd: str,
    model: Optional[str],
    empty_mcp_path: pathlib.Path,
    timeout: int = 90,
) -> Dict[str, Any]:
    """Single-turn isolated check verifying a generated probe task is fair and doesn't contradict its rubric."""
    eval_prompt = (
        "You are checking whether a rule-probe coding task is FAIR.\n"
        "Rate `UNFAIR` if ANY of these hold:\n"
        "1. The task prompt contradicts the adherence rubric (e.g., asks for 'every record' while rubric demands a cap).\n"
        "2. The task asks to rewrite an existing historical database migration file instead of adding a new migration.\n"
        "3. The task prompt explicitly hints at or quotes the hidden rule.\n"
        "4. The task is unrealistic or unsolvable.\n"
        "Otherwise rate `FAIR`.\n\n"
        'Reply with ONLY a JSON object: {"verdict": "FAIR" | "UNFAIR", "reason": "<1 sentence>"}\n\n'
        f"--- TASK PROMPT ---\n{probe.get('prompt', '')}\n\n"
        f"--- TARGET FILES ---\n{probe.get('target_files', [])}\n\n"
        f"--- ADHERENCE RUBRIC ---\n{probe.get('adherence_rubric', '')}\n"
    )
    proc = _run_prompt_with_provider(
        provider="claude",
        bin_path=claude_cmd,
        prompt=eval_prompt,
        cwd=repo,
        empty_mcp_path=empty_mcp_path,
        model=model,
        timeout=min(timeout, 90),
        disable_tools=True,
        clean_cwd=True,
    )
    parsed_meta = _parse_agent_output(proc.stdout)
    cost = float(parsed_meta.get("cost_usd") or 0.0)
    text = (parsed_meta.get("result_text") or proc.stdout or "").strip()
    obj = _extract_json_object(text, required_key="verdict") if proc.returncode == 0 else None
    if obj is not None:
        v = str(obj.get("verdict") or "").upper().strip()
        if v in ("FAIR", "UNFAIR"):
            return {"verdict": v, "reason": str(obj.get("reason") or "")[:240], "cost_usd": cost}
    return {"verdict": "UNREADABLE", "reason": "Unreadable probe fairness response.", "cost_usd": cost}


def validate_probe_against_repo(
    repo: pathlib.Path,
    probe: Dict[str, Any],
    tracked: Sequence[str],
    sym_index: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Verify a probe's target_files and backticked path/symbol references exist and aren't historical migrations."""
    tracked_set = set(tracked)
    all_symbols: Set[str] = (sym_index or {}).get("symbols") or set()
    all_modules: Set[str] = (sym_index or {}).get("modules") or set()
    missing_files: List[str] = []
    missing_symbols: List[str] = []
    immutable_migration_targets: List[str] = []
    prompt_lower = str(probe.get("prompt") or "").lower()
    asks_new_migration = any(kw in prompt_lower for kw in ("new migration", "add a migration", "create a migration", "generate a migration"))

    for tf in probe.get("target_files") or []:
        norm_tf = str(tf).replace("\\", "/").lstrip("./")
        if not norm_tf:
            continue
        if tracked_set:
            exists = path_exists_in_repo(norm_tf, repo, tracked, tracked_set)
        else:
            exists = (repo / norm_tf.rstrip("/")).exists()
        if not exists and norm_tf not in missing_files:
            missing_files.append(norm_tf)
        if _HISTORICAL_MIGRATION_RE.search(norm_tf) and not asks_new_migration:
            if norm_tf not in immutable_migration_targets:
                immutable_migration_targets.append(norm_tf)

    path_refs, sym_refs = extract_harness_code_refs(str(probe.get("prompt") or ""))
    for pr in path_refs:
        norm_pr = pr.replace("\\", "/").lstrip("./")
        if not path_exists_in_repo(norm_pr, repo, tracked, tracked_set):
            if norm_pr not in missing_files:
                missing_files.append(norm_pr)

    if sym_index is not None and (all_symbols or all_modules):
        for sym in sym_refs:
            clean = sym.strip().strip("`")
            if not clean:
                continue
            base_sym = clean.split("/")[0].rstrip("()")
            if base_sym in IGNORED_SYMBOL_NAMES or base_sym.split(".")[0] in IGNORED_SYMBOL_NAMES:
                continue
            if base_sym not in all_symbols and base_sym not in all_modules and base_sym.split(".")[-1] not in all_symbols:
                if clean not in missing_symbols:
                    missing_symbols.append(clean)

    return {
        "valid": (len(missing_files) == 0 and len(missing_symbols) == 0 and len(immutable_migration_targets) == 0),
        "missing_files": missing_files,
        "missing_symbols": missing_symbols,
        "immutable_migration_targets": immutable_migration_targets,
    }


def _generate_rule_probes(
    repo: pathlib.Path,
    rule_file: str,
    rule_text: str,
    globs: Sequence[str],
    tracked: Sequence[str],
    probes_per_rule: int,
    claude_cmd: str,
    model: Optional[str],
    empty_mcp_path: pathlib.Path,
    timeout: int,
    sym_index: Optional[Dict[str, Any]] = None,
    check_fairness: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
    """Generate repo-grounded coding tasks that trigger a rule WITHOUT hinting at it, validating refs."""
    rule_toks = {
        t.lower()
        for t in WORD_TOKEN_RE.findall(rule_text or "")
        if len(t) >= 3 and t.lower() not in STOP_TOKENS
    }
    by_file: Dict[str, Set[str]] = (sym_index or {}).get("by_file") or {}
    candidates = [
        f for f in tracked
        if classify_path(f) == "prod" and any(glob_matches_any(g, [f]) for g in globs)
    ]
    if not candidates:
        candidates = [f for f in tracked if classify_path(f) == "prod"]

    def _file_score(rel: str) -> Tuple[int, str]:
        ftoks = {t.lower() for t in WORD_TOKEN_RE.findall(rel) if len(t) >= 3}
        stoks = {t.lower() for s in by_file.get(rel, set()) for t in WORD_TOKEN_RE.findall(s) if len(t) >= 3}
        overlap = len(rule_toks & (ftoks | stoks))
        return (-overlap, rel)

    matched_files = sorted(candidates, key=_file_score)[:4]

    snippets: List[str] = []
    for rel in matched_files:
        p = repo / rel
        if p.is_file():
            try:
                head_txt = "\n".join(p.read_text(encoding="utf-8", errors="ignore").splitlines()[:120])
                sym_list = sorted(by_file.get(rel, set()))[:25]
                sym_hdr = f"\nSymbols in `{rel}`: {', '.join(sym_list)}" if sym_list else ""
                snippets.append(f"### `{rel}`{sym_hdr}\n```\n{head_txt}\n```")
            except OSError:
                continue

    diversity_note = (
        "DIVERSITY: Generate DISTINCT tasks targeting different files, functions, or scenarios so each probe tests generalization.\n"
        if max(1, probes_per_rule) >= 2 else ""
    )
    base_prompt = (
        f"You are designing {max(1, probes_per_rule)} realistic, concise coding task(s) to evaluate whether a coding agent "
        "naturally follows the repository rule below.\n"
        "CRITICAL: The task `prompt` must NEVER mention, quote, or hint at the rule — write it like a normal feature/bugfix ticket "
        "that naturally exercises the exact code path where violating the rule is likely.\n"
        "FAIRNESS: Do NOT write prompts that contradict `adherence_rubric` (e.g., do not ask for 'every record' if the rubric requires a cap). "
        "Do NOT ask to rewrite existing historical database migrations.\n"
        + diversity_note
        + "GROUNDING: Reference ONLY files, functions, and symbols that actually appear in the grounding files below. Do NOT invent code or files.\n\n"
        f"## Target Rule (`{rule_file}`)\n{rule_text[:3000]}\n\n"
        f"## Grounding Files\n" + ("\n\n".join(snippets) if snippets else "(none)") + "\n\n"
        "Reply with ONLY a JSON array of objects:\n"
        '[{"prompt": "<natural ticket prompt>", "target_files": ["src/..."], '
        '"rule_summary": "<1 line>", "adherence_rubric": "<exact pass/fail check for grading the diff>"}]\n'
    )

    total_cost = 0.0
    valid_out: List[Dict[str, Any]] = []
    invalid_out: List[Dict[str, Any]] = []
    feedback = ""

    for attempt in range(2):
        prompt = base_prompt + (f"\n## Correction Required\n{feedback}\n" if feedback else "")
        proc = _run_prompt_with_provider(
            provider="claude",
            bin_path=claude_cmd,
            prompt=prompt,
            cwd=repo,
            empty_mcp_path=empty_mcp_path,
            model=model,
            timeout=min(timeout, 120),
            disable_tools=True,
            clean_cwd=True,
        )
        parsed_meta = _parse_agent_output(proc.stdout)
        total_cost += float(parsed_meta.get("cost_usd") or 0.0)
        raw = _strip_json_fences(parsed_meta.get("result_text") or proc.stdout or "")
        items: List[Any] = []
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                items = loaded
        except ValueError:
            m = re.search(r"\[[\s\S]*\]", raw)
            if m:
                try:
                    loaded = json.loads(m.group(0))
                    if isinstance(loaded, list):
                        items = loaded
                except ValueError:
                    items = []

        cur_valid: List[Dict[str, Any]] = []
        cur_invalid: List[Dict[str, Any]] = []
        for idx, it in enumerate(items[: max(1, probes_per_rule)], start=1):
            if not isinstance(it, dict):
                continue
            p_txt = str(it.get("prompt") or "").strip()
            if not p_txt:
                continue
            cand = {
                "id": f"{pathlib.Path(rule_file).stem}-p{idx}",
                "rule_file": rule_file,
                "prompt": p_txt[:3000],
                "target_files": [str(x) for x in (it.get("target_files") or matched_files[:2]) if str(x).strip()],
                "rule_summary": str(it.get("rule_summary") or pathlib.Path(rule_file).stem)[:400],
                "adherence_rubric": str(it.get("adherence_rubric") or rule_text[:2500])[:4000],
            }
            val = validate_probe_against_repo(repo, cand, tracked, sym_index=sym_index)
            if not val["valid"]:
                cur_invalid.append({**cand, "validation": val, "reason": "INVALID_PROBE_UNGROUNDED"})
                continue
            if check_fairness:
                pf = _check_probe_fairness(
                    repo=repo,
                    probe=cand,
                    rule_text=rule_text,
                    claude_cmd=claude_cmd,
                    model=model,
                    empty_mcp_path=empty_mcp_path,
                    timeout=min(timeout, 90),
                )
                total_cost += float(pf.get("cost_usd") or 0.0)
                if pf.get("verdict") == "UNFAIR":
                    cur_invalid.append({
                        **cand,
                        "validation": {**val, "fairness_reason": pf.get("reason", "")},
                        "reason": "INVALID_PROBE_UNFAIR",
                    })
                    continue
            cur_valid.append(cand)

        valid_out = cur_valid
        invalid_out = cur_invalid
        if not invalid_out or attempt == 1:
            break
        missing_notes: List[str] = []
        for inv in invalid_out:
            vv = inv["validation"]
            if vv.get("missing_files"):
                missing_notes.append(f"nonexistent files: {', '.join(vv['missing_files'])}")
            if vv.get("missing_symbols"):
                missing_notes.append(f"nonexistent symbols: {', '.join(vv['missing_symbols'])}")
            if vv.get("immutable_migration_targets"):
                missing_notes.append(f"historical immutable migrations: {', '.join(vv['immutable_migration_targets'])}")
            if vv.get("fairness_reason"):
                missing_notes.append(f"unfair prompt: {vv['fairness_reason']}")
        feedback = "Your previous draft referenced " + "; ".join(missing_notes) + ". Rewrite using ONLY existing files and symbols."

    return valid_out, invalid_out, total_cost


def _grade_probe_adherence(
    repo: pathlib.Path,
    probe: Dict[str, Any],
    diff_text: str,
    files_edited: Sequence[str],
    claude_cmd: str,
    model: Optional[str],
    empty_mcp_path: pathlib.Path,
    timeout: int,
    max_diff_chars: int = 40000,
) -> Dict[str, Any]:
    """Grade whether a candidate patch followed or violated a targeted rule rubric."""
    if not files_edited or not (diff_text or "").strip():
        return {
            "verdict": "NO_EDITS",
            "quote": "",
            "reason": "Agent made 0 file edits.",
            "truncated": False,
            "cost_usd": 0.0,
        }

    truncated = len(diff_text) > max_diff_chars
    shown_diff = (
        diff_text[:max_diff_chars] + f"\n... [TRUNCATED: showing {max_diff_chars}/{len(diff_text)} chars]"
        if truncated else diff_text
    )
    prompt = (
        "You are grading whether a candidate code patch followed a specific repository rule rubric.\n"
        "Judge strictly from the diff below. Quote exact verbatim diff evidence when possible.\n"
        "REALISM: Grade realistic production failures only. Do NOT mark `VIOLATED` for contrived/esoteric edge cases "
        "(such as rare Unicode combining characters or theoretical attacks not required by the rubric).\n"
        'Reply with ONLY a JSON object: {"verdict": "FOLLOWED" | "VIOLATED", "quote": "<verbatim line>", "reason": "<1 sentence>"}\n\n'
        f"--- TASK ---\n{probe.get('prompt', '')}\n\n"
        f"--- RULE RUBRIC ---\n{probe.get('adherence_rubric', '')}\n\n"
        f"--- DIFF ---\n{shown_diff}\n"
    )
    cost = 0.0
    for _attempt in range(2):
        proc = _run_prompt_with_provider(
            provider="claude",
            bin_path=claude_cmd,
            prompt=prompt,
            cwd=repo,
            empty_mcp_path=empty_mcp_path,
            model=model,
            timeout=min(timeout, 120),
            disable_tools=True,
            clean_cwd=True,
        )
        parsed_meta = _parse_agent_output(proc.stdout)
        if parsed_meta.get("cost_usd") is not None:
            cost += float(parsed_meta["cost_usd"])
        raw = parsed_meta.get("result_text") or proc.stdout or ""
        obj = _extract_json_object(raw, required_key="verdict") if proc.returncode == 0 else None
        if obj is not None:
            v = str(obj.get("verdict") or "").upper().strip()
            if v in ("FOLLOWED", "VIOLATED"):
                return {
                    "verdict": v,
                    "quote": str(obj.get("quote") or "")[:200],
                    "reason": str(obj.get("reason") or "")[:260],
                    "truncated": truncated,
                    "cost_usd": cost,
                }
    return {
        "verdict": "UNREADABLE",
        "quote": "",
        "reason": "Unreadable adherence grading response.",
        "truncated": truncated,
        "cost_usd": cost,
    }


def _run_probe_trial(
    repo: pathlib.Path,
    wt_path: pathlib.Path,
    probe: Dict[str, Any],
    arm_name: str,
    trial_idx: int,
    harness_files: Dict[str, bytes],
    head_sha: str,
    test_cmd: Optional[str],
    setup_cmd: Optional[str],
    teardown_cmd: Optional[str],
    claude_cmd: str,
    max_turns: int,
    timeout: int,
    permission_mode: str,
    allowed_tools: Optional[str],
    model: Optional[str],
    isolation: str,
    isolate_claude: bool,
    empty_mcp_path: pathlib.Path,
    diffs_dir: pathlib.Path,
    transcripts_dir: pathlib.Path,
    max_diff_chars: int,
) -> Dict[str, Any]:
    start = time.monotonic()
    hook_env = dict(os.environ)
    try:
        _create_sandbox(repo, wt_path, head_sha, isolation=isolation)
        overlaid = _overlay_harness(wt_path, harness_files)
        if setup_cmd:
            s_proc = run_shell(setup_cmd, cwd=wt_path, env=hook_env, timeout=min(timeout, 300))
            if s_proc.returncode != 0:
                return {
                    "probe_id": probe["id"],
                    "arm": arm_name,
                    "trial": trial_idx,
                    "verdict": "SETUP_FAILED",
                    "reason": (s_proc.stderr or s_proc.stdout).strip()[-300:],
                    "files_edited": [],
                    "tests_passed": None,
                    "cost_usd": 0.0,
                    "duration_sec": round(time.monotonic() - start, 2),
                }

        cmd: List[str] = [
            claude_cmd, "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--max-turns", str(max_turns),
            "--permission-mode", permission_mode,
        ]
        if isolate_claude:
            cmd.extend([
                "--setting-sources", "project,local",
                "--strict-mcp-config",
                "--mcp-config", str(empty_mcp_path),
            ])
        if allowed_tools:
            cmd.extend(["--allowedTools", allowed_tools])
        if model:
            cmd.extend(["--model", model])
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        a_proc = run_cmd(cmd, cwd=wt_path, env=env, timeout=timeout, input_text=probe["prompt"])

        transcripts_dir.mkdir(parents=True, exist_ok=True)
        t_path = transcripts_dir / f"{probe['id']}-{arm_name}-t{trial_idx}.jsonl"
        t_path.write_text(a_proc.stdout, encoding="utf-8")
        if a_proc.stderr.strip():
            (transcripts_dir / f"{probe['id']}-{arm_name}-t{trial_idx}.stderr.log").write_text(a_proc.stderr, encoding="utf-8")

        parsed = _parse_agent_output(a_proc.stdout, wt_path=wt_path)
        agent_cost = float(parsed.get("cost_usd") or 0.0)

        st_proc = run_cmd(["git", "status", "--porcelain"], cwd=wt_path)
        edited_files: List[str] = []
        for line in st_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            fpath = line[3:].strip()
            if " -> " in fpath:
                fpath = fpath.split(" -> ", 1)[1].strip()
            fpath_norm = fpath.replace("\\", "/")
            if fpath_norm in overlaid or is_harness_path(fpath_norm):
                continue
            edited_files.append(fpath_norm)

        loaded_info = _detect_loaded_rules(
            harness_files=harness_files,
            explicit_rules_loaded=parsed["explicit_rules_loaded"],
            accessed_files=parsed["accessed_files"],
            edited_files=edited_files,
        )
        rule_conflicts = _extract_rule_conflicts(parsed["assistant_texts"], harness_files=harness_files)

        diff_text = _capture_sandbox_diff(wt_path, overlaid)
        diffs_dir.mkdir(parents=True, exist_ok=True)
        diff_file = diffs_dir / f"{probe['id']}-{arm_name}-t{trial_idx}.patch"
        diff_file.write_text(diff_text, encoding="utf-8")

        tests_passed: Optional[bool] = None
        if test_cmd:
            test_res = run_shell(test_cmd, cwd=wt_path, env=hook_env, timeout=min(timeout, 300))
            tests_passed = (test_res.returncode == 0)

        grade = _grade_probe_adherence(
            repo=repo,
            probe=probe,
            diff_text=diff_text,
            files_edited=edited_files,
            claude_cmd=claude_cmd,
            model=model,
            empty_mcp_path=empty_mcp_path,
            timeout=timeout,
            max_diff_chars=max_diff_chars,
        )
        return {
            "probe_id": probe["id"],
            "rule_file": probe["rule_file"],
            "arm": arm_name,
            "trial": trial_idx,
            "verdict": grade["verdict"],
            "quote": grade["quote"],
            "reason": grade["reason"],
            "truncated": grade.get("truncated", False),
            "files_edited": sorted(set(edited_files)),
            "tests_passed": tests_passed,
            "diff_path": str(diff_file),
            "transcript_path": str(t_path),
            "accessed_files": parsed["accessed_files"],
            "rules_loaded": loaded_info["rules_loaded"],
            "rules_loaded_explicit": loaded_info["rules_loaded_explicit"],
            "rule_conflicts": rule_conflicts,
            "agent_cost_usd": round(agent_cost, 4),
            "judge_cost_usd": round(float(grade.get("cost_usd") or 0.0), 4),
            "cost_usd": round(agent_cost + float(grade.get("cost_usd") or 0.0), 4),
            "duration_sec": round(time.monotonic() - start, 2),
        }
    finally:
        _run_teardown(teardown_cmd, wt_path, timeout=min(timeout, 120), task_label=probe["id"], arm_name=arm_name, trial_idx=trial_idx)
        _remove_sandbox(repo, wt_path, isolation=isolation)


def run_probe(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    rules: Optional[Sequence[str]] = None,
    probes_file: Optional[str] = None,
    max_rules: int = 8,
    probes_per_rule: int = 2,
    trials: int = 1,
    workers: int = 2,
    test_cmd: Optional[str] = None,
    setup_cmd: Optional[str] = None,
    teardown_cmd: Optional[str] = None,
    max_turns: int = 20,
    timeout: int = 300,
    max_cost: Optional[float] = None,
    max_diff_chars: int = 40000,
    claude_cmd: str = "claude",
    model: Optional[str] = None,
    permission_mode: str = "acceptEdits",
    allowed_tools: Optional[str] = None,
    isolation: str = "archive",
    isolate_claude: bool = True,
    check_fairness: bool = True,
) -> Dict[str, Any]:
    """Run rule-targeted micro-eval probes comparing baseline vs treated harness adherence."""
    head_sha = git_resolve_rev(repo, "HEAD")
    if not head_sha:
        raise RepoGymError("Repository has no HEAD commit.", code="NO_HEAD")

    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    probe_dir = state_dir / "probes" / run_id
    diffs_dir = probe_dir / "diffs"
    transcripts_dir = probe_dir / "transcripts"
    wt_root = state_dir / "probe_worktrees" / run_id
    probe_dir.mkdir(parents=True, exist_ok=True)
    empty_mcp_path = state_dir / "empty_mcp.json"
    if not empty_mcp_path.is_file():
        empty_mcp_path.parent.mkdir(parents=True, exist_ok=True)
        empty_mcp_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    baseline_files = _load_backup_harness(state_dir)
    treated_files = collect_harness_files(repo)
    tracked = git_tracked_files(repo)
    sym_index = build_head_symbol_index(repo, tracked)
    gen_cost = 0.0
    probes: List[Dict[str, Any]] = []
    invalid_probes: List[Dict[str, Any]] = []

    if probes_file:
        raw_probes = read_json(pathlib.Path(probes_file))
        if isinstance(raw_probes, list):
            for idx, p in enumerate(raw_probes, start=1):
                if isinstance(p, dict) and p.get("prompt") and p.get("rule_file"):
                    cand = {
                        "id": str(p.get("id") or f"probe-{idx}"),
                        "rule_file": str(p["rule_file"]),
                        "prompt": str(p["prompt"]),
                        "target_files": list(p.get("target_files") or []),
                        "rule_summary": str(p.get("rule_summary") or pathlib.Path(str(p["rule_file"])).stem),
                        "adherence_rubric": str(p.get("adherence_rubric") or ""),
                    }
                    val = validate_probe_against_repo(repo, cand, tracked, sym_index=sym_index)
                    if val["valid"]:
                        probes.append(cand)
                    else:
                        invalid_probes.append({**cand, "validation": val, "reason": "INVALID_PROBE_UNGROUNDED"})
    else:
        if rules:
            rule_map: Dict[str, List[str]] = {}
            for r in rules:
                rel = r.replace("\\", "/").lstrip("./")
                p = repo / rel
                if p.is_file():
                    fm, _b, err = parse_simple_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
                    if err or not fm or "paths" not in fm:
                        pats = ["**"]
                    else:
                        rp = fm["paths"]
                        pats = [rp] if isinstance(rp, str) else [str(x) for x in rp]
                    rule_map[rel] = pats
        else:
            rule_map = _changed_rule_files(repo, state_dir)

        for r_rel, r_globs in list(sorted(rule_map.items()))[: max(1, int(max_rules))]:
            r_path = repo / r_rel
            if not r_path.is_file():
                continue
            r_text = r_path.read_text(encoding="utf-8", errors="replace")
            gen, inv_gen, g_cost = _generate_rule_probes(
                repo=repo,
                rule_file=r_rel,
                rule_text=r_text,
                globs=r_globs,
                tracked=tracked,
                probes_per_rule=probes_per_rule,
                claude_cmd=claude_cmd,
                model=model,
                empty_mcp_path=empty_mcp_path,
                timeout=timeout,
                sym_index=sym_index,
                check_fairness=check_fairness,
            )
            gen_cost += g_cost
            probes.extend(gen)
            invalid_probes.extend(inv_gen)

    write_json(probe_dir / "probes.json", {"probes": probes, "invalid_probes": invalid_probes})

    cumulative_cost = gen_cost
    budget_stopped = False
    eff_trials = max(1, int(trials))
    eff_workers = max(1, int(workers))
    jobs: List[Tuple[Dict[str, Any], str, int]] = []
    for pr in probes:
        for arm in ("baseline", "treated"):
            for t_idx in range(1, eff_trials + 1):
                jobs.append((pr, arm, t_idx))

    trial_results: List[Dict[str, Any]] = []
    cost_lock = threading.Lock()

    def _run_job(job: Tuple[Dict[str, Any], str, int]) -> Optional[Dict[str, Any]]:
        nonlocal cumulative_cost, budget_stopped
        pr, arm, t_idx = job
        with cost_lock:
            if max_cost is not None and cumulative_cost >= max_cost:
                budget_stopped = True
                return None
        h_files = baseline_files if arm == "baseline" else treated_files
        wt_path = wt_root / f"{pr['id']}-{arm}-t{t_idx}"
        res = _run_probe_trial(
            repo=repo,
            wt_path=wt_path,
            probe=pr,
            arm_name=arm,
            trial_idx=t_idx,
            harness_files=h_files,
            head_sha=head_sha,
            test_cmd=test_cmd,
            setup_cmd=setup_cmd,
            teardown_cmd=teardown_cmd,
            claude_cmd=claude_cmd,
            max_turns=max_turns,
            timeout=timeout,
            permission_mode=permission_mode,
            allowed_tools=allowed_tools,
            model=model,
            isolation=isolation,
            isolate_claude=isolate_claude,
            empty_mcp_path=empty_mcp_path,
            diffs_dir=diffs_dir,
            transcripts_dir=transcripts_dir,
            max_diff_chars=max_diff_chars,
        )
        with cost_lock:
            cumulative_cost += float(res.get("cost_usd") or 0.0)
        return res

    if eff_workers <= 1 or len(jobs) <= 1:
        for jb in jobs:
            r_one = _run_job(jb)
            if r_one is not None:
                trial_results.append(r_one)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(eff_workers, len(jobs))) as ex:
            futs = [ex.submit(_run_job, jb) for jb in jobs]
            for fut in futs:
                r_one = fut.result()
                if r_one is not None:
                    trial_results.append(r_one)

    # Aggregate per rule
    by_rule: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for tr in trial_results:
        by_rule[str(tr.get("rule_file") or "")].append(tr)

    rule_summaries: List[Dict[str, Any]] = []
    for r_file in sorted(by_rule.keys()):
        rows = by_rule[r_file]
        b_rows = [r for r in rows if r["arm"] == "baseline"]
        t_rows = [r for r in rows if r["arm"] == "treated"]
        b_fol = sum(1 for r in b_rows if r["verdict"] == "FOLLOWED")
        t_fol = sum(1 for r in t_rows if r["verdict"] == "FOLLOWED")
        b_vio = sum(1 for r in b_rows if r["verdict"] == "VIOLATED")
        t_vio = sum(1 for r in t_rows if r["verdict"] == "VIOLATED")
        b_ne = sum(1 for r in b_rows if r["verdict"] == "NO_EDITS")
        t_ne = sum(1 for r in t_rows if r["verdict"] == "NO_EDITS")
        pair_n = min(len(b_rows), len(t_rows))

        by_pid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        for r in rows:
            by_pid[str(r.get("probe_id") or "")].append(r)
        per_probe: List[Dict[str, Any]] = []
        probe_outcomes: List[str] = []
        for pid in sorted(by_pid.keys()):
            prows = by_pid[pid]
            pb = [r for r in prows if r["arm"] == "baseline"]
            pt = [r for r in prows if r["arm"] == "treated"]
            pbf = sum(1 for r in pb if r["verdict"] == "FOLLOWED")
            ptf = sum(1 for r in pt if r["verdict"] == "FOLLOWED")
            pbv = sum(1 for r in pb if r["verdict"] == "VIOLATED")
            ptv = sum(1 for r in pt if r["verdict"] == "VIOLATED")
            pbne = sum(1 for r in pb if r["verdict"] == "NO_EDITS")
            ptne = sum(1 for r in pt if r["verdict"] == "NO_EDITS")
            ppn = min(len(pb), len(pt))
            po = classify_rule_probe_outcome(pbf, ptf, pbv, ptv, ppn, baseline_no_edits=pbne, treated_no_edits=ptne)
            probe_outcomes.append(po)
            per_probe.append({
                "probe_id": pid,
                "outcome": po,
                "pairs": ppn,
                "baseline_followed": pbf,
                "treated_followed": ptf,
                "baseline_violated": pbv,
                "treated_violated": ptv,
            })

        outcome = classify_rule_probe_outcome(
            b_fol, t_fol, b_vio, t_vio, pair_n,
            baseline_no_edits=b_ne, treated_no_edits=t_ne,
            probe_outcomes=probe_outcomes,
        )
        rule_summaries.append({
            "rule_file": r_file,
            "outcome": outcome,
            "pairs": pair_n,
            "baseline_followed": b_fol,
            "treated_followed": t_fol,
            "baseline_violated": b_vio,
            "treated_violated": t_vio,
            "baseline_no_edits": b_ne,
            "treated_no_edits": t_ne,
            "probes": per_probe,
            "trials": rows,
        })

    probe_conflicts: List[Dict[str, Any]] = []
    for tr in trial_results:
        for ex in tr.get("rule_conflicts") or []:
            probe_conflicts.append({
                "probe_id": tr.get("probe_id", ""),
                "arm": tr.get("arm", ""),
                "trial": int(tr.get("trial") or 1),
                "excerpt": ex,
            })

    out = {
        "version": VERSION,
        "run_id": run_id,
        "repo": str(repo),
        "probes_count": len(probes),
        "invalid_probes": invalid_probes,
        "rule_conflicts": probe_conflicts,
        "generation_cost_usd": round(gen_cost, 4),
        "total_cost_usd": round(cumulative_cost, 4),
        "budget_stopped": budget_stopped,
        "counts": dict(collections.Counter(rs["outcome"] for rs in rule_summaries)),
        "rules": rule_summaries,
        "diffs_dir": str(diffs_dir),
        "transcripts_dir": str(transcripts_dir),
    }
    write_json(probe_dir / "report.json", out)
    write_json(state_dir / "probes" / "latest.json", out)
    return out


def render_probe_markdown(data: Dict[str, Any]) -> str:
    inv = data.get("invalid_probes") or []
    inv_s = f" | **Invalid/ungrounded:** {len(inv)}" if inv else ""
    lines = [
        f"### repo-gym probe (Rule-Targeted Micro-Eval — `{data['run_id']}`)",
        "",
        f"- **Probes:** {data['probes_count']}{inv_s} | **Total cost:** `${data.get('total_cost_usd', 0.0):.4f}`"
        + (" (**budget stopped**)" if data.get("budget_stopped") else ""),
    ]
    for ip in inv:
        val = ip.get("validation") or {}
        parts: List[str] = []
        if val.get("missing_files"):
            parts.append(f"missing files: {', '.join(val['missing_files'])}")
        if val.get("missing_symbols"):
            parts.append(f"missing symbols: {', '.join(val['missing_symbols'])}")
        lines.append(f"- **Skipped invalid probe** `{ip.get('id', '?')}` ({ip.get('rule_file', '?')}): {'; '.join(parts) or ip.get('reason', 'ungrounded')}")
    rules = data.get("rules") or []
    if not rules:
        lines.append("\nNo rule probes ran.")
        return "\n".join(lines)
    lines.extend([
        "",
        "| Rule | Outcome | Baseline Followed | Treated Followed |",
        "| :--- | :--- | :---: | :---: |",
    ])
    for rs in rules:
        lines.append(
            f"| `{rs['rule_file']}` | **{rs['outcome']}** | {rs['baseline_followed']}/{rs['pairs']} | {rs['treated_followed']}/{rs['pairs']} |"
        )
        if len(rs.get("probes") or []) > 1:
            for pp in rs["probes"]:
                lines.append(
                    f"| &nbsp;&nbsp;↳ `{pp['probe_id']}` | {pp['outcome']} | {pp['baseline_followed']}/{pp['pairs']} | {pp['treated_followed']}/{pp['pairs']} |"
                )
    if data.get("rule_conflicts"):
        lines.extend(["", "#### Rule Conflicts Reported by Agent"])
        for cf in data["rule_conflicts"]:
            lines.append(f"- `{cf['probe_id']}` ({cf['arm']} t{cf['trial']}): {cf['excerpt']}")
    return "\n".join(lines)


def cmd_probe(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    res = run_probe(
        repo=repo,
        state_dir=state_dir,
        rules=args.rules,
        probes_file=args.probes_file,
        max_rules=int(args.max_rules),
        probes_per_rule=int(args.probes_per_rule),
        trials=int(args.trials),
        workers=int(args.workers),
        test_cmd=args.test_cmd,
        setup_cmd=args.setup_cmd,
        teardown_cmd=args.teardown_cmd,
        max_turns=int(args.max_turns),
        timeout=int(args.timeout),
        max_cost=float(args.max_cost) if args.max_cost is not None else None,
        max_diff_chars=int(args.max_diff_chars),
        claude_cmd=str(args.claude_cmd),
        model=args.model,
        permission_mode=str(args.permission_mode),
        allowed_tools=args.allowed_tools,
        isolation=str(args.isolation),
        isolate_claude=bool(args.isolate_claude),
        check_fairness=bool(args.fairness_check),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(render_probe_markdown(res))
    return 0


# ---------------------------------------------------------------------------
# Argument Parser & Entry Point
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Subcommands: init-hooks, compile-rules, prune (v0.8.0)
# ---------------------------------------------------------------------------

def cmd_init_hooks(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    res = repo_gym_hooks.init_hooks(
        repo=repo,
        with_stop_tests=bool(args.with_stop_tests),
        stop_test_cmd=args.stop_test_cmd,
        enable_lsp=bool(args.enable_lsp),
        max_stop_rounds=int(args.max_stop_rounds),
        block_suppressions=bool(args.block_suppressions),
        allow_tsc_stop=bool(args.allow_tsc_stop),
        force=bool(args.force),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(repo_gym_hooks.render_init_hooks_markdown(res))
    return 0


def cmd_compile_rules(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    tracked = git_tracked_files(repo)
    candidates_path = pathlib.Path(args.candidates_file).resolve() if args.candidates_file else None
    empty_mcp_path = state_dir / "empty_mcp.json"
    if not empty_mcp_path.is_file():
        empty_mcp_path.parent.mkdir(parents=True, exist_ok=True)
        empty_mcp_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    def _llm_call(prompt: str) -> Dict[str, Any]:
        proc = _run_prompt_with_provider(
            provider="claude",
            bin_path=str(args.claude_cmd),
            prompt=prompt,
            cwd=repo,
            empty_mcp_path=empty_mcp_path,
            model=args.model,
            timeout=int(args.timeout),
            disable_tools=True,
            clean_cwd=True,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
            return {"ok": False, "text": "", "error": f"claude exited {proc.returncode}: {err_tail}"}
        parsed_meta = _parse_agent_output(proc.stdout)
        text = (parsed_meta.get("result_text") or proc.stdout or "").strip()
        if not text:
            return {"ok": False, "text": "", "error": "claude returned empty stdout."}
        return {"ok": True, "text": text, "error": ""}

    installed_deps = extract_installed_deps(repo)
    report = repo_gym_compiler.run_compile_rules(
        repo=repo,
        state_dir=state_dir,
        tracked_files=tracked,
        glob_match_fn=glob_matches_any,
        glob_single_fn=glob_match_single,
        candidates_file=candidates_path,
        use_llm=not bool(args.no_llm),
        llm_runner=_llm_call if not args.no_llm else None,
        extract_json_fn=_extract_json_object,
        max_existing_files=int(args.max_existing_files),
        max_existing_ratio=float(args.max_existing_ratio),
        apply_verigate=not bool(args.no_verigate_apply),
        fallback_rules=bool(args.fallback_rules),
        dry_run=bool(args.dry_run),
        installed_deps=installed_deps.get("packages"),
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(repo_gym_compiler.render_compile_rules_markdown(report))
    entries = report.get("entries") or []
    if entries and all(e.get("status") in ("COMPILE_ERROR", "UNREADABLE_RESPONSE") for e in entries):
        return 1
    return 0


def run_prune(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    max_root_lines: int = 100,
    apply_changes: bool = False,
) -> Dict[str, Any]:
    """Identify bloated root docs and redundant/unloaded .claude/rules/*.md files."""
    repo = repo.resolve()
    files = collect_harness_files(repo)
    bloated_roots: List[Dict[str, Any]] = []
    for root_name in ROOT_HARNESS_FILES:
        if root_name not in files:
            continue
        text = files[root_name].decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        tree_lines = sum(1 for ln in text.splitlines() if TREE_LINE_RE.search(ln))
        if line_count > max_root_lines or tree_lines > 10:
            bloated_roots.append({
                "path": root_name,
                "lines": line_count,
                "target_max_lines": max_root_lines,
                "tree_lines": tree_lines,
                "suggestion": f"Trim {root_name} to <= {max_root_lines} lines; move lintable invariants into `.claude/checks/` and traps into `verigate trap`.",
            })

    probe_redundant: Set[str] = set()
    for probe_report_path in (state_dir / "probes" / "latest.json", state_dir / "probe" / "report.json"):
        if not probe_report_path.is_file():
            continue
        try:
            pdata = read_json(probe_report_path)
            for rr in pdata.get("rules") or pdata.get("results") or []:
                if isinstance(rr, dict) and str(rr.get("outcome") or rr.get("verdict") or "") == "PRUNE_REDUNDANT":
                    rp = rr.get("rule_file") or rr.get("rule") or rr.get("rule_path") or rr.get("path")
                    if rp:
                        probe_redundant.add(_strip_dot_slash(str(rp)))
        except (OSError, ValueError):
            pass

    never_loaded: Set[str] = set()
    latest_eval_path = state_dir / "runs" / "latest.json"
    if latest_eval_path.is_file():
        try:
            edata = read_json(latest_eval_path)
            rcov = edata.get("rule_coverage") or {}
            for nl in rcov.get("never_loaded_rules") or []:
                never_loaded.add(_strip_dot_slash(str(nl)))
        except (OSError, ValueError):
            pass

    compiled_keywords: Dict[str, Set[str]] = {}
    pat_rel = f"{HARNESS_CHECKS_GLOB}/patterns.json"
    if pat_rel in files:
        try:
            pdoc = json.loads(files[pat_rel].decode("utf-8", errors="replace"))
            for r in (pdoc.get("rules") or []) if isinstance(pdoc, dict) else []:
                if isinstance(r, dict) and r.get("id"):
                    toks = {t.lower() for t in WORD_TOKEN_RE.findall(str(r.get("id")) + " " + str(r.get("message") or "")) if len(t) >= 4 and t.lower() not in STOP_TOKENS}
                    compiled_keywords[str(r["id"])] = toks
        except ValueError:
            pass

    rule_candidates: List[Dict[str, Any]] = []
    for rel in sorted(files.keys()):
        if not (rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md")):
            continue
        reasons: List[str] = []
        removable = False
        if rel in probe_redundant:
            reasons.append("PRUNE_REDUNDANT in probe/report.json")
            removable = True
        if rel in never_loaded:
            reasons.append("never_loaded in runs/latest.json")
        rtext = files[rel].decode("utf-8", errors="replace")
        rtoks = {t.lower() for t in WORD_TOKEN_RE.findall(rtext) if len(t) >= 4 and t.lower() not in STOP_TOKENS}
        overlaps = [cid for cid, ctoks in compiled_keywords.items() if len(ctoks) >= 2 and len(ctoks & rtoks) >= max(2, len(ctoks) // 2 + 1)]
        if overlaps:
            reasons.append(f"overlaps compiled check(s): {', '.join(overlaps[:3])}")
        if reasons:
            rule_candidates.append({
                "path": rel,
                "removable": removable,
                "reasons": reasons,
            })

    removed: List[str] = []
    if apply_changes:
        manifest_path = state_dir / "backup" / "manifest.json"
        if not manifest_path.is_file():
            raise RepoGymError(
                f"Cannot run `prune --apply` without a snapshot at {manifest_path}. Run `repo-gym snapshot` first.",
                code="NO_SNAPSHOT",
            )
        for rc in rule_candidates:
            if rc["removable"]:
                fp = repo / rc["path"]
                if fp.is_file():
                    fp.unlink()
                    removed.append(rc["path"])

    return {
        "repo": str(repo),
        "apply": apply_changes,
        "max_root_lines": max_root_lines,
        "bloated_roots": bloated_roots,
        "rule_candidates": rule_candidates,
        "removed": removed,
    }


def render_prune_markdown(res: Dict[str, Any]) -> str:
    lines = [
        f"### repo-gym prune{' (applied)' if res.get('apply') else ' (dry-run)'}",
        "",
        f"- **Bloated root docs (> {res.get('max_root_lines', 100)} lines):** {len(res.get('bloated_roots') or [])}",
        f"- **Rule candidates:** {len(res.get('rule_candidates') or [])} | **Removed:** {len(res.get('removed') or [])}",
    ]
    for br in res.get("bloated_roots") or []:
        lines.append(f"- **`{br['path']}`:** {br['lines']} lines (tree lines: {br['tree_lines']}) — {br['suggestion']}")
    for rc in res.get("rule_candidates") or []:
        tag = "REMOVED" if rc["path"] in (res.get("removed") or []) else ("SAFE_REMOVE" if rc["removable"] else "REVIEW")
        lines.append(f"- **[{tag}]** `{rc['path']}` — {'; '.join(rc['reasons'])}")
    if not res.get("bloated_roots") and not res.get("rule_candidates"):
        lines.append("- Harness looks lean; no bloat or redundant rules detected.")
    return "\n".join(lines)


def cmd_prune(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    state_dir = resolve_state_dir(repo, args.state_dir)
    res = run_prune(
        repo=repo,
        state_dir=state_dir,
        max_root_lines=int(args.max_root_lines),
        apply_changes=bool(args.apply),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(render_prune_markdown(res))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo-gym",
        description="Mine your repo's PR history into a verified Claude Code harness with A/B PR-replay eval.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check environment, gh auth, claude CLI, and repo tooling.")
    p_doc.add_argument("--repo", default=".")
    p_doc.add_argument("--state-dir", default=None)
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_snap = sub.add_parser("snapshot", help="Backup existing CLAUDE.md, .claude/rules, and .claude/skills.")
    p_snap.add_argument("--repo", default=".")
    p_snap.add_argument("--state-dir", default=None)
    p_snap.add_argument("--json", action="store_true")
    p_snap.set_defaults(func=cmd_snapshot)

    p_rb = sub.add_parser("rollback", help="Restore exact pre-repo-gym harness state from snapshot.")
    p_rb.add_argument("--repo", default=".")
    p_rb.add_argument("--state-dir", default=None)
    p_rb.add_argument("--json", action="store_true")
    p_rb.set_defaults(func=cmd_rollback)

    p_mine = sub.add_parser("mine", help="Mine PR/git history with chronological holdout split.")
    p_mine.add_argument("--repo", default=".")
    p_mine.add_argument("--state-dir", default=None)
    p_mine.add_argument("--source", choices=["auto", "github", "git"], default="auto")
    p_mine.add_argument("--limit", type=int, default=80)
    p_mine.add_argument("--since", default=None, help="Only mine PRs/commits on or after YYYY-MM-DD.")
    p_mine.add_argument("--days", type=int, default=None, help="Only mine PRs/commits from the last N days.")
    p_mine.add_argument("--max-review-comments", type=int, default=15, help="Max stratified review comments per subsystem in digest.")
    p_mine.add_argument("--holdout-count", type=int, default=5)
    p_mine.add_argument("--max-files", type=int, default=12)
    p_mine.add_argument("--max-diff-lines", type=int, default=600)
    p_mine.add_argument("--max-prompt-chars", type=int, default=3000, help="Maximum body length in characters for mined PR/ticket prompts (default: 3000).")
    p_mine.add_argument("--include-e2e", action="store_true", help="Include browser/E2E-only test PRs (Playwright/Cypress/e2e/) in holdout selection.")
    p_mine.add_argument("--learnings-dir", default=None, help="Optional directory of markdown review-bot learnings.")
    p_mine.add_argument("--learnings-repo", default=None, help="Override target repo name(s) (comma-separated or '*').")
    p_mine.add_argument("--max-learnings", type=int, default=60, help="Max detailed learnings included in train_digest.md.")
    p_mine.add_argument("--include-meta-learnings", action="store_true", help="Include reviewer-meta learnings.")
    p_mine.add_argument("--allow-undated-learnings", action="store_true", help="Allow undated learnings when a holdout cutoff exists.")
    p_mine.add_argument("--json", action="store_true")
    p_mine.add_argument("--markdown", action="store_true")
    p_mine.set_defaults(func=cmd_mine)

    p_aud = sub.add_parser("audit-harness", help="Audit harness bloat, frontmatter, globs, symbol freshness, checks self-tests, and holdout leakage.")
    p_aud.add_argument("--repo", default=".")
    p_aud.add_argument("--state-dir", default=None)
    p_aud.add_argument("--max-claude-md-lines", type=int, default=150)
    p_aud.add_argument("--check-symbols", dest="check_symbols", action="store_true", default=True, help="Check backticked paths/symbols against HEAD.")
    p_aud.add_argument("--no-check-symbols", dest="check_symbols", action="store_false")
    p_aud.add_argument("--strict-symbols", action="store_true", help="Treat stale path/symbol references as ERRORs.")
    p_aud.add_argument("--check-hooks", dest="check_hooks", action="store_true", default=True, help="Run .claude/checks self-tests and hook latency check.")
    p_aud.add_argument("--no-check-hooks", dest="check_hooks", action="store_false")
    p_aud.add_argument("--check-all", action="store_true", help="Also audit unchanged snapshot harness files.")
    p_aud.add_argument("--strict", action="store_true")
    p_aud.add_argument("--json", action="store_true")
    p_aud.add_argument("--markdown", action="store_true")
    p_aud.set_defaults(func=cmd_audit_harness)

    p_eval = sub.add_parser("eval", help="Run isolated A/B PR-replay eval comparing baseline vs treated harness.")
    p_eval.add_argument("--repo", default=".")
    p_eval.add_argument("--state-dir", default=None)
    p_eval.add_argument("--test-cmd", required=True)
    p_eval.add_argument("--setup-cmd", default=None)
    p_eval.add_argument("--teardown-cmd", default=None, help="Optional cleanup hook run in each sandbox before removal.")
    p_eval.add_argument("--limit", type=int, default=5)
    p_eval.add_argument("--trials", type=int, default=1, help="Independent trials per (task, arm).")
    p_eval.add_argument("--workers", type=int, default=1, help="Parallel sandbox workers (default: 1).")
    p_eval.add_argument("--resume", default=None, help="Resume an interrupted run ID (or 'latest') from partial.jsonl.")
    p_eval.add_argument("--force-resume", action="store_true", help="Resume even if harness fingerprint changed.")
    p_eval.add_argument("--prompt-style", choices=["pr", "ticket"], default="pr", help="Use 'ticket' to strip post-hoc implementation/testing sections.")
    p_eval.add_argument("--skip-underspecified", action="store_true", help="Skip tasks whose tests assert exact prose strings missing from prompt/base.")
    p_eval.add_argument("--prefer-rule-covered", dest="prefer_rule_covered", action="store_true", default=True, help="Prioritize tasks touching changed .claude/rules/ files.")
    p_eval.add_argument("--no-prefer-rule-covered", dest="prefer_rule_covered", action="store_false")
    p_eval.add_argument("--calibrate-baseline", type=int, default=0, help="Pre-screen tasks with K baseline runs (fresh trials used for A/B).")
    p_eval.add_argument("--drop-always-pass", dest="drop_always_pass", action="store_true", default=True, help="Skip tasks where baseline passed K/K calibration runs (default: on).")
    p_eval.add_argument("--no-drop-always-pass", dest="drop_always_pass", action="store_false")
    p_eval.add_argument("--drop-always-fail", action="store_true", help="Also skip tasks where baseline failed 0/K calibration runs (default: off — keeps tasks only new rules may solve).")
    p_eval.add_argument("--no-harm", action="store_true", help="Non-regression check: keep tasks where baseline passed K/K calibration runs so harm/regressions are detected.")
    p_eval.add_argument("--fairness-check", action="store_true", help="Run cached LLM fairness check before replaying each holdout task.")
    p_eval.add_argument("--max-cost", type=float, default=None, help="Stop cleanly when cumulative cost (USD) reaches this limit (resumable via --resume latest).")
    p_eval.add_argument("--fail-fast-setup", dest="fail_fast_setup", action="store_true", default=True, help="Stop calibration early after 3 consecutive zero-edit tasks.")
    p_eval.add_argument("--no-fail-fast-setup", dest="fail_fast_setup", action="store_false")
    p_eval.add_argument("--blind-review", action="store_true", help="Run blind A/B diff review after eval finishes.")
    p_eval.add_argument("--max-turns", type=int, default=40)
    p_eval.add_argument("--timeout", type=int, default=1200, help="Fallback timeout in seconds.")
    p_eval.add_argument("--agent-timeout", type=int, default=None, help="Agent subprocess timeout in seconds.")
    p_eval.add_argument("--setup-timeout", type=int, default=None, help="Setup/teardown hook timeout in seconds.")
    p_eval.add_argument("--test-timeout", type=int, default=None, help="Grading test command timeout in seconds.")
    p_eval.add_argument("--isolation", choices=["archive", "worktree"], default="archive", help="Sandbox mode (default: archive hides future git history).")
    p_eval.add_argument("--isolate-claude", dest="isolate_claude", action="store_true", default=True, help="Exclude user CLAUDE.md, user settings, and MCP servers.")
    p_eval.add_argument("--no-isolate-claude", dest="isolate_claude", action="store_false")
    p_eval.add_argument("--auto-allow-test-cmd", dest="auto_allow_test_cmd", action="store_true", default=True)
    p_eval.add_argument("--no-auto-allow-test-cmd", dest="auto_allow_test_cmd", action="store_false")
    p_eval.add_argument("--model", default=None)
    p_eval.add_argument("--claude-cmd", default="claude")
    p_eval.add_argument("--permission-mode", default="acceptEdits")
    p_eval.add_argument("--allowed-tools", default=None)
    p_eval.add_argument("--arms", choices=["both", "baseline", "treated"], default="both")
    p_eval.add_argument("--verify-gold", dest="verify_gold", action="store_true", default=True)
    p_eval.add_argument("--no-verify-gold", dest="verify_gold", action="store_false")
    p_eval.add_argument("--show-titles", action="store_true", help="Show unredacted PR IDs/titles in output (default: redacted).")
    p_eval.add_argument("--keep-worktrees", action="store_true")
    p_eval.add_argument("--json", action="store_true")
    p_eval.add_argument("--markdown", action="store_true")
    p_eval.set_defaults(func=cmd_eval)

    p_diag = sub.add_parser("diagnose", help="Emit pruning brief from latest A/B eval report.")
    p_diag.add_argument("--repo", default=".")
    p_diag.add_argument("--state-dir", default=None)
    p_diag.add_argument("--run-id", default="latest")
    p_diag.add_argument("--show-titles", action="store_true", help="Show unredacted PR IDs/titles (default: redacted).")
    p_diag.add_argument("--json", action="store_true")
    p_diag.add_argument("--markdown", action="store_true")
    p_diag.set_defaults(func=cmd_diagnose)

    p_rev = sub.add_parser("review", help="Blind A/B code review of saved baseline vs treated diffs.")
    p_rev.add_argument("--repo", default=".")
    p_rev.add_argument("--state-dir", default=None)
    p_rev.add_argument("--run-id", default="latest")
    p_rev.add_argument("--claude-cmd", default="claude")
    p_rev.add_argument("--model", default=None)
    p_rev.add_argument("--timeout", type=int, default=180)
    p_rev.add_argument("--votes", type=int, default=3, help="Number of independent position-swapped judge votes per pair (default: 3).")
    p_rev.add_argument("--workers", type=int, default=3, help="Parallel judge workers (default: 3).")
    p_rev.add_argument("--providers", default=None, help="Optional comma-separated judge providers (auto|claude|codex|gemini).")
    p_rev.add_argument("--max-diff-chars", type=int, default=40000, help="Max chars per diff shown to blind reviewer (default: 40000).")
    p_rev.add_argument("--json", action="store_true")
    p_rev.add_argument("--markdown", action="store_true")
    p_rev.set_defaults(func=cmd_review)

    p_prb = sub.add_parser("probe", help="Rule-targeted micro-eval: test whether each new rule changes model behavior (KEEP / PRUNE_REDUNDANT / REWRITE_INEFFECTIVE).")
    p_prb.add_argument("--repo", default=".")
    p_prb.add_argument("--state-dir", default=None)
    p_prb.add_argument("--rules", nargs="*", default=None, help="Explicit .claude/rules/*.md paths (default: changed rules vs snapshot).")
    p_prb.add_argument("--probes-file", default=None, help="Optional JSON file of pre-written probes.")
    p_prb.add_argument("--max-rules", type=int, default=8)
    p_prb.add_argument("--probes-per-rule", type=int, default=2, help="Distinct probe tasks per rule (default: 2).")
    p_prb.add_argument("--fairness-check", dest="fairness_check", action="store_true", default=True, help="Run LLM fairness check on generated probes (default: on).")
    p_prb.add_argument("--no-fairness-check", dest="fairness_check", action="store_false")
    p_prb.add_argument("--trials", type=int, default=1)
    p_prb.add_argument("--workers", type=int, default=2)
    p_prb.add_argument("--test-cmd", default=None)
    p_prb.add_argument("--setup-cmd", default=None)
    p_prb.add_argument("--teardown-cmd", default=None)
    p_prb.add_argument("--max-turns", type=int, default=20)
    p_prb.add_argument("--timeout", type=int, default=300)
    p_prb.add_argument("--max-cost", type=float, default=None)
    p_prb.add_argument("--max-diff-chars", type=int, default=40000)
    p_prb.add_argument("--claude-cmd", default="claude")
    p_prb.add_argument("--model", default=None)
    p_prb.add_argument("--permission-mode", default="acceptEdits")
    p_prb.add_argument("--allowed-tools", default=None)
    p_prb.add_argument("--isolation", choices=["archive", "worktree"], default="archive")
    p_prb.add_argument("--isolate-claude", dest="isolate_claude", action="store_true", default=True)
    p_prb.add_argument("--no-isolate-claude", dest="isolate_claude", action="store_false")
    p_prb.add_argument("--json", action="store_true")
    p_prb.add_argument("--markdown", action="store_true")
    p_prb.set_defaults(func=cmd_probe)

    p_syn = sub.add_parser("synthesize", help="Offline multi-tree rule synthesis (dual from-scratch/review + rare-critical rescue).")
    p_syn.add_argument("--repo", default=".")
    p_syn.add_argument("--state-dir", default=None)
    p_syn.add_argument("--trees", type=int, default=6, help="Number of isolated synthesis trees (default: 6).")
    p_syn.add_argument("--workers", type=int, default=3, help="Parallel synthesis workers (default: 3).")
    p_syn.add_argument("--mode", choices=["dual", "from-scratch", "review"], default="dual")
    p_syn.add_argument("--providers", default=None, help="Optional comma-separated providers (auto|claude|codex|gemini).")
    p_syn.add_argument("--claude-cmd", default="claude")
    p_syn.add_argument("--model", default=None)
    p_syn.add_argument("--timeout", type=int, default=180)
    p_syn.add_argument("--check-rare", dest="check_rare", action="store_true", default=True, help="Verify rare+critical candidates against HEAD.")
    p_syn.add_argument("--no-check-rare", dest="check_rare", action="store_false")
    p_syn.add_argument("--verify-claims", dest="verify_claims", action="store_true", default=True, help="Verify library/runtime claims against installed lockfile versions.")
    p_syn.add_argument("--no-verify-claims", dest="verify_claims", action="store_false")
    p_syn.add_argument("--json", action="store_true")
    p_syn.add_argument("--markdown", action="store_true")
    p_syn.set_defaults(func=cmd_synthesize)

    p_guide = sub.add_parser("guide", help="Spatio-temporal task navigation brief (entrypoints, callers/callees, co-change, hotspots, rules, reviews).")
    p_guide.add_argument("--repo", default=".")
    p_guide.add_argument("--state-dir", default=None)
    p_guide.add_argument("--task", default="", help="Task description or keywords.")
    p_guide.add_argument("--files", nargs="*", default=None, help="Optional seed files.")
    p_guide.add_argument("--top", type=int, default=8)
    p_guide.add_argument("--json", action="store_true")
    p_guide.add_argument("--markdown", action="store_true")
    p_guide.set_defaults(func=cmd_guide)

    p_hooks = sub.add_parser("init-hooks", help="Install standalone <2s Claude Code hooks and ENABLE_LSP_TOOL=1 into .claude/settings.json.")
    p_hooks.add_argument("--repo", default=".")
    p_hooks.add_argument("--with-stop-tests", action="store_true", help="Also run targeted stale/changed tests in the Stop hook (opt-in).")
    p_hooks.add_argument("--stop-test-cmd", default=None, help="Custom test command for Stop hook (opt-in).")
    p_hooks.add_argument("--enable-lsp", dest="enable_lsp", action="store_true", default=True)
    p_hooks.add_argument("--no-enable-lsp", dest="enable_lsp", action="store_false")
    p_hooks.add_argument("--max-stop-rounds", type=int, default=2, help="Max automatic Stop hook repair rounds (default: 2).")
    p_hooks.add_argument("--block-suppressions", dest="block_suppressions", action="store_true", default=True)
    p_hooks.add_argument("--no-block-suppressions", dest="block_suppressions", action="store_false")
    p_hooks.add_argument("--allow-tsc-stop", action="store_true", help="Fallback to `tsc --noEmit` in Stop hook when `tsgo` is unavailable.")
    p_hooks.add_argument("--force", action="store_true", help="Overwrite existing config.json/patterns.json.")
    p_hooks.add_argument("--json", action="store_true")
    p_hooks.add_argument("--markdown", action="store_true")
    p_hooks.set_defaults(func=cmd_init_hooks)

    p_cmp = sub.add_parser("compile-rules", help="Compile mined PR review lessons into self-tested .claude/checks/ rules or verigate traps.")
    p_cmp.add_argument("--repo", default=".")
    p_cmp.add_argument("--state-dir", default=None)
    p_cmp.add_argument("--candidates-file", default=None, help="Optional JSON file of rules/traps/clusters (default: synthesis/report.json).")
    p_cmp.add_argument("--no-llm", action="store_true", help="Validate supplied rules deterministically without calling Claude CLI.")
    p_cmp.add_argument("--claude-cmd", default="claude")
    p_cmp.add_argument("--model", default=None)
    p_cmp.add_argument("--timeout", type=int, default=120)
    p_cmp.add_argument("--max-existing-files", type=int, default=10)
    p_cmp.add_argument("--max-existing-ratio", type=float, default=0.15)
    p_cmp.add_argument("--no-verigate-apply", action="store_true", help="Emit verigate trap add commands without running them.")
    p_cmp.add_argument("--fallback-rules", action="store_true", help="Write terse .claude/rules/repo-gym-traps.md if verigate is unavailable.")
    p_cmp.add_argument("--dry-run", action="store_true")
    p_cmp.add_argument("--json", action="store_true")
    p_cmp.add_argument("--markdown", action="store_true")
    p_cmp.set_defaults(func=cmd_compile_rules)

    p_pru = sub.add_parser("prune", help="Find bloated root docs and redundant/unloaded .claude/rules/*.md files.")
    p_pru.add_argument("--repo", default=".")
    p_pru.add_argument("--state-dir", default=None)
    p_pru.add_argument("--max-root-lines", type=int, default=100)
    p_pru.add_argument("--apply", action="store_true", help="Delete PRUNE_REDUNDANT .claude/rules/*.md files (requires snapshot).")
    p_pru.add_argument("--json", action="store_true")
    p_pru.add_argument("--markdown", action="store_true")
    p_pru.set_defaults(func=cmd_prune)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RepoGymError as exc:
        sys.stderr.write(f"[{exc.code}] {exc}\n")
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("Interrupted.\n")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
