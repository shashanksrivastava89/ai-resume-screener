"""Adverse-impact check over a finished run (four-fifths rule, production §12).

Reads what the run already wrote (run_meta.json for the policy's monitoring
categories, candidates/<id>.json for each candidate's band) and asks the EEO
port for self-identification answers. The run never sees EEO data; this step
runs afterwards and returns group-level aggregates only.
"""

from __future__ import annotations

import json
from pathlib import Path

from resume_screener.critic import MonitorResult, four_fifths_monitor
from resume_screener.eeo.base import EEOSource


def run_selections(run_dir: str | Path, selected_bands: list[str]) -> dict[str, bool]:
    """{candidate_id: advanced by the tool?} for every candidate in a run.

    Selected = met every hard gate AND landed in one of ``selected_bands``. Every
    candidate in the run counts as an applicant (nobody is hidden, so nobody is
    dropped from the denominator)."""
    chosen = set(selected_bands)
    selections: dict[str, bool] = {}
    candidates_dir = Path(run_dir) / "candidates"
    if not candidates_dir.is_dir():
        raise FileNotFoundError(f"No candidates/ folder in {run_dir} — is this a run output folder?")
    for path in sorted(candidates_dir.glob("*.json")):
        if path.name.startswith("_"):  # index files beside the records
            continue
        score = json.loads(path.read_text(encoding="utf-8")).get("score") or {}
        cid = score.get("candidate_id")
        if not cid:
            continue
        eligible = (score.get("layer1") or {}).get("eligible", True)
        selections[str(cid)] = bool(eligible) and score.get("fit_band") in chosen
    return selections


def monitor_run(
    run_dir: str | Path,
    source: EEOSource,
    *,
    selected_bands: list[str],
    min_group_size: int,
) -> tuple[dict, list[MonitorResult]]:
    """(run_meta, one MonitorResult per monitoring category of the run's policy)."""
    run_dir = Path(run_dir)
    meta_path = run_dir / "run_meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"No run_meta.json in {run_dir} — is this a run output folder?")
    run_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    categories = list(run_meta.get("monitoring_categories") or [])
    selections = run_selections(run_dir, selected_bands) if source.configured else None
    return run_meta, four_fifths_monitor(categories, selections, source, min_group_size=min_group_size)
