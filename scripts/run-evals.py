#!/usr/bin/env python3
"""
Run evals against AGENTS.md via claude and save outputs to results/full/.

All evals live in evals/full.json. The mode flag controls how the agent runs:

    routing-only (default)  Agent loads per-source guides locally and announces
                            intended WebFetch URLs as "WOULD_FETCH: <url>" lines,
                            then stops. WebFetch is disabled. No real network calls,
                            no answer synthesis. Fast (~40s for the full suite).
                            Use this to check routing decisions after AGENTS.md changes.

    full-fetch              Agent loads guides AND calls WebFetch to read official
                            docs, then synthesizes a complete answer. Required when
                            you want the LLM judge to score answer depth. Slower and
                            more expensive (~5-10x more tokens per eval).

Usage:
    python3 scripts/run-evals.py                    # all evals, routing-only (default)
    python3 scripts/run-evals.py 4                  # single eval by id
    python3 scripts/run-evals.py --runs 3           # 3 runs per eval (variance testing)
    python3 scripts/run-evals.py --full-fetch       # force full-fetch for all evals
    python3 scripts/run-evals.py --routing-only     # force routing-only (explicit)
    python3 scripts/run-evals.py --full-fetch 4     # full-fetch a single eval
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
EVALS_FILE = REPO_ROOT / "evals" / "full.json"
RESULTS_DIR = REPO_ROOT / "results" / "full"
AGENTS_MD = REPO_ROOT / "skills" / "AGENTS.md"
CLAUDE_CONFIG_DIR = Path.home() / ".claude-external"
CLAUDE_MD = CLAUDE_CONFIG_DIR / "CLAUDE.md"

DEFAULT_NUM_RUNS = 1
DEFAULT_MAX_FETCHES = 15
DEFAULT_MODEL = "claude-sonnet-4-6"

ROUTING_ONLY_SYSTEM_PROMPT = """\
ROUTING-ONLY MODE (dry-run, no actual fetching):

This is a fast routing-decision check. WebFetch is disallowed in this session.

1. Read the relevant per-source guide(s) locally from skills/docs/<name>.md, per the AGENTS.md routing table.
2. Based on what each guide tells you, decide which official-documentation URLs you would WebFetch to fully answer the question.
3. Output ONLY the URLs you would fetch, one per line, in this EXACT format:
   WOULD_FETCH: <full-url>
4. STOP. Do NOT call WebFetch (it will fail). Do NOT write a prose answer.

CRITICAL CONSTRAINTS — violations cause eval failures:
- You MUST emit at least one WOULD_FETCH line for every per-source guide you read.
  If you read N guides, output at least N WOULD_FETCH lines.
- Do NOT answer the question in prose — not even a one-sentence summary.
  Your entire output must be WOULD_FETCH lines, nothing else.
- Even when the answer is obvious from the guide or prior knowledge, you must still
  declare which documentation URLs you would fetch to verify it.

