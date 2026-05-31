#!/usr/bin/env python3
"""
Run evals against AGENTS.md via claude-ext and save outputs to results/.

Two eval sets live in evals/:
  routing.json   — 12 evals chosen for non-obvious routing decisions; run by default
  synthesis.json — 24 evals focused on answer depth; run for milestone / pre-merge validation

Usage:
    python3 scripts/run-evals.py                    # routing evals (default)
    python3 scripts/run-evals.py routing            # same
    python3 scripts/run-evals.py synthesis          # full synthesis suite
    python3 scripts/run-evals.py routing 4          # single eval by id
    python3 scripts/run-evals.py --runs 3 routing   # 3 runs per eval (variance testing)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
EVALS_DIR = REPO_ROOT / "evals"
RESULTS_DIR = REPO_ROOT / "results"
AGENTS_MD = REPO_ROOT / "skills" / "AGENTS.md"
CLAUDE_CONFIG_DIR = Path.home() / ".claude-external"
CLAUDE_MD = CLAUDE_CONFIG_DIR / "CLAUDE.md"

EVAL_TYPES = ["routing", "synthesis"]
DEFAULT_NUM_RUNS = 1
DEFAULT_MAX_FETCHES = 15
DEFAULT_MODELS = {
    "routing": "claude-sonnet-4-6",
    "synthesis": "claude-sonnet-4-6",
}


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


def run_eval(prompt: str, cwd: Path, timeout: int = 300, max_fetches: int = DEFAULT_MAX_FETCHES, model: str | None = None) -> tuple[str, list[str], list[str], list[str], float]:
    """Run one eval and return (text_output, fetched_ok_urls, fetched_failed_urls, read_guides, elapsed_seconds).

    `fetched_ok_urls` records WebFetch calls whose tool_result returned non-empty content
    without permission/denial markers — only these count as legitimate fetches for scoring.
    `fetched_failed_urls` records WebFetch calls that were denied or returned empty.
    `read_guides` records `Read` calls against skills/docs/<name>.md (the per-source guides
    loaded locally under the eval-mode override) so the scorer can credit guide loading.
    """
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(CLAUDE_CONFIG_DIR)}
    fetch_cap = (
        f"Limit yourself to at most {max_fetches} WebFetch calls. "
        "Once you have enough information to answer confidently, stop fetching and respond."
    )
    start = time.time()
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--append-system-prompt", fetch_cap]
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
        return f"[ERROR exit={result.returncode}]\n{result.stderr}", [], [], [], elapsed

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

    # Any leftover pending fetches never got a tool_result — treat as failed.
    for url in pending_fetches.values():
        fetched_failed.append(url)

    return text_output, fetched_ok, fetched_failed, read_guides, elapsed


def save_result(eval_type: str, eval_id: int, run: int, domain: str, prompt: str, expected: str, actual: str, elapsed: float,
                fetched_ok: list[str] | None = None, fetched_failed: list[str] | None = None,
                read_guides: list[str] | None = None) -> Path:
    type_results = RESULTS_DIR / eval_type
    type_results.mkdir(parents=True, exist_ok=True)
    path = type_results / f"eval-{eval_id:02d}-run{run}.md"

    sections = []
    # "Fetched URLs" remains the scorer-canonical section (only successful fetches).
    # Older scorer code expects this exact heading.
    if fetched_ok:
        sections.append("## Fetched URLs\n\n" + "\n".join(f"- {u}" for u in fetched_ok))
    if read_guides:
        sections.append("## Loaded per-source guides (local Read)\n\n" + "\n".join(f"- {g}" for g in read_guides))
    if fetched_failed:
        sections.append("## Attempted but failed fetches\n\n" + "\n".join(f"- {u}" for u in fetched_failed))

    appendix = ("\n" + "\n\n".join(sections) + "\n") if sections else ""

    path.write_text(
        f"# {domain} — eval {eval_id} run {run}\n\n"
        f"**Time:** {elapsed:.1f}s\n\n"
        f"## Prompt\n\n{prompt}\n\n"
        f"## Expected key points\n\n{expected}\n\n"
        f"## Actual output\n\n{actual}\n"
        + appendix
    )
    return path


def _execute_one(eval_type: str, ev: dict, run: int, cwd: Path, model: str | None = None) -> str:
    """Run one (eval, run) and return a status line to print."""
    eval_id = ev["id"]
    domain = ev.get("domain", eval_type)
    prompt = ev["prompt"]
    expected = ev["expected_output"]
    try:
        actual, fetched_ok, fetched_failed, read_guides, elapsed = run_eval(prompt, cwd, model=model)
        path = save_result(eval_type, eval_id, run, domain, prompt, expected, actual, elapsed,
                           fetched_ok, fetched_failed, read_guides)
        note_parts = []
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


def run_eval_type(eval_type: str, cwd: Path, only_eval_id: int | None = None, num_runs: int = DEFAULT_NUM_RUNS, workers: int | None = None, model: str | None = None) -> None:
    evals_path = EVALS_DIR / f"{eval_type}.json"
    if not evals_path.exists():
        print(f"  [skip] no evals at {evals_path}")
        return

    type_results = RESULTS_DIR / eval_type
    type_results.mkdir(parents=True, exist_ok=True)

    evals = json.loads(evals_path.read_text())["evals"]
    if only_eval_id is not None:
        evals = [e for e in evals if e["id"] == only_eval_id]
        if not evals:
            print(f"  [skip] no eval with id={only_eval_id} in {eval_type}")
            return
        for f in type_results.glob(f"eval-{only_eval_id:02d}-run*.md"):
            f.unlink()
    else:
        for f in type_results.glob("eval-*.md"):
            f.unlink()

    total = len(evals) * num_runs
    if workers is None:
        workers = total
    effective_model = model or DEFAULT_MODELS[eval_type]
    print(f"\n{'='*60}")
    print(f"Eval type: {eval_type}  ({len(evals)} evals × {num_runs} runs = {total} calls, {workers} workers, max {DEFAULT_MAX_FETCHES} fetches/eval, model: {effective_model})")
    print(f"{'='*60}")

    write_claude_md()

    tasks = [(ev, run) for ev in evals for run in range(1, num_runs + 1)]

    if workers <= 1 or len(tasks) == 1:
        for ev, run in tasks:
            print(_execute_one(eval_type, ev, run, cwd, model=effective_model))
        return

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_execute_one, eval_type, ev, run, cwd, effective_model): (ev["id"], run) for ev, run in tasks}
        for fut in as_completed(futures):
            print(fut.result(), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Run evals against AGENTS.md via claude-ext")
    parser.add_argument(
        "eval_type",
        nargs="?",
        default="routing",
        choices=EVAL_TYPES,
        help=f"Eval set to run (default: routing). Choices: {', '.join(EVAL_TYPES)}",
    )
    parser.add_argument(
        "eval_id",
        nargs="?",
        type=int,
        help="Run only this eval id",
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
        help=f"Model to use (default: {DEFAULT_MODELS['routing']} for routing, {DEFAULT_MODELS['synthesis']} for synthesis)",
    )
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")

    scratch = Path(tempfile.mkdtemp(prefix="claude-eval-"))
    try:
        run_eval_type(args.eval_type, scratch, args.eval_id, num_runs=args.runs, workers=args.workers, model=args.model)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    print(f"\nDone. Results in {RESULTS_DIR.relative_to(REPO_ROOT)}/{args.eval_type}/")


if __name__ == "__main__":
    main()
