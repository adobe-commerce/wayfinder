#!/usr/bin/env python3
"""
Score eval results produced by run-evals.py.

Reads each per-run result file from results/full/, sends (expected + actual)
to claude for scoring, and prints a per-eval aggregate summary.

Three independent scores per eval:
  Synthesis — PASS/PARTIAL/FAIL/ERROR: did the answer address the expected key points?
              (N/A when the result file is from routing-only dry-run mode — no answer was
              synthesized so there is nothing to grade.)
  Guide     — LOADED/PARTIAL/MISSING: did the agent load the expected per-source guide(s)
              (skills/docs/<name>.md)? This is the AGENTS.md routing decision.
              (N/A when no expected_guides defined or result predates fetch tracking.)
  Routing   — ROUTED/PARTIAL/UNROUTED: did the agent fetch (or intend to fetch, in
              routing-only mode) the expected source(s)? expected_sources may be a bare
              domain ("aem.live") or a domain+path prefix
              ("experienceleague.adobe.com/developer/commerce/storefront") — the latter
              disambiguates sources that share a host.
              (N/A when result file predates fetch tracking, or no expected_sources defined)

Usage:
    python3 scripts/score-evals.py
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).parent.parent
RESULTS_DIR = REPO_ROOT / "results" / "full"
EVALS_FILE = REPO_ROOT / "evals" / "full.json"

SCORING_PROMPT = """\
You are scoring a skill response against a rubric. Be strict and concise.

## Expected key points
{expected}

## Actual response
{actual}

## Task
Score this response as one of:
- PASS — all key points from expected are clearly addressed; no clearly fabricated facts
- PARTIAL — most key points addressed but 1-2 are missing or inaccurate
- FAIL — a major key point is missing; or a clearly fabricated fact is present

Important: Do NOT flag URLs as fabricated unless they are obviously made up (e.g. placeholder
text, made-up product names, structurally implausible). Plausible documentation URLs should be
assumed to be legitimate citations.

