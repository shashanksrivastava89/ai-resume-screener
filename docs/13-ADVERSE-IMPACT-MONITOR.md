# 13 — Adverse-impact monitor (four-fifths rule)

Status: built behind the EEO port; not connected to a live data source. Tested
with synthetic data only. The packs and thresholds still need the post-PoC
HR + Legal review before any result is used on a live requisition.

## What it answers

For one finished run, and for each monitoring category the job location's
policy lists (`policies/*.yaml → monitoring_categories`): did the tool advance
every self-identified group at a rate of at least four-fifths of the
best-advanced group?

- **Selected** = met every hard gate and landed in a band listed in
  `eeo.selected_bands` (default `Strong`). This measures the tool's output,
  which is what an LL144 / EEOC review of a screening tool looks at.
- **Selection rate** = selected ÷ applicants, per group.
- **Impact ratio** = group rate ÷ highest group rate. Under 0.8 is flagged.
- A flag asks a person to review how the pool was screened. It never changes a
  score, a band or anyone's place in the list.

## Where the data comes from, and why it stays apart

```
 run (scoring path)                         EEO store (separate)
 ───────────────────                        ─────────────────────
 candidates/<id>.json ──► selections ─┐     ATS EEO module / HRIS export /
 run_meta.json ──► categories         │     access-controlled CSV
                                      ▼            │
                     critic.four_fifths_monitor ◄──┘  EEOSource.groups_for(category, pool ids)
                                      │
                                      ▼
                         group-level counts and ratios only
```

- `resume_screener/eeo/` is a port, like `ats/`: one method,
  `groups_for(category, candidate_ids) -> {candidate_id: group}`. Adapters:
  `none` (default; the monitor says "not configured") and `csv`
  (`candidate_id,category,group`, one row per candidate per category).
  An iCIMS / Greenhouse / Lever EEO adapter implements the same method.
- Nothing on the scoring path imports `eeo/`. A test parses every module and
  fails if anything outside `critic.py`, `adverse_impact.py` and `cli.py` does.
- The check runs after the run has finished, asks for one category at a time
  and only for that run's candidates, and returns aggregates. No candidate's
  group is written to the run folder, a report, a log or the UI.
- The EEO file must live outside `data/` and the run output, in its own
  access-controlled location. `config.yaml` only names the path.

## Honest gaps instead of guesses

| Situation | Result |
|---|---|
| No EEO source configured | `n/a`, "not configured" |
| Candidate didn't answer, or answered "prefer not to say" | Counted as undisclosed, left out of every rate |
| Group smaller than `eeo.min_group_size` (default 5) | Named, but no rate (unstable and re-identifiable) |
| Fewer than two groups big enough | `n/a`, says why |
| Nobody selected | `n/a`, says why |
| Policy lists `caste` | Refused before the source is asked (never collected) |

## Using it

```yaml
# config.yaml
eeo:
  provider: csv
  path: /secure/eeo/self_id.csv
  min_group_size: 5
  selected_bands: [Strong]
```

```
screener adverse-impact --out output/<run>          # readable summary
screener adverse-impact --out output/<run> --json   # for a report or audit file
```

## Open questions for HR + Legal

1. Is `Strong` the right definition of "selected", or `Strong` + `Possible`?
   LL144 also accepts a scoring rate (above the pool median) for score-based tools.
2. Is 5 the right minimum group size? LL144 lets an auditor exclude categories
   under 2% of the data; EEOC guidance warns about small samples.
3. Where does the production feed come from (the ATS's EEO module is the likely
   source), and who may run the check?
4. Should results be kept with the run (as an aggregate-only file) for the
   annual bias audit, or produced on demand?
