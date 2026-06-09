Always read @skills/AGENTS.md.

## Eval system

The eval system tests whether AGENTS.md routes questions to the right documentation source and whether the agent actually fetches from those sources before answering.

All evals live in `evals/full.json`. Each eval has an `expected_sources` field listing the source(s) the agent must fetch (a bare domain like `aem.live`, or a domain + path prefix like `experienceleague.adobe.com/developer/commerce/storefront` to disambiguate sources that share a host). Evals with `expected_guides` also check that the agent loaded the correct per-source guide from `skills/docs/`.

The scoring system measures three independent dimensions: Synthesis (answer quality), Guide (did the agent load the expected per-source guide from `skills/docs/`?), and Routing (did WebFetch calls hit the expected source domains or path prefixes?).

### Run modes

The mode is a flag — it controls how the agent runs, not which evals are in the file.

- **routing-only (default)** — WebFetch is *disabled*. The agent loads the per-source guide(s) locally, then declares the URLs it would fetch via `WOULD_FETCH: <url>` lines and stops. No actual network calls, no answer synthesis, no LLM-judge scoring (Synthesis dimension is N/A). Fast (~40s for the full suite). Use after AGENTS.md or a per-source guide changes.
- **full-fetch** — Agent calls WebFetch for real, reads official-doc pages, then writes a complete answer that the LLM judge grades against `expected_output`. Required to evaluate answer depth. Slower (~15 min for the full suite).

### Running evals

```bash
# All evals, routing-only (default, fast)
python3 scripts/run-evals.py

# Single eval by id
python3 scripts/run-evals.py 4

# 3 runs per eval (variance testing)
python3 scripts/run-evals.py --runs 3

# Full-fetch mode (real fetches + answer grading)
python3 scripts/run-evals.py --full-fetch

# Force routing-only explicitly
python3 scripts/run-evals.py --routing-only
```

### Scoring results

```bash
python3 scripts/score-evals.py
```

### Archiving results

Results are gitignored. Before a new run, copy results to a timestamped archive folder:

```bash
cp -r results/full results-archive/$(date +%Y-%m-%d)-full
```

`results-archive/` is also gitignored.

### Adding or changing evals

- Add evals to `evals/full.json` with a unique `id` and a `domain` field (e.g. `commerce-storefront`).
- `expected_sources` is required (domain or domain+path-prefix). `expected_guides` is recommended — it checks that the agent loaded the right per-source guide, which is the core routing decision.
- Each eval must have a unique `id` within the file.

## Usage metrics

Track which files are most requested via jsdelivr:

```bash
python3 scripts/check-stats.py              # text table
python3 scripts/check-stats.py --top 5      # top N files only
python3 scripts/check-stats.py --json       # raw JSON output
```

The script fetches from the jsdelivr stats API and displays request counts.