Example output for an EDS placeholders question:
WOULD_FETCH: https://www.aem.live/docs/placeholders
WOULD_FETCH: https://www.aem.live/developer/spreadsheets
"""

WOULD_FETCH_RE = re.compile(r"^\s*WOULD_FETCH:\s*(\S+)\s*$", re.MULTILINE)


def write_claude_md():
    """Load only AGENTS.md into the external Claude config, with an eval-mode override.

    Per-source guides are intentionally excluded from the @-import so the agent must
    follow AGENTS.md's routing table to navigate to the correct guide for each question.
    Pre-loading all guides would bypass that routing decision and make routing evals
    meaningless.

    The override block forces per-source guide resolution to LOCAL absolute paths under
    `skills/docs/` rather than the cdn.jsdelivr.net URLs the AGENTS.md preamble describes
    — otherwise evals would test the published main branch instead of the working copy.
    """
    agents_md_abs = AGENTS_MD.resolve()
    docs_dir = agents_md_abs.parent / "docs"
    guide_paths = {p.stem: str(p.resolve()) for p in sorted(docs_dir.glob("*.md"))}
    guide_table = "\n".join(
        f"- `./docs/{name}.md` → `Read` the file at `{path}`"
        for name, path in guide_paths.items()
    )
    CLAUDE_MD.write_text(
        f"@{agents_md_abs}\n"
        "\n"
        "# Eval-mode override (local working copy)\n"
        "\n"
        "You are running against the LOCAL working copy of the wayfinder skills, not the "
        "published `@main` branch on cdn.jsdelivr.net.\n"
        "\n"
        "**Override the AGENTS.md `Remote base URL` preamble.** Do NOT construct any "
        "`cdn.jsdelivr.net` URLs for sub-doc references. The CDN copy may be older than the "
        "working copy under test; fetching it would invalidate the eval.\n"
        "\n"
        "**Per-source guide resolution (use `Read`, not `WebFetch`):**\n"
        f"{guide_table}\n"
        "\n"
        "Continue to use `WebFetch` for the actual Adobe documentation sources "
        "(`aem.live`, `experienceleague.adobe.com`, `docs.da.live`, `developer.adobe.com`) "
        "as the routing table directs.\n"
    )


FETCH_FAILURE_MARKERS = (
    "haven't granted",
    "permission",
    "not allowed",
    "denied",
    "blocked",
)


def _tool_result_text(content) -> str:
    """Extract a string from a tool_result `content` field (list of blocks OR plain str)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(item.get("text", ""))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def _looks_like_fetch_failure(text: str) -> bool:
    """Heuristic: short error-y tool_result indicating denial/timeout/empty."""
    t = (text or "").strip()
    if not t:
        return True
    if len(t) > 2000:
        return False  # long content is almost certainly a real fetched page
    low = t.lower()
    return any(m in low for m in FETCH_FAILURE_MARKERS)


def run_eval(prompt: str, cwd: Path, timeout: int = 300, max_fetches: int = DEFAULT_MAX_FETCHES,
             model: str | None = None, routing_only: bool = False) -> tuple[str, list[str], list[str], list[str], list[str], float]:
    """Run one eval and return (text_output, fetched_ok_urls, fetched_failed_urls, read_guides, intended_urls, elapsed_seconds).

    `fetched_ok_urls` records WebFetch calls whose tool_result returned non-empty content
    without permission/denial markers — only these count as legitimate fetches for scoring.
    `fetched_failed_urls` records WebFetch calls that were denied or returned empty.
    `read_guides` records `Read` calls against skills/docs/<name>.md (the per-source guides
    loaded locally under the eval-mode override) so the scorer can credit guide loading.
    `intended_urls` records URLs the agent declared as `WOULD_FETCH:` in routing-only mode
    (dry-run); empty in full-fetch mode.
    """
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(CLAUDE_CONFIG_DIR)}
    if routing_only:
        system_prompt = ROUTING_ONLY_SYSTEM_PROMPT
    else:
        system_prompt = (
            f"Limit yourself to at most {max_fetches} WebFetch calls. "
            "Once you have enough information to answer confidently, stop fetching and respond."
        )
    start = time.time()
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--append-system-prompt", system_prompt]
    if routing_only:
        # Belt-and-suspenders: deny WebFetch so an agent that ignores the system prompt
        # can't burn tokens fetching real pages. Denied tool_use is still captured in the
        # event stream, which is fine — we read intent from WOULD_FETCH lines instead.
        cmd += ["--disallowedTools", "WebFetch"]
    if model:
        cmd += ["--model", model]
    result = subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    elapsed = time.time() - start

    if result.returncode != 0:
        return f"[ERROR exit={result.returncode}]\n{result.stderr}", [], [], [], [], elapsed

    text_output = ""
    pending_fetches: dict[str, str] = {}  # tool_use_id -> url
    fetched_ok: list[str] = []
    fetched_failed: list[str] = []
    read_guides: list[str] = []
    skills_docs_dir = (REPO_ROOT / "skills" / "docs").resolve()

    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "result":
            text_output = event.get("result", "")
        elif event_type == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name")
                inp = block.get("input", {}) or {}
                if name == "WebFetch":
                    url = inp.get("url", "")
                    use_id = block.get("id", "")
                    if url and use_id:
                        pending_fetches[use_id] = url
                elif name == "Read":
                    path = inp.get("file_path", "") or inp.get("path", "")
                    try:
                        resolved = Path(path).resolve()
                    except Exception:
                        resolved = None
                    if resolved and resolved.parent == skills_docs_dir and resolved.suffix == ".md":
                        guide_name = resolved.stem
                        if guide_name not in read_guides:
                            read_guides.append(guide_name)
        elif event_type == "user":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") != "tool_result":
                    continue
                use_id = block.get("tool_use_id", "")
                if use_id not in pending_fetches:
                    continue
                url = pending_fetches.pop(use_id)
                text = _tool_result_text(block.get("content", ""))
                is_error = block.get("is_error", False)
                if is_error or _looks_like_fetch_failure(text):
                    fetched_failed.append(url)
                else:
                    fetched_ok.append(url)

    for url in pending_fetches.values():
        fetched_failed.append(url)

    # Parse WOULD_FETCH announcements (routing-only mode). Dedupe in first-seen order.
    intended_urls: list[str] = []
    if routing_only:
        for match in WOULD_FETCH_RE.findall(text_output):
            if match not in intended_urls:
                intended_urls.append(match)

    return text_output, fetched_ok, fetched_failed, read_guides, intended_urls, elapsed