Respond in exactly this format:
SCORE: <PASS|PARTIAL|FAIL>
HIT: <comma-separated list of expected points that were addressed>
MISS: <comma-separated list of expected points that were missing or wrong>
NOTE: <one sentence explaining the score, or "none">
"""

URL_RE = re.compile(r"https?://[^\s\)\]\"'<>]+")
# Per-source guide fetches look like .../skills/docs/<name>.md, served from either
# raw.githubusercontent.com or cdn.jsdelivr.net — match on the path, not the host.
GUIDE_RE = re.compile(r"/skills/docs/([a-z0-9-]+)\.md")

SYNTH_GRADE = {"PASS": "✅", "PARTIAL": "⚠️", "FAIL": "❌", "ERROR": "💥", "N/A": "—"}
ROUTE_GRADE = {"ROUTED": "🔀", "PARTIAL": "⚡", "UNROUTED": "🚫", "N/A": "—"}
GUIDE_GRADE = {"LOADED": "📘", "PARTIAL": "⚡", "MISSING": "🚫", "N/A": "—"}


def _source_matches(source: str, url: str) -> bool:
    """Return True if url matches an expected source.

    `source` is either a bare domain ("aem.live") or a domain with a path prefix
    ("experienceleague.adobe.com/developer/commerce/storefront"). Host must equal or
    be a subdomain of the domain part; if a path prefix is given, the url's path must
    start with it (case-insensitive). Path prefixes disambiguate sources that share a
    host, e.g. storefront (/developer/commerce/storefront) vs experience-league
    (/en/docs/commerce) docs both on experienceleague.adobe.com.
    """
    source = source.strip()
    if "/" in source:
        domain, rest = source.split("/", 1)
        path_prefix = "/" + rest.rstrip("/")
    else:
        domain, path_prefix = source, None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        d = domain.lower()
        if not (host == d or host.endswith("." + d)):
            return False
        if path_prefix is None:
            return True
        return parsed.path.lower().startswith(path_prefix.lower())
    except Exception:
        return False


def extract_loaded_guides(fetched_urls: list[str] | None, locally_read_guides: list[str] | None = None) -> list[str]:
    """Return the per-source guide names loaded, in first-seen order.

    A guide counts as loaded if either:
      - It was fetched from a `skills/docs/<name>.md` URL (legacy / CDN install pattern), or
      - It was Read locally during eval-mode (recorded in the result file's
        "Loaded per-source guides (local Read)" section).
    """
    guides: list[str] = []
    for url in fetched_urls or []:
        m = GUIDE_RE.search(url)
        if m and m.group(1) not in guides:
            guides.append(m.group(1))
    for name in locally_read_guides or []:
        if name not in guides:
            guides.append(name)
    return guides


def check_guides(expected_guides: list[str], fetched_urls: list[str] | None,
                 locally_read_guides: list[str] | None = None) -> dict:
    """Check whether the expected per-source guide(s) were loaded — the routing decision."""
    if not expected_guides or (fetched_urls is None and locally_read_guides is None):
        return {"score": "N/A", "found": [], "missing": [], "loaded": []}
    loaded = extract_loaded_guides(fetched_urls, locally_read_guides)
    found = [g for g in expected_guides if g in loaded]
    missing = [g for g in expected_guides if g not in loaded]
    if not missing:
        score = "LOADED"
    elif found:
        score = "PARTIAL"
    else:
        score = "MISSING"
    return {"score": score, "found": found, "missing": missing, "loaded": loaded}


def score_result(expected: str, actual: str) -> dict:
    prompt = SCORING_PROMPT.format(expected=expected, actual=actual)
    result = subprocess.run(
        ["claude", "-p", prompt],
        capture_output=True,
        text=True,
        timeout=60,
    )
    raw = result.stdout.strip()
    parsed = {"score": "ERROR", "hit": "", "miss": "", "note": raw[:120], "raw": raw}
    for line in raw.splitlines():
        if line.startswith("SCORE:"):
            parsed["score"] = line.split(":", 1)[1].strip()
        elif line.startswith("HIT:"):
            parsed["hit"] = line.split(":", 1)[1].strip()
        elif line.startswith("MISS:"):
            parsed["miss"] = line.split(":", 1)[1].strip()
        elif line.startswith("NOTE:"):
            parsed["note"] = line.split(":", 1)[1].strip()
    return parsed


def check_routing(expected_sources: list[str], fetched_urls: list[str] | None) -> dict:
    """Check whether expected sources (domain or domain+path) were fetched via WebFetch."""
    if not expected_sources or fetched_urls is None:
        return {"score": "N/A", "found": [], "missing": []}
    found = [s for s in expected_sources if any(_source_matches(s, url) for url in fetched_urls)]
    missing = [s for s in expected_sources if s not in found]
    if not missing:
        score = "ROUTED"
    elif found:
        score = "PARTIAL"
    else:
        score = "UNROUTED"
    return {"score": score, "found": found, "missing": missing}


_TAIL_SECTIONS = (
    "## Mode",
    "## Fetched URLs",
    "## Intended fetches",
    "## Loaded per-source guides",
    "## Attempted but failed fetches",
)


def extract_sections(content: str) -> tuple[str, str]:
    """Extract expected and actual sections from a result markdown file."""
    expected_match = re.search(r'\n## Expected key points\n\n(.*?)\n## Actual output', content, re.DOTALL)
    tail_re = "|".join(re.escape(s) for s in _TAIL_SECTIONS)
    actual_match = re.search(rf'\n## Actual output\n\n(.*?)(?:\n(?:{tail_re})\n|\Z)', content, re.DOTALL)
    expected = expected_match.group(1).strip() if expected_match else ""
    actual = actual_match.group(1).strip() if actual_match else ""
    return expected, actual


def extract_fetched_urls(content: str) -> list[str] | None:
    """Return fetched URLs from the result file, or None if the section is absent (old format).

    Only the "## Fetched URLs" section (successful fetches) is returned; the
    "## Attempted but failed fetches" section is intentionally excluded so failed/denied
    fetches don't count as ROUTED.
    """
    m = re.search(r'\n## Fetched URLs\n\n(.*?)(?:\n## |\Z)', content, re.DOTALL)
    if m is None:
        return None
    return URL_RE.findall(m.group(1))


def extract_intended_urls(content: str) -> list[str] | None:
    """Return URLs the agent declared as WOULD_FETCH in routing-only dry-run mode.

    Returns None when the section is absent (full-fetch result file), so the caller can
    distinguish "no intent recorded" from "agent intended nothing".
    """
    m = re.search(r'\n## Intended fetches[^\n]*\n\n(.*?)(?:\n## |\Z)', content, re.DOTALL)
    if m is None:
        return None
    return URL_RE.findall(m.group(1))


def is_routing_only(content: str) -> bool:
    """True if the result file came from a routing-only dry-run."""
    return bool(re.search(r'\n## Mode\n\nrouting-only\b', content))


def extract_local_guides(content: str) -> list[str]:
    """Return per-source guide names loaded via local Read (eval-mode override).

    Empty list if the section is missing (old result file format)."""
    m = re.search(r'\n## Loaded per-source guides[^\n]*\n\n(.*?)(?:\n## |\Z)', content, re.DOTALL)
    if m is None:
        return []
    return re.findall(r'-\s*([a-z0-9-]+)', m.group(1))


def parse_eval_filename(name: str) -> tuple[int, int]:
    """Parse eval-NN-runM.md → (eval_id, run). Returns (id, 0) if no run suffix."""
    m = re.match(r"eval-(\d+)-run(\d+)", name)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.match(r"eval-(\d+)", name)
    if m:
        return int(m.group(1)), 0
    return -1, 0


def aggregate_synthesis(run_scores: list[str]) -> str:
    """Majority vote; FAIL wins ties that include FAIL. All-ERROR surfaces as ERROR.

    All-N/A surfaces as N/A (routing-only runs have no synthesized answer to grade).
    """
    if run_scores and all(s == "N/A" for s in run_scores):
        return "N/A"
    counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "ERROR": 0, "N/A": 0}
    for s in run_scores:
        counts[s] = counts.get(s, 0) + 1
    valid = [s for s in run_scores if s not in ("ERROR", "N/A")]
    if not valid:
        return "ERROR"
    n = len(valid)
    if counts["PASS"] > n / 2:
        return "PASS"
    if counts["FAIL"] > n / 2:
        return "FAIL"
    if counts["FAIL"] >= 1 and counts["PASS"] == 0:
        return "FAIL"
    return "PARTIAL"


def aggregate_routing(run_scores: list[str]) -> str:
    """Majority vote for routing scores; N/A runs are excluded from the denominator."""
    if not run_scores or all(s == "N/A" for s in run_scores):
        return "N/A"
    valid = [s for s in run_scores if s != "N/A"]
    n = len(valid)
    counts: dict[str, int] = defaultdict(int)
    for s in valid:
        counts[s] += 1
    if counts["ROUTED"] > n / 2:
        return "ROUTED"
    if counts["UNROUTED"] > n / 2:
        return "UNROUTED"
    return "PARTIAL"


def aggregate_guides(run_scores: list[str]) -> str:
    """Majority vote for guide-load scores; N/A runs are excluded from the denominator."""
    if not run_scores or all(s == "N/A" for s in run_scores):
        return "N/A"
    valid = [s for s in run_scores if s != "N/A"]
    n = len(valid)
    counts: dict[str, int] = defaultdict(int)
    for s in valid:
        counts[s] += 1
    if counts["LOADED"] > n / 2:
        return "LOADED"
    if counts["MISSING"] > n / 2:
        return "MISSING"
    return "PARTIAL"


def load_expected_sources() -> dict[int, list[str]]:
    """Return {eval_id: [source, ...]} from evals/full.json."""
    if not EVALS_FILE.exists():
        return {}
    data = json.loads(EVALS_FILE.read_text())
    return {ev["id"]: ev.get("expected_sources", []) for ev in data.get("evals", [])}


def load_expected_guides() -> dict[int, list[str]]:
    """Return {eval_id: [guide_name, ...]} from evals/full.json."""
    if not EVALS_FILE.exists():
        return {}
    data = json.loads(EVALS_FILE.read_text())
    return {ev["id"]: ev.get("expected_guides", []) for ev in data.get("evals", [])}


def _score_one(eval_id: int, run: int, path: Path, expected_sources: list[str],
               expected_guides: list[str]) -> tuple[int, int, dict, str]:
    """Score one result file. Returns (eval_id, run, score_dict, status_line).

    In routing-only mode (the result file's `## Mode` header marks it as dry-run):
      - The Routing dimension is computed from `## Intended fetches` URLs.
      - The Synthesis dimension is N/A — there's no answer to grade.
    """
    content = path.read_text()
    expected, actual = extract_sections(content)
    fetched_urls = extract_fetched_urls(content)
    intended_urls = extract_intended_urls(content)
    locally_read_guides = extract_local_guides(content)
    routing_only = is_routing_only(content)
    label = f"eval-{eval_id:02d}" + (f"-run{run}" if run else "")

    if routing_only:
        # Skip the LLM judge — no synthesized answer in dry-run mode.
        scored = {"score": "N/A", "hit": "", "miss": "", "note": "routing-only dry-run"}
        # Use intended URLs for the Routing dimension when present.
        url_signal = intended_urls if intended_urls is not None else []
    else:
        scored = score_result(expected, actual)
        url_signal = fetched_urls

    guided = check_guides(expected_guides, url_signal, locally_read_guides)
    routed = check_routing(expected_sources, url_signal)
    synth_emoji = SYNTH_GRADE.get(scored["score"], "?")
    guide_emoji = GUIDE_GRADE.get(guided["score"], "?")
    route_emoji = ROUTE_GRADE.get(routed["score"], "?")
    lines = [f"  {label}... {synth_emoji} {scored['score']}  {guide_emoji} {guided['score']}  {route_emoji} {routed['score']}"]
    if scored["miss"] and scored["miss"].lower() != "none":
        miss = scored["miss"]
        if len(miss) > 200:
            miss = miss[:200] + "..."
        lines.append(f"    miss: {miss}")
    if guided["missing"]:
        loaded = ", ".join(guided["loaded"]) or "none"
        lines.append(f"    guide not loaded: {', '.join(guided['missing'])} (loaded: {loaded})")
    if routed["missing"]:
        lines.append(f"    not fetched: {', '.join(routed['missing'])}")
    return eval_id, run, {
        "synth": scored["score"],
        "guide": guided["score"],
        "route": routed["score"],
    }, "\n".join(lines)


def score_evals(workers: int | None = None) -> dict:
    if not RESULTS_DIR.exists():
        print(f"  [skip] no results at {RESULTS_DIR} — run run-evals.py first")
        return {}

    result_files = sorted(RESULTS_DIR.glob("eval-*.md"))
    if not result_files:
        print(f"  [skip] no eval-*.md files in {RESULTS_DIR}")
        return {}

    expected_sources_map = load_expected_sources()
    expected_guides_map = load_expected_guides()

    if workers is None:
        workers = max(1, len(result_files))

    print(f"\n{'='*60}")
    print(f"Scoring: {len(result_files)} result files, {workers} workers")
    print(f"{'='*60}")

    by_eval: dict[int, list] = defaultdict(list)
    for path in result_files:
        eval_id, run = parse_eval_filename(path.stem)
        by_eval[eval_id].append((run, path))

    tasks = []
    for eval_id in sorted(by_eval.keys()):
        for run, path in sorted(by_eval[eval_id]):
            tasks.append((eval_id, run, path, expected_sources_map.get(eval_id, []),
                          expected_guides_map.get(eval_id, [])))

    scored_runs: dict[int, list[dict]] = defaultdict(list)
    if workers <= 1:
        for eval_id, run, path, srcs, guides in tasks:
            try:
                eid, _, scores, status = _score_one(eval_id, run, path, srcs, guides)
                print(status, flush=True)
                scored_runs[eid].append(scores)
            except Exception as exc:
                print(f"  [scoring error] eval-{eval_id:02d}-run{run}: {exc}", flush=True)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_score_one, eid, run, path, srcs, guides) for eid, run, path, srcs, guides in tasks]
            for fut in as_completed(futures):
                try:
                    eid, run, scores, status = fut.result()
                    print(status, flush=True)
                    scored_runs[eid].append((run, scores))
                except Exception as exc:
                    print(f"  [scoring error] {exc}", flush=True)

        for eid in scored_runs:
            scored_runs[eid] = [s for _, s in sorted(scored_runs[eid])]

    eval_results = {}
    for eval_id in sorted(scored_runs.keys()):
        runs = scored_runs[eval_id]
        eval_results[eval_id] = {
            "synthesis": [r["synth"] for r in runs],
            "guide": [r["guide"] for r in runs],
            "routing": [r["route"] for r in runs],
        }

    return eval_results


def print_summary(eval_results: dict[int, dict]):
    if not eval_results:
        return
    print(f"\n{'='*60}")
    print("SUMMARY (per-eval, with run-by-run consistency)")
    print(f"{'='*60}")
    synth_totals: dict[str, int] = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "ERROR": 0, "N/A": 0}
    guide_totals: dict[str, int] = {"LOADED": 0, "PARTIAL": 0, "MISSING": 0, "N/A": 0}
    route_totals: dict[str, int] = {"ROUTED": 0, "PARTIAL": 0, "UNROUTED": 0, "N/A": 0}
    for eval_id, scores in sorted(eval_results.items()):
        synth_runs = scores["synthesis"]
        guide_runs = scores["guide"]
        route_runs = scores["routing"]
        grades_str = "".join(SYNTH_GRADE.get(s, "?") for s in synth_runs)
        synth_agg = aggregate_synthesis(synth_runs)
        guide_agg = aggregate_guides(guide_runs)
        route_agg = aggregate_routing(route_runs)
        synth_emoji = SYNTH_GRADE.get(synth_agg, "?")
        guide_emoji = GUIDE_GRADE.get(guide_agg, "?")
        route_emoji = ROUTE_GRADE.get(route_agg, "?")
        synth_totals[synth_agg] = synth_totals.get(synth_agg, 0) + 1
        guide_totals[guide_agg] = guide_totals.get(guide_agg, 0) + 1
        route_totals[route_agg] = route_totals.get(route_agg, 0) + 1
        print(f"  {grades_str}  →  {synth_emoji} {synth_agg:<7}  {guide_emoji} {guide_agg:<8}  {route_emoji} {route_agg:<10}  eval-{eval_id:02d}")

    synth_n = synth_totals["PASS"] + synth_totals["PARTIAL"] + synth_totals["FAIL"]
    synth_na = synth_totals["N/A"]
    error_note = f"  💥 {synth_totals['ERROR']} errors" if synth_totals["ERROR"] else ""
    synth_na_note = f"  (+ {synth_na} N/A — routing-only)" if synth_na else ""
    print(f"\n  Synthesis ({synth_n} evals): ✅ {synth_totals['PASS']}  ⚠️ {synth_totals['PARTIAL']}  ❌ {synth_totals['FAIL']}{error_note}{synth_na_note}")

    guide_n = guide_totals["LOADED"] + guide_totals["PARTIAL"] + guide_totals["MISSING"]
    guide_na = guide_totals["N/A"]
    guide_na_note = f"  (+ {guide_na} N/A)" if guide_na else ""
    print(f"  Guide     ({guide_n} evals): 📘 {guide_totals['LOADED']} loaded  ⚡ {guide_totals['PARTIAL']} partial  🚫 {guide_totals['MISSING']} missing{guide_na_note}")

    route_n = route_totals["ROUTED"] + route_totals["PARTIAL"] + route_totals["UNROUTED"]
    route_na = route_totals["N/A"]
    route_na_note = f"  (+ {route_na} N/A)" if route_na else ""
    print(f"  Routing   ({route_n} evals): 🔀 {route_totals['ROUTED']} routed  ⚡ {route_totals['PARTIAL']} partial  🚫 {route_totals['UNROUTED']} unrouted{route_na_note}")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Score eval results produced by run-evals.py")
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help="Concurrent claude scoring subprocesses (default: all result files; set to 1 to serialize)",
    )
    args = parser.parse_args()

    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")

    result = score_evals(workers=args.workers)
    print_summary(result)


if __name__ == "__main__":
    main()
