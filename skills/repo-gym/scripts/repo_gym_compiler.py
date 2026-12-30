#!/usr/bin/env python3
"""repo_gym_compiler: Compile mined PR review lessons into self-tested deterministic checks or verigate traps."""

from __future__ import annotations

import json
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

CHECKS_PATTERNS_REL = ".claude/checks/patterns.json"
CHECKS_AST_GREP_REL = ".claude/checks/ast-grep"
CHECKS_OPENGREP_REL = ".claude/checks/opengrep"
FALLBACK_TRAPS_RULE_REL = ".claude/rules/repo-gym-traps.md"
SYNTH_KEEP_RECOMMENDATIONS = ("CORE_ADD", "KEEP_RARE_CRITICAL", "ADD", "ADD_RARE_CRITICAL")


def evaluate_pattern_rule_text(rule: Dict[str, Any], text: str) -> List[Dict[str, Any]]:
    """Evaluate a regex pattern rule against text, returning up to 5 hit dicts."""
    pat_str = str(rule.get("pattern") or "")
    if not pat_str:
        return []
    exc_str = str(rule.get("exclude_pattern") or "")
    flags = re.IGNORECASE if rule.get("ignore_case") else 0
    try:
        pat = re.compile(pat_str, flags | (re.MULTILINE if rule.get("multiline") else 0))
        exc = re.compile(exc_str, flags) if exc_str else None
    except re.error:
        return []

    hits: List[Dict[str, Any]] = []
    if rule.get("multiline"):
        for m in pat.finditer(text):
            if exc and exc.search(m.group(0)):
                continue
            snippet = m.group(0).strip().splitlines()[0][:140] if m.group(0).strip() else ""
            line_no = text.count("\n", 0, m.start()) + 1
            hits.append({"line": line_no, "snippet": snippet})
            if len(hits) >= 5:
                break
        return hits

    for idx, line in enumerate(text.splitlines(), start=1):
        if pat.search(line):
            if exc and exc.search(line):
                continue
            hits.append({"line": idx, "snippet": line.strip()[:140]})
            if len(hits) >= 5:
                break
    return hits


def _is_test_file(rel_path: str) -> bool:
    parts = set(rel_path.lower().split("/"))
    if parts & {"test", "tests", "__tests__", "spec", "specs", "e2e"}:
        return True
    name = pathlib.PurePosixPath(rel_path).name.lower()
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.exs", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".test.js"))
    )


def _slug_id(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip().lower()).strip("-")
    return s[:64] or "compiled-rule"