def save_result(eval_id: int, run: int, prompt: str, expected: str, actual: str, elapsed: float,
                fetched_ok: list[str] | None = None, fetched_failed: list[str] | None = None,
                read_guides: list[str] | None = None, intended_urls: list[str] | None = None,
                routing_only: bool = False) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"eval-{eval_id:02d}-run{run}.md"

    sections = []
    if routing_only:
        sections.append("## Mode\n\nrouting-only (dry-run; no WebFetch executed)")
    if fetched_ok:
        sections.append("## Fetched URLs\n\n" + "\n".join(f"- {u}" for u in fetched_ok))
    if intended_urls:
        sections.append("## Intended fetches (routing-only mode)\n\n" + "\n".join(f"- {u}" for u in intended_urls))
    if read_guides:
        sections.append("## Loaded per-source guides (local Read)\n\n" + "\n".join(f"- {g}" for g in read_guides))
    if fetched_failed:
        sections.append("## Attempted but failed fetches\n\n" + "\n".join(f"- {u}" for u in fetched_failed))

    appendix = ("\n" + "\n\n".join(sections) + "\n") if sections else ""

    path.write_text(
        f"# eval {eval_id} run {run}\n\n"
        f"**Time:** {elapsed:.1f}s\n\n"
        f"## Prompt\n\n{prompt}\n\n"
        f"## Expected key points\n\n{expected}\n\n"
        f"## Actual output\n\n{actual}\n"
        + appendix
    )
    return path


def _execute_one(ev: dict, run: int, cwd: Path, model: str | None = None, routing_only: bool = False) -> str:
    """Run one (eval, run) and return a status line to print."""
    eval_id = ev["id"]
    prompt = ev["prompt"]
    expected = ev["expected_output"]
    try:
        actual, fetched_ok, fetched_failed, read_guides, intended_urls, elapsed = run_eval(
            prompt, cwd, model=model, routing_only=routing_only)
        path = save_result(eval_id, run, prompt, expected, actual, elapsed,
                           fetched_ok, fetched_failed, read_guides, intended_urls, routing_only)
        note_parts = []
        if intended_urls:
            note_parts.append(f"{len(intended_urls)} intended")
        if fetched_ok:
            note_parts.append(f"{len(fetched_ok)} fetched ok")
        if fetched_failed:
            note_parts.append(f"{len(fetched_failed)} fetch failed")
        if read_guides:
            note_parts.append(f"{len(read_guides)} guides read")
        fetch_note = ("  [" + ", ".join(note_parts) + "]") if note_parts else ""
        return f"  eval {eval_id:02d} run {run} → {path.relative_to(REPO_ROOT)}  ({elapsed:.1f}s){fetch_note}"
    except subprocess.TimeoutExpired:
        return f"  eval {eval_id:02d} run {run} → TIMEOUT after 300s"
    except Exception as e:
        return f"  eval {eval_id:02d} run {run} → ERROR: {e}"


