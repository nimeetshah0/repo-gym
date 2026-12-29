#!/usr/bin/env python3
"""repo-gym: Mine PR history into a verified Claude Code harness with A/B PR-replay eval."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

VERSION = "0.2.0"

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


def run_cmd(
    args: Sequence[str],
    cwd: Optional[pathlib.Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd else None,
            env=env,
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
    return (
        norm == "CLAUDE.md"
        or norm == ".claude"
        or norm == HARNESS_RULE_GLOB
        or norm == HARNESS_SKILL_GLOB
        or norm.startswith(HARNESS_RULE_GLOB + "/")
        or norm.startswith(HARNESS_SKILL_GLOB + "/")
    )


def collect_harness_files(repo: pathlib.Path) -> Dict[str, bytes]:
    """Return mapping of relative POSIX harness path -> raw bytes."""
    found: Dict[str, bytes] = {}
    claude_md = repo / "CLAUDE.md"
    if claude_md.is_file():
        found["CLAUDE.md"] = claude_md.read_bytes()

    for sub in (HARNESS_RULE_GLOB, HARNESS_SKILL_GLOB):
        base = repo / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file():
                rel = p.relative_to(repo).as_posix()
                found[rel] = p.read_bytes()
    return dict(sorted(found.items()))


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


def sanitize_prompt(title: str, body: str) -> str:
    """Build a clean task prompt from PR/commit title & body without leaking diffs or SHAs."""
    text = (body or "").strip()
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
    if len(cleaned_body) > 3000:
        cleaned_body = cleaned_body[:3000].rstrip() + "\n...(truncated)"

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


def is_item_eligible(item: Dict[str, Any], max_files: int, max_diff_lines: int) -> Tuple[bool, str]:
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
    title = str(item.get("title", "") or "").strip()
    if len(title) < 8:
        return False, "title_too_short"
    return True, "eligible"


def select_holdout_and_train(
    items: Sequence[Dict[str, Any]],
    holdout_count: int = 5,
    max_files: int = 12,
    max_diff_lines: int = 600,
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
        eligible, _ = is_item_eligible(item, max_files=max_files, max_diff_lines=max_diff_lines)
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


def glob_matches_any(pattern: str, tracked_files: Sequence[str]) -> bool:
    """Match a POSIX glob pattern (supporting **/) against tracked repo paths."""
    pat = pattern.replace("\\", "/").lstrip("./").strip()
    if not pat:
        return False
    # Build regex for ** support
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


def compute_scorecard(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute A/B scorecard and honest verdict from per-task paired results."""
    validated_count = len(results)
    baseline_passed = 0
    treated_passed = 0
    fixed_by_harness = 0
    regressed_by_harness = 0
    both_pass = 0
    both_fail = 0

    b_turns: List[float] = []
    t_turns: List[float] = []
    b_durs: List[float] = []
    t_durs: List[float] = []
    b_costs: List[float] = []
    t_costs: List[float] = []
    b_recalls: List[float] = []
    t_recalls: List[float] = []

    for r in results:
        base = r.get("baseline") or {}
        treat = r.get("treated") or {}
        bp = bool(base.get("passed"))
        tp = bool(treat.get("passed"))
        if bp:
            baseline_passed += 1
        if tp:
            treated_passed += 1
        if bp and tp:
            both_pass += 1
        elif not bp and tp:
            fixed_by_harness += 1
        elif bp and not tp:
            regressed_by_harness += 1
        else:
            both_fail += 1

        if base.get("num_turns") is not None:
            b_turns.append(float(base["num_turns"]))
        if treat.get("num_turns") is not None:
            t_turns.append(float(treat["num_turns"]))
        if base.get("duration_sec") is not None:
            b_durs.append(float(base["duration_sec"]))
        if treat.get("duration_sec") is not None:
            t_durs.append(float(treat["duration_sec"]))
        if base.get("cost_usd") is not None:
            b_costs.append(float(base["cost_usd"]))
        if treat.get("cost_usd") is not None:
            t_costs.append(float(treat["cost_usd"]))
        if base.get("file_recall") is not None:
            b_recalls.append(float(base["file_recall"]))
        if treat.get("file_recall") is not None:
            t_recalls.append(float(treat["file_recall"]))

    mean_b_turns = _safe_mean(b_turns)
    mean_t_turns = _safe_mean(t_turns)
    mean_b_dur = _safe_mean(b_durs)
    mean_t_dur = _safe_mean(t_durs)

    turns_reduction_pct: Optional[float] = None
    if mean_b_turns and mean_b_turns > 0 and mean_t_turns is not None:
        turns_reduction_pct = round(((mean_b_turns - mean_t_turns) / mean_b_turns) * 100.0, 1)

    dur_reduction_pct: Optional[float] = None
    if mean_b_dur and mean_b_dur > 0 and mean_t_dur is not None:
        dur_reduction_pct = round(((mean_b_dur - mean_t_dur) / mean_b_dur) * 100.0, 1)

    notes: List[str] = []
    if validated_count == 0 or (baseline_passed == 0 and treated_passed == 0):
        verdict = "INCONCLUSIVE"
        if validated_count == 0:
            notes.append("No validated F2P holdout tasks ran.")
        else:
            notes.append("Both baseline and treated passed 0 tasks; raise --max-turns or check task difficulty/setup.")
    elif treated_passed < baseline_passed or (regressed_by_harness > 0 and treated_passed <= baseline_passed):
        verdict = "REGRESSED"
        notes.append(f"Harness regressed {regressed_by_harness} task(s) (baseline {baseline_passed} -> treated {treated_passed}).")
    elif treated_passed > baseline_passed:
        verdict = "IMPROVED"
        if regressed_by_harness > 0:
            notes.append(f"Warning: net gain, but {regressed_by_harness} task(s) regressed.")
    elif (
        treated_passed == baseline_passed
        and treated_passed > 0
        and regressed_by_harness == 0
        and (
            (turns_reduction_pct is not None and turns_reduction_pct >= 15.0)
            or (dur_reduction_pct is not None and dur_reduction_pct >= 20.0)
        )
    ):
        verdict = "IMPROVED_EFFICIENCY"
        notes.append("Equal pass rate with meaningful reduction in turns or duration.")
    else:
        verdict = "NEUTRAL"
        notes.append("No meaningful pass-rate or efficiency change detected.")

    return {
        "verdict": verdict,
        "notes": notes,
        "validated_count": validated_count,
        "baseline_passed": baseline_passed,
        "treated_passed": treated_passed,
        "fixed_by_harness": fixed_by_harness,
        "regressed_by_harness": regressed_by_harness,
        "both_pass": both_pass,
        "both_fail": both_fail,
        "mean_baseline_turns": mean_b_turns,
        "mean_treated_turns": mean_t_turns,
        "median_baseline_turns": _safe_median(b_turns),
        "median_treated_turns": _safe_median(t_turns),
        "turns_reduction_pct": turns_reduction_pct,
        "mean_baseline_duration_sec": mean_b_dur,
        "mean_treated_duration_sec": mean_t_dur,
        "duration_reduction_pct": dur_reduction_pct,
        "mean_baseline_cost_usd": _safe_mean(b_costs),
        "mean_treated_cost_usd": _safe_mean(t_costs),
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

    return {"languages": languages, "test_hints": test_hints}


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
    hints = detect_tooling_hints(repo)

    payload = {
        "version": VERSION,
        "repo": str(repo),
        "state_dir": str(state_dir),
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
        "languages": hints["languages"],
        "test_hints": hints["test_hints"],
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
        if hints["test_hints"]:
            print(f"  Test hints:  {', '.join(hints['test_hints'])}")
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
    for rel_dir in (HARNESS_SKILL_GLOB, HARNESS_RULE_GLOB, ".claude"):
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

def _mine_github_prs(repo: pathlib.Path, owner: str, name: str, limit: int) -> List[Dict[str, Any]]:
    list_proc = run_cmd(
        ["gh", "pr", "list", "--state", "merged", "--limit", str(limit), "--json", "number"],
        cwd=repo,
        timeout=60,
    )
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
                " reviewThreads(first: 40) { nodes { path comments(first: 10) { nodes { body author { login } } } } }"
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
                # Fallback: search local git log for squash commit referencing (#num)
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
            review_comments: List[Dict[str, str]] = []
            for thread in ((pr.get("reviewThreads") or {}).get("nodes") or []):
                tpath = (thread or {}).get("path") or ""
                for c in ((thread or {}).get("comments") or {}).get("nodes") or []:
                    body = (c or {}).get("body") or ""
                    c_author = ((c or {}).get("author") or {}).get("login") or ""
                    if body.strip() and c_author.lower() not in BOT_AUTHORS:
                        review_comments.append({"path": tpath, "author": c_author, "body": body.strip()})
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


def _mine_git_commits(repo: pathlib.Path, limit: int) -> List[Dict[str, Any]]:
    sep_rec = "\x1e"
    sep_fld = "\x1f"
    fmt = f"{sep_rec}%H{sep_fld}%P{sep_fld}%aI{sep_fld}%an{sep_fld}%s{sep_fld}%b{sep_fld}"
    proc = run_cmd(
        ["git", "log", "--first-parent", "-n", str(limit), f"--format={fmt}", "--numstat"],
        cwd=repo,
        timeout=60,
        check=True,
    )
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


def build_train_digest(
    repo: pathlib.Path,
    train_items: Sequence[Dict[str, Any]],
    holdout_count: int,
    cutoff_ts: float,
    source_used: str,
    learnings_result: Optional[Dict[str, Any]] = None,
) -> str:
    hints = detect_tooling_hints(repo)
    existing_harness = sorted(collect_harness_files(repo).keys())

    review_by_subsystem: Dict[str, List[Tuple[str, str, str]]] = collections.defaultdict(list)
    bugfix_files: collections.Counter[str] = collections.Counter()
    bugfix_subsystems: collections.Counter[str] = collections.Counter()
    bugfix_examples: List[Tuple[str, str, List[str]]] = []
    cochange_pairs: collections.Counter[Tuple[str, str]] = collections.Counter()
    revert_titles: List[str] = []

    for item in train_items:
        title = str(item.get("title", "")).strip()
        item_id = str(item.get("id", ""))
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
            body = rc.get("body", "").strip()
            if len(body) < 15:
                continue
            compact = " ".join(body.split())
            if len(compact) > 260:
                compact = compact[:260] + "..."
            sub = subsystem_for_path(rc.get("path", "") or "")
            review_by_subsystem[sub].append((item_id, rc.get("path", ""), compact))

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
            lines.append(f"\n### `{sub}` ({len(comments)} comment(s))")
            for item_id, path, compact in comments[:10]:
                loc = f"`{path}`" if path else "(general)"
                lines.append(f"- `{item_id}` {loc}: {compact}")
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
                items = _mine_github_prs(repo, gh_repo[0], gh_repo[1], limit=args.limit)
                source_used = "github"
            except RepoGymError as exc:
                if source_req == "github":
                    raise
                sys.stderr.write(f"warning: GitHub PR mining failed ({exc}); falling back to git log.\n")
        elif source_req == "github":
            raise RepoGymError("GitHub source requested, but gh CLI auth or GitHub remote is unavailable.", code="GH_UNAVAILABLE")

    if not items:
        items = _mine_git_commits(repo, limit=args.limit)
        source_used = "git"

    holdout_raw, train_items, cutoff_ts = select_holdout_and_train(
        items,
        holdout_count=args.holdout_count,
        max_files=args.max_files,
        max_diff_lines=args.max_diff_lines,
    )

    # Clear old holdout patches before writing new ones
    for old_patch in holdout_dir.glob("*.test.patch"):
        old_patch.unlink()

    sealed_tasks: List[Dict[str, Any]] = []
    for item in holdout_raw:
        item_id = str(item["id"])
        base = item["base_commit"]
        head = item["head_commit"]
        files = item.get("files", [])
        prod_files = [f for f in files if classify_path(f) == "prod"]
        test_files = [f for f in files if classify_path(f) == "test"]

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

        sealed_tasks.append({
            "id": item_id,
            "pr_number": item.get("pr_number"),
            "title": item.get("title", ""),
            "timestamp": item.get("timestamp", ""),
            "base_commit": base,
            "head_commit": head,
            "prompt": sanitize_prompt(item.get("title", ""), item.get("body", "")),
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

    digest_md = build_train_digest(
        repo,
        train_items,
        len(sealed_tasks),
        cutoff_ts,
        source_used,
        learnings_result=learnings_result,
    )
    digest_path = state_dir / "train_digest.md"
    digest_path.write_text(digest_md, encoding="utf-8")

    summary: Dict[str, Any] = {
        "source": source_used,
        "state_dir": str(state_dir),
        "train_digest_path": str(digest_path),
        "holdout_manifest_path": str(state_dir / "holdout.json"),
        "total_mined": len(items),
        "train_count": len(train_items),
        "holdout_count": len(sealed_tasks),
        "cutoff_ts": cutoff_ts,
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

def audit_harness(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    max_claude_md_lines: int = 150,
) -> Dict[str, Any]:
    files = collect_harness_files(repo)
    tracked = git_tracked_files(repo)
    findings: List[Dict[str, str]] = []

    def add(severity: str, code: str, path: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "path": path, "message": message})

    # 1. CLAUDE.md bloat check
    if "CLAUDE.md" in files:
        text = files["CLAUDE.md"].decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        if line_count > max_claude_md_lines:
            add("ERROR", "CLAUDE_MD_BLOAT", "CLAUDE.md", f"CLAUDE.md has {line_count} lines (max {max_claude_md_lines}). Move subsystem details to .claude/rules/.")
        elif line_count > 120:
            add("WARN", "CLAUDE_MD_BLOAT", "CLAUDE.md", f"CLAUDE.md has {line_count} lines (>120 warning threshold). Consider trimming.")
        tree_lines = sum(1 for ln in text.splitlines() if TREE_LINE_RE.search(ln))
        if tree_lines > 15:
            add("ERROR", "CLAUDE_MD_BLOAT", "CLAUDE.md", f"CLAUDE.md contains {tree_lines} directory-tree dump lines (>15). Keep only non-obvious architecture notes.")

    # 2. Rule frontmatter & dead glob check
    for rel, raw in files.items():
        if rel.startswith(HARNESS_RULE_GLOB + "/") and rel.endswith(".md"):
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

    # 4. Holdout leakage check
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
                text = raw.decode("utf-8", errors="replace")
                if pr_num is not None:
                    pr_pat = re.compile(rf"(?:#{pr_num}\b|\bPR\s+{pr_num}\b)", re.IGNORECASE)
                    if pr_pat.search(text):
                        add("ERROR", "HOLDOUT_LEAKAGE", rel, f"References holdout PR #{pr_num} ({task_id}).")
                for sha_label, sha_val in (("head", head_sha), ("base", base_sha)):
                    if len(sha_val) >= 7:
                        prefix = sha_val[:7]
                        if re.search(rf"\b{re.escape(prefix)}[0-9a-f]*\b", text, re.IGNORECASE):
                            add("ERROR", "HOLDOUT_LEAKAGE", rel, f"References holdout {sha_label} commit SHA {prefix} ({task_id}).")
                if holdout_ngrams:
                    harness_ngrams = extract_word_ngrams(text, n=5)
                    overlap = sorted(harness_ngrams & holdout_ngrams)
                    if overlap:
                        add("ERROR", "HOLDOUT_LEAKAGE", rel, f"5-gram overlap with holdout task {task_id}: '{overlap[0]}'.")

    errors = [f for f in findings if f["severity"] == "ERROR"]
    warnings = [f for f in findings if f["severity"] == "WARN"]
    fingerprint = compute_harness_fingerprint(files)
    result = {
        "repo": str(repo),
        "harness_files": sorted(files.keys()),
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
    result = audit_harness(repo, state_dir, max_claude_md_lines=args.max_claude_md_lines)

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
    claude_md = worktree / "CLAUDE.md"
    if claude_md.is_file():
        claude_md.unlink()
    for sub in (HARNESS_RULE_GLOB, HARNESS_SKILL_GLOB):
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
        written.add(rel.replace("\\", "/"))
    return written


def _create_worktree(repo: pathlib.Path, wt_path: pathlib.Path, rev: str) -> None:
    if wt_path.exists():
        run_cmd(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run_cmd(["git", "worktree", "add", "--detach", str(wt_path), rev], cwd=repo, check=True)


def _remove_worktree(repo: pathlib.Path, wt_path: pathlib.Path) -> None:
    run_cmd(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    run_cmd(["git", "worktree", "prune"], cwd=repo)


def _format_test_cmd(template: str, test_files: Sequence[str]) -> str:
    if "{test_files}" not in template:
        return template
    quoted = " ".join(shlex.quote(f) for f in test_files)
    return template.replace("{test_files}", quoted)


def _restore_test_files(worktree: pathlib.Path, task: Dict[str, Any]) -> None:
    base_commit = task["base_commit"]
    exist_map = task.get("test_files_exist_at_base") or {}
    for tf in task.get("test_files", []):
        existed = exist_map.get(tf)
        if existed is None:
            existed = git_file_exists_at(worktree, base_commit, tf)
        target = worktree / tf
        if existed:
            run_cmd(["git", "checkout", base_commit, "--", tf], cwd=worktree)
        else:
            if target.is_file():
                target.unlink()


def _parse_agent_json(stdout: str) -> Dict[str, Any]:
    parsed: Dict[str, Any] = {
        "num_turns": None,
        "cost_usd": None,
        "duration_ms": None,
        "usage": None,
        "is_error": False,
        "result_text": "",
    }
    text = (stdout or "").strip()
    if not text:
        return parsed
    data: Any = None
    try:
        data = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    continue
    if not isinstance(data, dict):
        parsed["result_text"] = text[:1000]
        return parsed
    parsed["num_turns"] = data.get("num_turns")
    parsed["cost_usd"] = data.get("total_cost_usd") if data.get("total_cost_usd") is not None else data.get("cost_usd")
    parsed["duration_ms"] = data.get("duration_ms")
    parsed["usage"] = data.get("usage")
    parsed["is_error"] = bool(data.get("is_error", False))
    parsed["result_text"] = str(data.get("result") or "")[:1000]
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
    verify_gold: bool,
    timeout: int,
) -> Tuple[str, str]:
    task_id = task["id"]
    wt_base = run_wt_root / f"{task_id}-preflight-base"
    wt_head = run_wt_root / f"{task_id}-preflight-head"
    test_cmd = _format_test_cmd(test_cmd_tmpl, task["test_files"])

    try:
        _create_worktree(repo, wt_base, task["base_commit"])
        if setup_cmd:
            s_proc = run_shell(setup_cmd, cwd=wt_base, timeout=timeout)
            if s_proc.returncode != 0:
                return "SKIPPED_ENV_BROKEN", f"setup_cmd failed at base: {s_proc.stderr.strip() or s_proc.stdout.strip()}"

        _restore_test_files(wt_base, task)
        apply_proc = run_cmd(["git", "apply", task["test_patch_path"]], cwd=wt_base)
        if apply_proc.returncode != 0:
            return "SKIPPED_PATCH_CONFLICT", apply_proc.stderr.strip()

        t_proc = run_shell(test_cmd, cwd=wt_base, timeout=timeout)
        if t_proc.returncode == 0:
            return "SKIPPED_ALREADY_PASSES", "test_cmd passed on base commit with test patch applied."
    finally:
        _remove_worktree(repo, wt_base)

    if verify_gold:
        try:
            _create_worktree(repo, wt_head, task["head_commit"])
            if setup_cmd:
                s_proc = run_shell(setup_cmd, cwd=wt_head, timeout=timeout)
                if s_proc.returncode != 0:
                    return "SKIPPED_ENV_BROKEN", f"setup_cmd failed at head: {s_proc.stderr.strip() or s_proc.stdout.strip()}"
            t_proc = run_shell(test_cmd, cwd=wt_head, timeout=timeout)
            if t_proc.returncode != 0:
                tail = (t_proc.stderr + "\n" + t_proc.stdout).strip()[-500:]
                return "SKIPPED_ENV_BROKEN", f"test_cmd failed at head commit ({t_proc.returncode}): {tail}"
        finally:
            _remove_worktree(repo, wt_head)

    return "VALID", ""


def _run_arm(
    repo: pathlib.Path,
    wt_path: pathlib.Path,
    task: Dict[str, Any],
    arm_name: str,
    harness_files: Dict[str, bytes],
    test_cmd_tmpl: str,
    setup_cmd: Optional[str],
    claude_cmd: str,
    max_turns: int,
    timeout: int,
    permission_mode: str,
    allowed_tools: Optional[str],
    model: Optional[str],
    keep_worktrees: bool,
) -> Dict[str, Any]:
    start = time.monotonic()
    test_cmd = _format_test_cmd(test_cmd_tmpl, task["test_files"])
    try:
        _create_worktree(repo, wt_path, task["base_commit"])
        overlaid = _overlay_harness(wt_path, harness_files)

        if setup_cmd:
            s_proc = run_shell(setup_cmd, cwd=wt_path, timeout=timeout)
            if s_proc.returncode != 0:
                return {
                    "arm": arm_name,
                    "passed": False,
                    "error": f"setup_cmd failed: {(s_proc.stderr or s_proc.stdout).strip()[-400:]}",
                    "duration_sec": round(time.monotonic() - start, 2),
                    "num_turns": None,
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
            task["prompt"],
            "--output-format",
            "json",
            "--no-session-persistence",
            "--max-turns",
            str(max_turns),
            "--permission-mode",
            permission_mode,
        ]
        if allowed_tools:
            cmd.extend(["--allowedTools", allowed_tools])
        if model:
            cmd.extend(["--model", model])

        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"

        timed_out = False
        agent_stdout = ""
        agent_stderr = ""
        agent_rc = 0
        try:
            a_proc = run_cmd(cmd, cwd=wt_path, env=env, timeout=timeout)
            agent_stdout = a_proc.stdout
            agent_stderr = a_proc.stderr
            agent_rc = a_proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            agent_stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            agent_stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            agent_rc = -1

        parsed = _parse_agent_json(agent_stdout)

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

        prod_set = set(task.get("prod_files") or [])
        file_recall = (
            round(len(prod_set & set(edited_files)) / len(prod_set), 3)
            if prod_set
            else 0.0
        )

        # Diff stat excluding harness files
        diff_args = ["git", "diff", "--stat", "--", ".", ":!CLAUDE.md", f":!{HARNESS_RULE_GLOB}", f":!{HARNESS_SKILL_GLOB}"]
        diff_stat_proc = run_cmd(diff_args, cwd=wt_path)

        # Anti-cheat grading: restore test files & apply sealed test patch
        _restore_test_files(wt_path, task)
        apply_proc = run_cmd(["git", "apply", task["test_patch_path"]], cwd=wt_path)
        if apply_proc.returncode != 0:
            test_rc = -2
            test_tail = f"Failed to apply sealed test patch: {apply_proc.stderr.strip()}"
            passed = False
        else:
            t_proc = run_shell(test_cmd, cwd=wt_path, timeout=timeout)
            test_rc = t_proc.returncode
            passed = test_rc == 0
            test_tail = (t_proc.stderr + "\n" + t_proc.stdout).strip()[-800:]

        error_msg = ""
        if timed_out:
            error_msg = f"agent timed out after {timeout}s"
        elif agent_rc != 0 and not passed:
            error_msg = agent_stderr.strip()[-400:] or f"agent exited with {agent_rc}"

        return {
            "arm": arm_name,
            "passed": passed,
            "timed_out": timed_out,
            "agent_exit_code": agent_rc,
            "agent_is_error": parsed["is_error"],
            "error": error_msg,
            "duration_sec": round(time.monotonic() - start, 2),
            "num_turns": parsed["num_turns"],
            "cost_usd": parsed["cost_usd"],
            "duration_ms": parsed["duration_ms"],
            "usage": parsed["usage"],
            "files_edited": sorted(set(edited_files)),
            "file_recall": file_recall,
            "test_exit_code": test_rc,
            "test_log_tail": test_tail,
            "diff_stat": diff_stat_proc.stdout.strip(),
        }
    finally:
        if not keep_worktrees:
            _remove_worktree(repo, wt_path)


def render_scorecard_markdown(report: Dict[str, Any]) -> str:
    sc = report["scorecard"]
    turns_delta = f"{sc['turns_reduction_pct']:+.1f}% saved" if sc["turns_reduction_pct"] is not None else "n/a"
    dur_delta = f"{sc['duration_reduction_pct']:+.1f}% saved" if sc["duration_reduction_pct"] is not None else "n/a"
    mean_b_turns = sc["mean_baseline_turns"] if sc["mean_baseline_turns"] is not None else "n/a"
    mean_t_turns = sc["mean_treated_turns"] if sc["mean_treated_turns"] is not None else "n/a"
    mean_b_dur = sc["mean_baseline_duration_sec"] if sc["mean_baseline_duration_sec"] is not None else "n/a"
    mean_t_dur = sc["mean_treated_duration_sec"] if sc["mean_treated_duration_sec"] is not None else "n/a"
    mean_b_rec = sc["mean_baseline_file_recall"] if sc["mean_baseline_file_recall"] is not None else "n/a"
    mean_t_rec = sc["mean_treated_file_recall"] if sc["mean_treated_file_recall"] is not None else "n/a"

    lines: List[str] = [
        f"### repo-gym eval Scorecard — **{sc['verdict']}**",
        "",
        f"- **Run ID:** `{report['run_id']}`",
        f"- **Validated F2P tasks:** {sc['validated_count']} (skipped: {len(report.get('skipped', []))})",
        f"- **Baseline fingerprint:** `{report['baseline_fingerprint'][:12]}` | **Treated fingerprint:** `{report['treated_fingerprint'][:12]}`",
        "",
        "| Metric | Baseline | Treated | Delta |",
        "| :--- | :---: | :---: | :---: |",
        f"| Pass rate | {sc['baseline_passed']}/{sc['validated_count']} | {sc['treated_passed']}/{sc['validated_count']} | {sc['treated_passed'] - sc['baseline_passed']:+d} |",
        f"| Mean turns | {mean_b_turns} | {mean_t_turns} | {turns_delta} |",
        f"| Mean duration (s) | {mean_b_dur} | {mean_t_dur} | {dur_delta} |",
        f"| Mean file recall | {mean_b_rec} | {mean_t_rec} | — |",
        "",
        f"- Fixed by harness: **{sc['fixed_by_harness']}** | Regressed by harness: **{sc['regressed_by_harness']}** | Both pass: **{sc['both_pass']}** | Both fail: **{sc['both_fail']}**",
    ]
    for note in sc.get("notes", []):
        lines.append(f"- Note: {note}")

    if report.get("results"):
        lines.extend([
            "",
            "| Task | Title | Baseline | Treated |",
            "| :--- | :--- | :---: | :---: |",
        ])
        for r in report["results"]:
            bp = "PASS" if (r.get("baseline") or {}).get("passed") else "FAIL"
            tp = "PASS" if (r.get("treated") or {}).get("passed") else "FAIL"
            short_title = (r.get("title") or "")[:60]
            lines.append(f"| `{r['id']}` | {short_title} | {bp} | {tp} |")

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
    run_wt_root = state_dir / "worktrees" / run_id
    run_dir = state_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    validated: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for task in holdout.get("tasks", []):
        if len(validated) >= args.limit:
            break
        status, detail = _run_preflight_task(
            repo=repo,
            run_wt_root=run_wt_root,
            task=task,
            test_cmd_tmpl=args.test_cmd,
            setup_cmd=args.setup_cmd,
            verify_gold=args.verify_gold,
            timeout=args.timeout,
        )
        if status == "VALID":
            validated.append(task)
        else:
            skipped.append({"id": task["id"], "reason": status, "detail": detail})

    results: List[Dict[str, Any]] = []
    arms_to_run = ["baseline", "treated"] if args.arms == "both" else [args.arms]

    for task in validated:
        row: Dict[str, Any] = {
            "id": task["id"],
            "title": task.get("title", ""),
            "prod_files": task.get("prod_files", []),
            "baseline": None,
            "treated": None,
        }
        for arm in arms_to_run:
            h_files = baseline_files if arm == "baseline" else treated_files
            wt_path = run_wt_root / f"{task['id']}-{arm}"
            arm_res = _run_arm(
                repo=repo,
                wt_path=wt_path,
                task=task,
                arm_name=arm,
                harness_files=h_files,
                test_cmd_tmpl=args.test_cmd,
                setup_cmd=args.setup_cmd,
                claude_cmd=args.claude_cmd,
                max_turns=args.max_turns,
                timeout=args.timeout,
                permission_mode=args.permission_mode,
                allowed_tools=args.allowed_tools,
                model=args.model,
                keep_worktrees=args.keep_worktrees,
            )
            row[arm] = arm_res
        results.append(row)

    scorecard = compute_scorecard(results)
    report = {
        "version": VERSION,
        "run_id": run_id,
        "repo": str(repo),
        "test_cmd": args.test_cmd,
        "setup_cmd": args.setup_cmd,
        "arms": args.arms,
        "baseline_fingerprint": baseline_fp,
        "treated_fingerprint": treated_fp,
        "skipped": skipped,
        "results": results,
        "scorecard": scorecard,
    }
    write_json(run_dir / "report.json", report)
    write_json(state_dir / "runs" / "latest.json", report)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_scorecard_markdown(report))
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
    if args.run_id == "latest":
        report_path = state_dir / "runs" / "latest.json"
    else:
        report_path = state_dir / "runs" / args.run_id / "report.json"

    if not report_path.is_file():
        raise RepoGymError(f"Eval report not found at {report_path}", code="NO_REPORT")

    report = read_json(report_path)
    sc = report["scorecard"]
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
        items.append({
            "id": r["id"],
            "title": r.get("title", ""),
            "category": category,
            "baseline_passed": bp,
            "treated_passed": tp,
            "baseline_turns": base.get("num_turns"),
            "treated_turns": treat.get("num_turns"),
            "baseline_recall": base.get("file_recall"),
            "treated_recall": treat.get("file_recall"),
            "active_rules": active_rules,
            "treated_error_tail": (treat.get("test_log_tail") or treat.get("error") or "")[-400:],
        })

    payload = {
        "run_id": report["run_id"],
        "verdict": sc["verdict"],
        "items": items,
        "guidance": (
            "Refine using GENERAL repository principles only (never add hints for specific holdout tasks). "
            "Prune noisy or conflicting rules in CLAUDE.md / .claude/rules/. "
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
# Argument Parser & Entry Point
# ---------------------------------------------------------------------------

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
    p_mine.add_argument("--holdout-count", type=int, default=5)
    p_mine.add_argument("--max-files", type=int, default=12)
    p_mine.add_argument("--max-diff-lines", type=int, default=600)
    p_mine.add_argument("--learnings-dir", default=None, help="Optional directory of markdown review-bot learnings.")
    p_mine.add_argument("--learnings-repo", default=None, help="Override target repo name(s) (comma-separated or '*').")
    p_mine.add_argument("--max-learnings", type=int, default=60, help="Max detailed learnings included in train_digest.md.")
    p_mine.add_argument("--include-meta-learnings", action="store_true", help="Include reviewer-meta learnings.")
    p_mine.add_argument("--allow-undated-learnings", action="store_true", help="Allow undated learnings when a holdout cutoff exists.")
    p_mine.add_argument("--json", action="store_true")
    p_mine.add_argument("--markdown", action="store_true")
    p_mine.set_defaults(func=cmd_mine)

    p_aud = sub.add_parser("audit-harness", help="Audit harness bloat, frontmatter, globs, and holdout leakage.")
    p_aud.add_argument("--repo", default=".")
    p_aud.add_argument("--state-dir", default=None)
    p_aud.add_argument("--max-claude-md-lines", type=int, default=150)
    p_aud.add_argument("--strict", action="store_true")
    p_aud.add_argument("--json", action="store_true")
    p_aud.add_argument("--markdown", action="store_true")
    p_aud.set_defaults(func=cmd_audit_harness)

    p_eval = sub.add_parser("eval", help="Run isolated A/B PR-replay eval comparing baseline vs treated harness.")
    p_eval.add_argument("--repo", default=".")
    p_eval.add_argument("--state-dir", default=None)
    p_eval.add_argument("--test-cmd", required=True)
    p_eval.add_argument("--setup-cmd", default=None)
    p_eval.add_argument("--limit", type=int, default=5)
    p_eval.add_argument("--max-turns", type=int, default=25)
    p_eval.add_argument("--timeout", type=int, default=300)
    p_eval.add_argument("--model", default=None)
    p_eval.add_argument("--claude-cmd", default="claude")
    p_eval.add_argument("--permission-mode", default="acceptEdits")
    p_eval.add_argument("--allowed-tools", default=None)
    p_eval.add_argument("--arms", choices=["both", "baseline", "treated"], default="both")
    p_eval.add_argument("--verify-gold", dest="verify_gold", action="store_true", default=True)
    p_eval.add_argument("--no-verify-gold", dest="verify_gold", action="store_false")
    p_eval.add_argument("--keep-worktrees", action="store_true")
    p_eval.add_argument("--json", action="store_true")
    p_eval.add_argument("--markdown", action="store_true")
    p_eval.set_defaults(func=cmd_eval)

    p_diag = sub.add_parser("diagnose", help="Emit pruning brief from latest A/B eval report.")
    p_diag.add_argument("--repo", default=".")
    p_diag.add_argument("--state-dir", default=None)
    p_diag.add_argument("--run-id", default="latest")
    p_diag.add_argument("--json", action="store_true")
    p_diag.add_argument("--markdown", action="store_true")
    p_diag.set_defaults(func=cmd_diagnose)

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