def _verify_yaml_engine_snippet(
    engine: str,
    yaml_text: str,
    snippet: str,
    ext: str,
) -> Tuple[Optional[bool], str]:
    """Run ast-grep or opengrep on a single temp snippet. Returns (matched, error_msg)."""
    if engine == "ast-grep":
        bin_path = shutil.which("ast-grep") or shutil.which("sg")
        if not bin_path:
            return None, "SKIPPED_ENGINE_MISSING: ast-grep"
    elif engine == "opengrep":
        bin_path = shutil.which("opengrep")
        if not bin_path:
            return None, "SKIPPED_ENGINE_MISSING: opengrep"
    else:
        return None, f"Unsupported engine: {engine}"

    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        rule_file = tdir / "rule.yml"
        code_file = tdir / f"sample{ext if ext.startswith('.') else '.' + ext}"
        rule_file.write_text(yaml_text, encoding="utf-8")
        code_file.write_text(snippet, encoding="utf-8")
        try:
            if engine == "ast-grep":
                proc = subprocess.run(
                    [bin_path, "scan", "--rule", str(rule_file), "--json", str(code_file)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode not in (0, 1):
                    return False, (proc.stderr or proc.stdout).strip()[:300]
                if not proc.stdout.strip():
                    return False, ""
                data = json.loads(proc.stdout)
                return bool(isinstance(data, list) and len(data) > 0), ""
            else:
                proc = subprocess.run(
                    [bin_path, "scan", "--config", str(rule_file), "--json", "--quiet", str(code_file)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if proc.returncode not in (0, 1):
                    return False, (proc.stderr or proc.stdout).strip()[:300]
                if not proc.stdout.strip():
                    return False, ""
                data = json.loads(proc.stdout)
                return bool(isinstance(data, dict) and len(data.get("results") or []) > 0), ""
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            return False, str(exc)[:300]


def verify_compiled_rule(
    rule: Dict[str, Any],
    repo: pathlib.Path,
    tracked_files: Sequence[str],
    glob_match_fn: Callable[[str, Sequence[str]], bool],
    glob_single_fn: Optional[Callable[[str, str], bool]] = None,
    max_existing_files: int = 10,
    max_existing_ratio: float = 0.15,
    allow_existing_hits: bool = False,
    max_scan_files: int = 500,
) -> Dict[str, Any]:
    """Validate schema, glob liveliness, positive/negative fixtures, and repo-wide precision."""
    errors: List[str] = []
    rid = str(rule.get("id") or "").strip()
    engine = str(rule.get("engine") or "pattern").strip().lower()
    paths = rule.get("paths") or []
    message = str(rule.get("message") or "").strip()
    fix = str(rule.get("fix") or "").strip()
    tests = rule.get("tests") if isinstance(rule.get("tests"), dict) else {}
    must_match = tests.get("must_match") or []
    must_not_match = tests.get("must_not_match") or []

    if not rid:
        errors.append("missing 'id'")
    if not paths or not isinstance(paths, list):
        errors.append("missing non-empty 'paths' list")
    if not message:
        errors.append("missing 'message'")
    if not fix:
        errors.append("missing 'fix'")
    if not must_match or not isinstance(must_match, list):
        errors.append("missing at least 1 'tests.must_match' snippet")
    if not must_not_match or not isinstance(must_not_match, list):
        errors.append("missing at least 1 'tests.must_not_match' snippet")
    if engine == "pattern" and not str(rule.get("pattern") or "").strip():
        errors.append("missing 'pattern' for pattern engine")
    if engine in ("ast-grep", "opengrep") and not str(rule.get("yaml") or "").strip():
        errors.append(f"missing 'yaml' for {engine} engine")
    if errors:
        return {
            "id": rid or "<unnamed>",
            "status": "SELF_TEST_FAILED",
            "errors": errors,
            "scanned_files": 0,
            "existing_file_hits": 0,
            "sample_hits": [],
        }

    if tracked_files:
        norm_paths = [str(p).replace("\\", "/").lstrip("./") for p in paths]
        def _pat_matches(np: str) -> bool:
            if np.endswith("/"):
                return glob_match_fn(np + "**", tracked_files) or any(t.startswith(np) for t in tracked_files)
            return glob_match_fn(np, tracked_files)
        if not any(_pat_matches(np) for np in norm_paths):
            return {
                "id": rid,
                "status": "SELF_TEST_FAILED",
                "errors": [f"No tracked files match paths: {paths}"],
                "scanned_files": 0,
                "existing_file_hits": 0,
                "sample_hits": [],
            }

    if engine == "pattern":
        pat_str = str(rule.get("pattern") or "")
        try:
            re.compile(pat_str)
        except re.error as exc:
            return {
                "id": rid,
                "status": "SELF_TEST_FAILED",
                "errors": [f"Invalid regex pattern: {exc}"],
                "scanned_files": 0,
                "existing_file_hits": 0,
                "sample_hits": [],
            }
        exc_str = str(rule.get("exclude_pattern") or "")
        if exc_str:
            try:
                re.compile(exc_str)
            except re.error as exc:
                return {
                    "id": rid,
                    "status": "SELF_TEST_FAILED",
                    "errors": [f"Invalid exclude_pattern regex: {exc}"],
                    "scanned_files": 0,
                    "existing_file_hits": 0,
                    "sample_hits": [],
                }
        for idx, snip in enumerate(must_match):
            if not evaluate_pattern_rule_text(rule, str(snip)):
                errors.append(f"must_match[{idx}] did not match: {str(snip)[:120]}")
        for idx, snip in enumerate(must_not_match):
            if evaluate_pattern_rule_text(rule, str(snip)):
                errors.append(f"must_not_match[{idx}] unexpectedly matched: {str(snip)[:120]}")
    else:
        ext = str(rule.get("ext") or ".ts")
        yaml_text = str(rule.get("yaml") or "")
        for idx, snip in enumerate(must_match):
            matched, err = _verify_yaml_engine_snippet(engine, yaml_text, str(snip), ext)
            if matched is None:
                return {
                    "id": rid,
                    "status": "SKIPPED_ENGINE_MISSING",
                    "errors": [err],
                    "scanned_files": 0,
                    "existing_file_hits": 0,
                    "sample_hits": [],
                }
            if err:
                errors.append(f"{engine} error on must_match[{idx}]: {err}")
            elif not matched:
                errors.append(f"must_match[{idx}] did not match under {engine}")
        for idx, snip in enumerate(must_not_match):
            matched, err = _verify_yaml_engine_snippet(engine, yaml_text, str(snip), ext)
            if err:
                errors.append(f"{engine} error on must_not_match[{idx}]: {err}")
            elif matched:
                errors.append(f"must_not_match[{idx}] unexpectedly matched under {engine}")

    if errors:
        return {
            "id": rid,
            "status": "SELF_TEST_FAILED",
            "errors": errors,
            "scanned_files": 0,
            "existing_file_hits": 0,
            "sample_hits": [],
        }

    # Historical precision scan across matching tracked files (skipping tests unless rule targets test paths)
    scanned = 0
    existing_file_hits = 0
    sample_hits: List[str] = []
    targets_tests = any(
        any(tok in str(p).lower() for tok in ("test", "spec"))
        for p in paths
    )
    if engine == "pattern" and tracked_files and not allow_existing_hits:
        for rel in tracked_files:
            if rel.startswith(".claude/") or rel in ("CLAUDE.md", "AGENTS.md"):
                continue
            if not targets_tests and _is_test_file(rel):
                continue
            if glob_single_fn is not None:
                if not any(glob_single_fn(str(p), rel) for p in paths):
                    continue
            elif not any(glob_match_fn(str(p), [rel]) for p in paths):
                continue
            full_p = repo / rel
            if not full_p.is_file():
                continue
            try:
                raw = full_p.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            scanned += 1
            text = raw.decode("utf-8", errors="replace")
            hits = evaluate_pattern_rule_text(rule, text)
            if hits:
                existing_file_hits += 1
                if len(sample_hits) < 3:
                    sample_hits.append(f"{rel}:{hits[0]['line']}: {hits[0]['snippet']}")
            if scanned >= max_scan_files:
                break

        ratio = (existing_file_hits / float(scanned)) if scanned > 0 else 0.0
        if existing_file_hits > max_existing_files or (scanned >= 10 and ratio > max_existing_ratio):
            return {
                "id": rid,
                "status": "NOISY_RULE",
                "errors": [
                    f"Matched {existing_file_hits}/{scanned} existing file(s) ({ratio:.0%}) "
                    f"(limits: >{max_existing_files} files or >{max_existing_ratio:.0%} ratio)."
                ],
                "scanned_files": scanned,
                "existing_file_hits": existing_file_hits,
                "sample_hits": sample_hits,
            }

    return {
        "id": rid,
        "status": "PASS",
        "errors": [],
        "scanned_files": scanned,
        "existing_file_hits": existing_file_hits,
        "sample_hits": sample_hits,
    }


def export_traps_to_verigate(
    repo: pathlib.Path,
    traps: Sequence[Dict[str, Any]],
    apply_verigate: bool = True,
    fallback_rules: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Route non-lintable architectural traps to `verigate trap add` or emit exact commands."""
    verigate_bin = shutil.which("verigate")
    has_verigate_dir = (repo / ".verigate").is_dir() or (repo / ".verigate" / "traps.md").is_file()
    applied: List[Dict[str, Any]] = []
    commands: List[str] = []
    fallback_written: Optional[str] = None

    for trap in traps:
        title = str(trap.get("title") or "Untitled trap").strip()
        rule_text = str(trap.get("rule") or trap.get("message") or "").strip()
        if not rule_text:
            continue
        paths_list = [str(p) for p in (trap.get("paths") or []) if p]
        keywords = [str(k) for k in (trap.get("keywords") or []) if k]
        if not keywords:
            toks = [w.lower() for w in re.findall(r"[A-Za-z0-9_]{4,}", title)][:4]
            keywords = toks or ["invariant"]

        cmd_parts = [
            "verigate", "trap", "add",
            "--repo", str(repo),
            "--title", title,
        ]
        if paths_list:
            cmd_parts.extend(["--paths", ",".join(paths_list)])
        if keywords:
            cmd_parts.extend(["--keywords", ",".join(keywords)])
        cmd_parts.extend(["--rule", rule_text])
        commands.append(" ".join(shlex.quote(c) for c in cmd_parts))

        if apply_verigate and not dry_run and verigate_bin and has_verigate_dir:
            try:
                proc = subprocess.run(cmd_parts, capture_output=True, text=True, timeout=15)
                applied.append({
                    "title": title,
                    "ok": proc.returncode == 0,
                    "detail": (proc.stderr or proc.stdout).strip()[:200],
                })
            except (subprocess.TimeoutExpired, OSError) as exc:
                applied.append({"title": title, "ok": False, "detail": str(exc)[:200]})
        else:
            applied.append({"title": title, "ok": False, "detail": "command_emitted"})

    if fallback_rules and not dry_run and traps and not (verigate_bin and has_verigate_dir):
        rule_path = repo / FALLBACK_TRAPS_RULE_REL
        all_paths = sorted({str(p) for t in traps for p in (t.get("paths") or []) if p})
        if all_paths:
            rule_path.parent.mkdir(parents=True, exist_ok=True)
            lines = ["---", "paths:"]
            for p in all_paths[:8]:
                lines.append(f'  - "{p}"')
            lines.extend(["---", "", "# Non-Lintable Repository Traps", ""])
            for t in traps[:12]:
                title = str(t.get("title") or "Trap").strip()
                rtxt = str(t.get("rule") or t.get("message") or "").strip()
                if rtxt:
                    lines.append(f"- **{title}:** {rtxt}")
            lines = lines[:25]
            rule_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            fallback_written = FALLBACK_TRAPS_RULE_REL

    return {
        "verigate_available": bool(verigate_bin),
        "verigate_dir_exists": has_verigate_dir,
        "applied": applied,
        "commands": commands,
        "fallback_rule_file": fallback_written,
    }


def _merge_patterns_file(repo: pathlib.Path, new_rules: Sequence[Dict[str, Any]]) -> None:
    pat_path = repo / CHECKS_PATTERNS_REL
    pat_path.parent.mkdir(parents=True, exist_ok=True)
    existing_rules: List[Dict[str, Any]] = []
    if pat_path.is_file():
        try:
            data = json.loads(pat_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("rules"), list):
                existing_rules = [r for r in data["rules"] if isinstance(r, dict)]
        except (OSError, ValueError):
            existing_rules = []
    by_id: Dict[str, Dict[str, Any]] = {str(r.get("id")): r for r in existing_rules if r.get("id")}
    for nr in new_rules:
        by_id[str(nr["id"])] = nr
    out = {"version": "1", "rules": list(by_id.values())}
    pat_path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")


def _write_yaml_rule_file(repo: pathlib.Path, engine: str, rule: Dict[str, Any]) -> str:
    sub = CHECKS_AST_GREP_REL if engine == "ast-grep" else CHECKS_OPENGREP_REL
    out_dir = repo / sub
    out_dir.mkdir(parents=True, exist_ok=True)
    rid = _slug_id(str(rule["id"]))
    yml_path = out_dir / f"{rid}.yml"
    yml_path.write_text(str(rule["yaml"]).strip() + "\n", encoding="utf-8")
    return f"{sub}/{rid}.yml"


def run_compile_rules(
    repo: pathlib.Path,
    state_dir: pathlib.Path,
    tracked_files: Sequence[str],
    glob_match_fn: Callable[[str, Sequence[str]], bool],
    glob_single_fn: Optional[Callable[[str, str], bool]] = None,
    candidates_file: Optional[pathlib.Path] = None,
    use_llm: bool = True,
    llm_runner: Optional[Callable[[str], Any]] = None,
    extract_json_fn: Optional[Callable[[str, Optional[str]], Optional[Dict[str, Any]]]] = None,
    max_existing_files: int = 10,
    max_existing_ratio: float = 0.15,
    apply_verigate: bool = True,
    fallback_rules: bool = False,
    dry_run: bool = False,
    installed_deps: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Compile mined lessons into self-tested deterministic checks, verigate traps, or dropped items."""
    repo = repo.resolve()
    direct_items: List[Dict[str, Any]] = []
    clusters_for_llm: List[Dict[str, Any]] = []

    if candidates_file is not None:
        raw_data = json.loads(candidates_file.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw_data, dict):
            if isinstance(raw_data.get("rules"), list) or isinstance(raw_data.get("traps"), list):
                for r in raw_data.get("rules") or []:
                    if isinstance(r, dict):
                        direct_items.append({"kind": "compile", **r})
                for t in raw_data.get("traps") or []:
                    if isinstance(t, dict):
                        direct_items.append({"kind": "trap", **t})
            elif isinstance(raw_data.get("clusters"), list):
                for c in raw_data["clusters"]:
                    if isinstance(c, dict):
                        clusters_for_llm.append(c)
        elif isinstance(raw_data, list):
            for item in raw_data:
                if not isinstance(item, dict):
                    continue
                if item.get("kind") in ("compile", "trap", "drop") or item.get("pattern") or item.get("yaml"):
                    direct_items.append(item)
                else:
                    clusters_for_llm.append(item)
    else:
        synth_report = state_dir / "synthesis" / "report.json"
        if synth_report.is_file():
            sdata = json.loads(synth_report.read_text(encoding="utf-8", errors="replace"))
            for c in sdata.get("clusters") or []:
                if isinstance(c, dict) and str(c.get("recommendation") or "") in SYNTH_KEEP_RECOMMENDATIONS:
                    clusters_for_llm.append(c)

    def _compile_cluster_via_llm(
        cluster: Dict[str, Any],
        feedback: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
        if not use_llm or llm_runner is None or extract_json_fn is None:
            return None, "COMPILE_ERROR", "LLM compiler is unavailable."
        dep_note = ""
        if installed_deps:
            matched_d = cluster.get("dep_versions_matched") or {}
            if not matched_d:
                blob = f"{cluster.get('title', '')} {cluster.get('rule', '')}".lower()
                matched_d = {
                    k: v for k, v in installed_deps.items()
                    if len(k) >= 3 and re.search(rf"\b{re.escape(k.lower())}\b", blob)
                }
            if matched_d:
                dep_lines = ", ".join(f"{k}=={v}" for k, v in sorted(matched_d.items())[:10])
                dep_note = f"\nInstalled versions at HEAD (do not compile outdated library claims): {dep_lines}\n"
        prompt = (
            "Classify this repository review lesson into EXACTLY ONE JSON object:\n"
            '- "kind": "compile" (if enforceable by a fast regex pattern rule on a single file), '
            '"trap" (if non-lintable architectural/deploy/ordering rule), or "drop" (generic/low-signal).\n'
            'For "compile", include:\n'
            '{"kind":"compile","id":"short-slug","engine":"pattern","paths":["src/**"],'
            '"pattern":"<regex>","exclude_pattern":"<optional>","message":"<what broke>",'
            '"fix":"<exact replacement>","tests":{"must_match":["<bad line>"],"must_not_match":["<good line>"]}}\n'
            'For "trap", include:\n'
            '{"kind":"trap","title":"<short title>","paths":["src/**"],"keywords":["kw"],"rule":"<invariant>"}\n'
            'For "drop", include:\n'
            '{"kind":"drop","title":"<title>","reason":"<why>"}\n\n'
            f"Lesson:\n{json.dumps(cluster, indent=2)}\n"
            + dep_note
        )
        if feedback:
            prompt += f"\nPrevious attempt failed verification:\n{feedback}\nTighten the regex/exclude_pattern or switch to kind='trap' or 'drop'.\n"

        max_attempts = 2 if feedback is None else 1
        last_status = "UNREADABLE_RESPONSE"
        last_detail = ""
        for _attempt in range(max_attempts):
            res = llm_runner(prompt)
            if isinstance(res, dict):
                if not res.get("ok", False):
                    return None, "COMPILE_ERROR", str(res.get("error") or "LLM CLI invocation failed.")[:300]
                raw_out = str(res.get("text") or "").strip()
            else:
                raw_out = str(res or "").strip()
            if not raw_out:
                last_status = "COMPILE_ERROR"
                last_detail = "LLM returned empty output."
                continue
            parsed_obj = extract_json_fn(raw_out, "kind")
            if isinstance(parsed_obj, dict):
                return parsed_obj, None, ""
            last_status = "UNREADABLE_RESPONSE"
            last_detail = f"Unreadable compiler JSON (expected object with 'kind'): {raw_out[:180]}"
        return None, last_status, last_detail

    work_items: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = [(it, None) for it in direct_items]
    for cl in clusters_for_llm:
        if use_llm and llm_runner is not None:
            work_items.append(({}, cl))
        else:
            # Deterministic fallback without LLM: route to trap
            work_items.append(({
                "kind": "trap",
                "title": str(cl.get("title") or "Synthesized rule"),
                "paths": cl.get("paths") or [],
                "keywords": cl.get("symbols") or [],
                "rule": str(cl.get("rule") or ""),
            }, None))

    compiled_pattern_rules: List[Dict[str, Any]] = []
    compiled_yaml_files: List[str] = []
    traps: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []

    for direct, orig_cluster in work_items:
        if direct:
            cand = dict(direct)
        else:
            parsed_cand, err_status, err_detail = _compile_cluster_via_llm(orig_cluster or {})
            if parsed_cand is None:
                err_id = _slug_id(str((orig_cluster or {}).get("title") or "compile-error"))
                entries.append({
                    "id": err_id,
                    "title": str((orig_cluster or {}).get("title") or err_id),
                    "status": err_status or "COMPILE_ERROR",
                    "detail": err_detail or "Failed to compile lesson via LLM.",
                })
                continue
            cand = parsed_cand
        kind = str(cand.get("kind") or ("compile" if (cand.get("pattern") or cand.get("yaml")) else "drop")).lower()

        if kind == "trap":
            traps.append(cand)
            entries.append({
                "id": _slug_id(str(cand.get("id") or cand.get("title") or "trap")),
                "title": str(cand.get("title") or "trap"),
                "status": "ROUTED_TO_TRAP",
                "detail": "Non-lintable architectural trap routed to verigate trap.",
            })
            continue

        if kind == "drop":
            entries.append({
                "id": _slug_id(str(cand.get("id") or cand.get("title") or (orig_cluster or {}).get("title") or "dropped")),
                "title": str(cand.get("title") or (orig_cluster or {}).get("title") or "dropped"),
                "status": "DROPPED",
                "detail": str(cand.get("reason") or "Dropped as generic or non-compilable."),
            })
            continue

        cand["id"] = _slug_id(str(cand.get("id") or cand.get("title") or "compiled-rule"))
        ver = verify_compiled_rule(
            cand,
            repo=repo,
            tracked_files=tracked_files,
            glob_match_fn=glob_match_fn,
            glob_single_fn=glob_single_fn,
            max_existing_files=max_existing_files,
            max_existing_ratio=max_existing_ratio,
            allow_existing_hits=False,
        )

        # At most 1 LLM refinement pass on SELF_TEST_FAILED or NOISY_RULE
        if ver["status"] in ("SELF_TEST_FAILED", "NOISY_RULE") and orig_cluster is not None and use_llm and llm_runner is not None:
            fb = f"status={ver['status']}; errors={ver['errors']}; sample_hits={ver['sample_hits']}"
            refined, _r_err, _r_detail = _compile_cluster_via_llm(orig_cluster, feedback=fb)
            if isinstance(refined, dict):
                rkind = str(refined.get("kind") or "").lower()
                if rkind == "trap":
                    traps.append(refined)
                    entries.append({
                        "id": _slug_id(str(refined.get("title") or cand["id"])),
                        "title": str(refined.get("title") or cand["id"]),
                        "status": "ROUTED_TO_TRAP",
                        "detail": f"Refined to trap after {ver['status']}.",
                    })
                    continue
                if rkind == "compile":
                    refined["id"] = _slug_id(str(refined.get("id") or cand["id"]))
                    cand = refined
                    ver = verify_compiled_rule(
                        cand,
                        repo=repo,
                        tracked_files=tracked_files,
                        glob_match_fn=glob_match_fn,
                        glob_single_fn=glob_single_fn,
                        max_existing_files=max_existing_files,
                        max_existing_ratio=max_existing_ratio,
                        allow_existing_hits=False,
                    )

        if ver["status"] == "PASS":
            engine = str(cand.get("engine") or "pattern").lower()
            clean_rule = {
                "id": cand["id"],
                "engine": engine,
                "paths": cand["paths"],
                "message": cand["message"],
                "fix": cand["fix"],
                "tests": cand["tests"],
            }
            if engine == "pattern":
                clean_rule["pattern"] = cand["pattern"]
                if cand.get("exclude_pattern"):
                    clean_rule["exclude_pattern"] = cand["exclude_pattern"]
                if cand.get("multiline"):
                    clean_rule["multiline"] = True
                if cand.get("ignore_case"):
                    clean_rule["ignore_case"] = True
                compiled_pattern_rules.append(clean_rule)
            else:
                if not dry_run:
                    compiled_yaml_files.append(_write_yaml_rule_file(repo, engine, cand))
            entries.append({
                "id": cand["id"],
                "title": str(cand.get("title") or cand["id"]),
                "status": "COMPILED",
                "engine": engine,
                "scanned_files": ver["scanned_files"],
                "existing_file_hits": ver["existing_file_hits"],
                "detail": f"Passed self-tests ({ver['existing_file_hits']}/{ver['scanned_files']} existing hits).",
            })
        else:
            entries.append({
                "id": cand["id"],
                "title": str(cand.get("title") or cand["id"]),
                "status": ver["status"],
                "detail": "; ".join(ver["errors"])[:240],
                "sample_hits": ver.get("sample_hits") or [],
            })

    if compiled_pattern_rules and not dry_run:
        _merge_patterns_file(repo, compiled_pattern_rules)

    trap_export = export_traps_to_verigate(
        repo=repo,
        traps=traps,
        apply_verigate=apply_verigate,
        fallback_rules=fallback_rules,
        dry_run=dry_run,
    )

    counts: Dict[str, int] = {}
    for e in entries:
        st = e["status"]
        counts[st] = counts.get(st, 0) + 1

    report = {
        "repo": str(repo),
        "dry_run": dry_run,
        "counts": counts,
        "compiled_rules": [r["id"] for r in compiled_pattern_rules],
        "compiled_yaml_files": compiled_yaml_files,
        "patterns_file": CHECKS_PATTERNS_REL if (compiled_pattern_rules and not dry_run) else None,
        "traps": trap_export,
        "entries": entries,
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "compile_rules_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def render_compile_rules_markdown(report: Dict[str, Any]) -> str:
    counts = report.get("counts") or {}
    err_count = counts.get("COMPILE_ERROR", 0) + counts.get("UNREADABLE_RESPONSE", 0)
    err_part = f" | **Errors/Unreadable:** {err_count}" if err_count > 0 else ""
    lines = [
        f"### repo-gym compile-rules{' (dry-run)' if report.get('dry_run') else ''}",
        "",
        f"- **Compiled:** {counts.get('COMPILED', 0)} | **Routed to trap:** {counts.get('ROUTED_TO_TRAP', 0)} | "
        f"**Rejected (noisy/self-test):** {counts.get('NOISY_RULE', 0) + counts.get('SELF_TEST_FAILED', 0)} | "
        f"**Dropped:** {counts.get('DROPPED', 0)}{err_part}",
    ]
    if report.get("patterns_file"):
        lines.append(f"- **Checks file:** `{report['patterns_file']}`")
    entries = report.get("entries") or []
    if entries:
        lines.extend(["", "| ID | Status | Detail |", "| :--- | :--- | :--- |"])
        for e in entries:
            det = str(e.get("detail") or "").replace("|", "/")[:140]
            lines.append(f"| `{e['id']}` | **{e['status']}** | {det} |")
    trap_cmds = (report.get("traps") or {}).get("commands") or []
    if trap_cmds:
        lines.extend(["", "#### Verigate Trap Commands"])
        for cmd in trap_cmds:
            lines.append(f"```bash\n{cmd}\n```")
    return "\n".join(lines)