def run_evals(cwd: Path, only_eval_id: int | None = None, num_runs: int = DEFAULT_NUM_RUNS,
              workers: int | None = None, model: str | None = None, routing_only: bool = True) -> None:
    if not EVALS_FILE.exists():
        print(f"  [skip] no evals at {EVALS_FILE}")
        return

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    evals = json.loads(EVALS_FILE.read_text())["evals"]
    if only_eval_id is not None:
        evals = [e for e in evals if e["id"] == only_eval_id]
        if not evals:
            print(f"  [skip] no eval with id={only_eval_id}")
            return
        for f in RESULTS_DIR.glob(f"eval-{only_eval_id:02d}-run*.md"):
            f.unlink()
    else:
        for f in RESULTS_DIR.glob("eval-*.md"):
            f.unlink()

    total = len(evals) * num_runs
    if workers is None:
        workers = total
    effective_model = model or DEFAULT_MODEL
    mode_label = "routing-only (dry-run, no WebFetch)" if routing_only else f"full-fetch (max {DEFAULT_MAX_FETCHES} fetches/eval)"
    print(f"\n{'='*60}")
    print(f"Evals: {len(evals)} × {num_runs} runs = {total} calls, {workers} workers, model: {effective_model}")
    print(f"Mode: {mode_label}")
    print(f"{'='*60}")

    write_claude_md()

    tasks = [(ev, run) for ev in evals for run in range(1, num_runs + 1)]

    if workers <= 1 or len(tasks) == 1:
        for ev, run in tasks:
            print(_execute_one(ev, run, cwd, model=effective_model, routing_only=routing_only))
        return

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_execute_one, ev, run, cwd, effective_model, routing_only): (ev["id"], run) for ev, run in tasks}
        for fut in as_completed(futures):
            print(fut.result(), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Run evals against AGENTS.md via claude")
    parser.add_argument(
        "eval_id",
        nargs="?",
        type=int,
        help="Run only this eval id (omit to run all)",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_NUM_RUNS,
        metavar="N",
        help=f"Runs per eval (default: {DEFAULT_NUM_RUNS}; use 3 when debugging variance)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help="Concurrent claude subprocesses (default: all tasks; set to 1 to serialize)",
    )
    parser.add_argument(
        "--model",
        default=None,
        metavar="MODEL",
        help=f"Model to use (default: {DEFAULT_MODEL})",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--full-fetch",
        dest="full_fetch",
        action="store_true",
        help="Full-fetch mode: agent calls WebFetch and synthesizes a complete answer (slower, for answer-depth validation).",
    )
    mode_group.add_argument(
        "--routing-only",
        dest="routing_only",
        action="store_true",
        help="Routing-only dry-run: agent loads guides and announces WOULD_FETCH URLs only (default).",
    )
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")

    routing_only = not args.full_fetch  # default is routing-only; --full-fetch opts out

    scratch = Path(tempfile.mkdtemp(prefix="claude-eval-"))
    try:
        run_evals(scratch, args.eval_id, num_runs=args.runs, workers=args.workers,
                  model=args.model, routing_only=routing_only)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    print(f"\nDone. Results in {RESULTS_DIR.relative_to(REPO_ROOT)}/")


if __name__ == "__main__":
    main()
