"""Adverse-impact monitor (four-fifths rule) over separately held EEO data.

All data here is synthetic: made-up candidate ids and group labels, built in
code. Offline; no Azure, no real candidate data.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from resume_screener.adverse_impact import monitor_run, run_selections
from resume_screener.config import AppConfig, ConfigError, EEOConfig
from resume_screener.critic import four_fifths_monitor, selections_from_bands
from resume_screener.eeo import (
    EEOError,
    EEOSource,
    NoEEOSource,
    category_key,
    get_eeo_source,
)
from resume_screener.eeo.csv_file import CsvEEOSource

GENDER = "gender (voluntary self-disclosure)"
DISABILITY = "disability (voluntary self-disclosure)"


class DictSource(EEOSource):
    """In-memory EEO source: {category_key: {candidate_id: group}}. Records every ask."""

    def __init__(self, data: dict[str, dict[str, str]]):
        self.data = data
        self.asked: list[tuple[str, set[str]]] = []

    def _fetch(self, category, candidate_ids):
        self.asked.append((category, set(candidate_ids)))
        return dict(self.data.get(category, {}))


def _pool(spec: dict[str, tuple[int, int]], prefix="c") -> tuple[dict[str, bool], dict[str, str]]:
    """spec = {group: (applicants, selected)} -> (selections, {cid: group})."""
    selections, groups, n = {}, {}, 0
    for group, (applicants, selected) in spec.items():
        for i in range(applicants):
            cid = f"{prefix}{n:04d}"
            n += 1
            selections[cid] = i < selected
            groups[cid] = group
    return selections, groups


# --- the math ---------------------------------------------------------------------------


def test_textbook_case_flags_the_lower_group():
    # EEOC Uniform Guidelines example shape: 60% vs 30% -> ratio 0.5
    selections, groups = _pool({"Men": (80, 48), "Women": (40, 12)})
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.group_selection_rates == {"Men": 0.6, "Women": 0.3}
    assert r.group_impact_ratios == {"Men": 1.0, "Women": 0.5}
    assert r.impact_ratio == 0.5
    assert r.passes_four_fifths is False
    assert r.below_four_fifths == ["Women"]
    assert r.group_counts == {"Men": 80, "Women": 40}
    assert r.pool_size == 120 and r.undisclosed == 0
    assert "not a finding of bias" in r.note


def test_ratio_exactly_four_fifths_passes():
    selections, groups = _pool({"A": (50, 25), "B": (50, 20)})  # 0.4 / 0.5 = 0.8
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.impact_ratio == 0.8 and r.passes_four_fifths is True and r.below_four_fifths == []


def test_just_under_four_fifths_fails():
    selections, groups = _pool({"A": (100, 50), "B": (100, 39)})  # 0.78
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.passes_four_fifths is False and r.below_four_fifths == ["B"]


def test_three_groups_each_compared_to_the_highest():
    selections, groups = _pool({"A": (20, 10), "B": (20, 9), "C": (20, 4)})
    [r] = four_fifths_monitor(["race/ethnicity (voluntary EEO self-identification)"], selections,
                              DictSource({"race/ethnicity": groups}))
    assert r.group_impact_ratios == {"A": 1.0, "B": 0.9, "C": 0.4}
    assert r.below_four_fifths == ["C"]


def test_undisclosed_are_counted_not_guessed():
    selections, groups = _pool({"Men": (10, 5), "Women": (10, 5), "Prefer not to say": (6, 0)})
    selections["nobody-answered"] = True  # absent from the source entirely
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.undisclosed == 7
    assert set(r.group_selection_rates) == {"Men", "Women"}
    assert r.passes_four_fifths is True


def test_small_groups_are_named_but_get_no_rate():
    selections, groups = _pool({"Men": (30, 15), "Women": (30, 14), "Non-binary": (2, 0)})
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.small_groups == ["Non-binary"]
    assert "Non-binary" not in r.group_selection_rates and "Non-binary" not in r.group_counts
    assert r.passes_four_fifths is True
    assert "Too few to report: Non-binary" in r.note


def test_min_group_size_is_a_knob():
    selections, groups = _pool({"Men": (30, 15), "Women": (30, 14), "Non-binary": (3, 0)})
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}), min_group_size=3)
    assert r.passes_four_fifths is False and r.below_four_fifths == ["Non-binary"]


def test_fewer_than_two_reportable_groups_is_not_computable():
    selections, groups = _pool({"Men": (30, 15), "Women": (3, 1)})
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.passes_four_fifths is None and r.impact_ratio is None
    assert "fewer than two groups" in r.note


def test_nobody_selected_is_not_computable():
    selections, groups = _pool({"Men": (10, 0), "Women": (10, 0)})
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert r.passes_four_fifths is None and "nobody" in r.note
    assert r.group_selection_rates == {"Men": 0.0, "Women": 0.0}


def test_each_category_is_independent():
    selections, gender = _pool({"Men": (20, 10), "Women": (20, 10)})
    disability = {cid: ("Yes" if i % 4 == 0 else "No") for i, cid in enumerate(selections)}
    for i, cid in enumerate(selections):  # every disclosed-disability candidate unselected
        if disability[cid] == "Yes":
            selections[cid] = False
    src = DictSource({"gender": gender, "disability": disability})
    g, d = four_fifths_monitor([GENDER, DISABILITY], selections, src)
    assert g.category == GENDER and d.category == DISABILITY
    assert d.passes_four_fifths is False and d.below_four_fifths == ["Yes"]


def test_no_categories_means_no_results():
    assert four_fifths_monitor([], {"c1": True}, DictSource({})) == []


# --- honesty when unconfigured (the PoC default) ---------------------------------------


def test_without_a_source_nothing_is_computed():
    for source in (None, NoEEOSource()):
        results = four_fifths_monitor([GENDER, DISABILITY], {"c1": True}, source)
        assert [r.passes_four_fifths for r in results] == [None, None]
        assert all("Not computed" in r.note and "not configured" in r.note for r in results)


def test_without_selections_nothing_is_computed():
    [r] = four_fifths_monitor([GENDER], None, DictSource({"gender": {"c1": "Men"}}))
    assert r.passes_four_fifths is None


# --- the port's guarantees -------------------------------------------------------------


def test_source_is_asked_only_for_the_pool_and_the_policy_categories():
    selections, groups = _pool({"Men": (10, 5), "Women": (10, 5)})
    groups["someone-else"] = "Men"  # in the EEO store but not in this pool
    src = DictSource({"gender": groups, "race/ethnicity": {"c0000": "X"}})
    [r] = four_fifths_monitor([GENDER], selections, src)
    assert [cat for cat, _ in src.asked] == ["gender"]
    assert src.asked[0][1] == set(selections)
    assert r.group_counts == {"Men": 10, "Women": 10}  # the outsider never counted
    assert src.groups_for(GENDER, ["someone-else", "c0000"]) == {"someone-else": "Men", "c0000": "Men"}
    assert src.groups_for(GENDER, []) == {}


def test_caste_is_never_monitored_even_if_a_policy_lists_it():
    src = DictSource({"caste": {"c1": "x"}})
    with pytest.raises(EEOError, match="never collected"):
        four_fifths_monitor(["caste (voluntary)"], {"c1": True}, src)
    assert src.asked == []  # refused before the adapter was asked


def test_category_key_strips_the_collection_note():
    assert category_key("gender (voluntary self-disclosure)") == "gender"
    assert category_key("Race/Ethnicity (LL144 audit categories)") == "race/ethnicity"
    assert category_key("  disability ") == "disability"


def test_results_carry_no_candidate_ids():
    selections, groups = _pool({"Men": (10, 5), "Women": (10, 3)}, prefix="secret-id-")
    [r] = four_fifths_monitor([GENDER], selections, DictSource({"gender": groups}))
    assert "secret-id-" not in r.model_dump_json()


def test_scoring_path_never_imports_the_eeo_port():
    """Only the pool monitor, the run-level check and the CLI may import eeo/."""
    allowed = {"critic.py", "adverse_impact.py", "cli.py"}
    pkg = Path(__file__).resolve().parents[1] / "src" / "resume_screener"
    offenders = []
    for path in pkg.rglob("*.py"):
        if path.parent.name == "eeo" or path.name in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            if any(n == "resume_screener.eeo" or n.startswith("resume_screener.eeo.") for n in names):
                offenders.append(str(path.relative_to(pkg)))
    assert offenders == []


def test_selections_from_bands():
    rows = [("a", "Strong"), ("b", "Possible"), ("c", "Not a fit")]
    assert selections_from_bands(rows) == {"a": True, "b": False, "c": False}
    assert selections_from_bands(rows, ["Strong", "Possible"]) == {"a": True, "b": True, "c": False}


# --- CSV adapter + factory -------------------------------------------------------------


def _write_csv(path: Path, rows: list[tuple[str, str, str]], header="candidate_id,category,group") -> Path:
    path.write_text(header + "\n" + "\n".join(",".join(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_csv_source_reads_one_category_for_the_asked_candidates(tmp_path):
    path = _write_csv(tmp_path / "eeo.csv", [
        ("c1", "gender", "Women"), ("c2", "Gender (voluntary self-disclosure)", "Men"),
        ("c3", "gender", "Women"), ("c1", "disability", "No"),
    ])
    src = CsvEEOSource(path)
    assert src.groups_for(GENDER, ["c1", "c2"]) == {"c1": "Women", "c2": "Men"}
    assert src.groups_for(DISABILITY, ["c1", "c2"]) == {"c1": "No"}


def test_csv_source_refuses_a_bad_file(tmp_path):
    with pytest.raises(EEOError, match="not found"):
        CsvEEOSource(tmp_path / "missing.csv").groups_for(GENDER, ["c1"])
    bad = _write_csv(tmp_path / "bad.csv", [("c1", "Women")], header="candidate_id,group")
    with pytest.raises(EEOError, match="missing column"):
        CsvEEOSource(bad).groups_for(GENDER, ["c1"])
    dup = _write_csv(tmp_path / "dup.csv", [("c1", "gender", "Women"), ("c1", "gender", "Men")])
    with pytest.raises(EEOError, match="two 'gender' answers"):
        CsvEEOSource(dup).groups_for(GENDER, ["c1"])


def test_factory(tmp_path):
    assert isinstance(get_eeo_source(AppConfig()), NoEEOSource)
    cfg = AppConfig(eeo=EEOConfig(provider="csv", path=str(tmp_path / "e.csv")))
    assert isinstance(get_eeo_source(cfg), CsvEEOSource)
    with pytest.raises(ConfigError, match="eeo.path"):
        get_eeo_source(AppConfig(eeo=EEOConfig(provider="csv")))


# --- over a run's output folder --------------------------------------------------------


def _fake_run(run_dir: Path, bands: dict[str, tuple[str, bool]], categories: list[str]) -> Path:
    (run_dir / "candidates").mkdir(parents=True)
    (run_dir / "run_meta.json").write_text(json.dumps(
        {"run_id": "r-synthetic", "jurisdiction": "IN", "monitoring_categories": categories}))
    for cid, (band, eligible) in bands.items():
        (run_dir / "candidates" / f"{cid}.json").write_text(json.dumps(
            {"score": {"candidate_id": cid, "fit_band": band, "layer1": {"eligible": eligible}}}))
    return run_dir


def test_run_selections_require_the_gate_and_a_selected_band(tmp_path):
    run = _fake_run(tmp_path / "run", {
        "a": ("Strong", True), "b": ("Strong", False), "c": ("Possible", True), "d": ("Not a fit", True),
    }, [GENDER])
    assert run_selections(run, ["Strong"]) == {"a": True, "b": False, "c": False, "d": False}
    assert run_selections(run, ["Strong", "Possible"])["c"] is True


def test_monitor_run_and_cli_end_to_end(tmp_path, monkeypatch):
    spec = {"Men": (10, 6), "Women": (10, 2)}
    selections, groups = _pool(spec)
    run = _fake_run(tmp_path / "run",
                    {cid: ("Strong" if sel else "Possible", True) for cid, sel in selections.items()},
                    [GENDER])
    (tmp_path / "secure").mkdir()  # the EEO export lives apart from the run output
    eeo_csv = _write_csv(tmp_path / "secure" / "eeo.csv", [(cid, "gender", g) for cid, g in groups.items()])

    meta, [r] = monitor_run(run, CsvEEOSource(eeo_csv), selected_bands=["Strong"], min_group_size=5)
    assert meta["run_id"] == "r-synthetic"
    assert r.group_selection_rates == {"Men": 0.6, "Women": 0.2} and r.passes_four_fifths is False

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(f"eeo:\n  provider: csv\n  path: {eeo_csv}\n", encoding="utf-8")
    from resume_screener.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["adverse-impact", "--out", str(run)])
    assert result.exit_code == 0, result.output
    assert "REVIEW" in result.output and "impact ratio 0.33" in result.output
    assert "c0000" not in result.output  # aggregates only

    as_json = CliRunner().invoke(cli_app, ["adverse-impact", "--out", str(run), "--json"])
    assert json.loads(as_json.output)[0]["below_four_fifths"] == ["Women"]

    (tmp_path / "config.yaml").write_text("eeo:\n  provider: none\n", encoding="utf-8")
    unconfigured = CliRunner().invoke(cli_app, ["adverse-impact", "--out", str(run)])
    assert unconfigured.exit_code == 0 and "not configured" in unconfigured.output

    missing = CliRunner().invoke(cli_app, ["adverse-impact", "--out", str(tmp_path / "nope")])
    assert missing.exit_code == 1 and "run_meta.json" in missing.output
