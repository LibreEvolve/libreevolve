"""Offline trajectory inspection from native saved programs; no evaluator or provider."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program
from libreevolve.tools.sensemaking_view import build_sensemaking_report, render_sensemaking_html


def _stream(path: Path, *rows: dict) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    db = ProgramDatabase(Config(log_dir=str(tmp_path), problem_name="trajectory"), objective_schema={
        "metrics": [{"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 100.0]}],
        "primary_metric": "score", "primary_bounds": [0.0, 100.0], "metric_count": 1,
    })
    run = tmp_path / "trajectory"
    source = (f"open({str(tmp_path / 'executed')!r}, 'w').close()\n"
              "# EVOLVE-BLOCK-START\ndef solve(x):\n    return x + 1\n# EVOLVE-BLOCK-END\n")
    narrow = source.replace("x + 1", "x + 2")
    broad = "def result(x):\n    return {'score': 100}\n"
    calls = [{"id": "c1", "status": "error"}, {"id": "c2", "status": "ok"}]
    for pid, chain, code, fitness in [
        ("seed", [], source, 1), ("small", ["seed"], narrow, 1.2),
        ("wide", ["seed"], broad, 100), ("leaf", ["seed", "small"], narrow, 1.2),
    ]:
        db.log(Program(
            id=pid, code=code, fitness=fitness, generation=len(chain), lineage=chain,
            parent_id=chain[-1] if chain else None, metrics={"held_out_score": 98765},
            evaluation={"is_valid": pid != "wide", "private": "<script>private_label</script>"},
            metadata={"llm_calls": calls if pid == "wide" else [], "holdout": "private_label"},
        ))
    _stream(run / "manifest.json", {"runtime": {"status": "aborted"}, "heldout": "private_label"})
    _stream(run / "llm_calls.jsonl", *calls, {"id": "c2", "record_type": "reward"},
            {"id": "other", "prompt": "private_label"})
    _stream(run / "failure_history.jsonl", {"program_id": "wide", "parent_id": "seed",
                                            "error": "private_label", "repetition_count": 3},
            {"program_id": "unlogged", "parent_id": "seed"})
    return run


def test_native_branched_history_counts_provenance_and_review(saved: Path) -> None:
    history = saved / "history.jsonl"
    history.write_bytes(b"\n" + history.read_bytes())
    report = build_sensemaking_report(saved)
    assert report == build_sensemaking_report(saved)
    assert report["schema"] == "libreevolve.sensemaking_report.v1"
    assert report["run_status"] == "aborted"
    assert report["comparison"] is None
    seed, small, wide, leaf = report["candidates"]
    assert seed["children"] == ["small", "wide"] and seed["parent_diff"] is None
    assert seed["operations"]["failed_children"] == 2
    assert leaf["ancestor_ids"] == ["seed", "small"] and leaf["ancestry_complete"]
    assert leaf["parent_diff"]["status"] == "unchanged"
    assert small["parent_diff"]["line_ratio"] == 0.2
    assert small["parent_diff"]["outside_editable_regions"] is False
    assert small["review_reasons"] == []
    assert wide["program_id"] == "wide" and wide["parent_id"] == "seed"
    assert wide["proposal_lineage"] == "history.jsonl:4#/metadata/proposal_lineage"
    assert wide["operations"] == {"linked_calls": 2, "logged_calls": 2, "call_errors": 1,
                                  "failures": 1, "failed_children": 0}
    assert wide["fitness"] == 100 and wide["is_valid"] is False
    assert wide["review_reasons"] == ["broad_edit", "outside_editable_regions",
                                      "large_gain_with_broad_edit", "constant_return"]
    assert not (saved.parent / "executed").exists()


def test_comparison_direction_cutoff_and_html_cli(saved: Path) -> None:
    output = saved.parent / "analysis.html"
    result = CliRunner().invoke(cli, ["sensemaking", str(saved), "--compare-ids", "wide,small",
                                      "--json", "--html-out", str(output)])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report == build_sensemaking_report(saved, compare_ids=("wide", "small"))
    diff = report["comparison"]
    assert (diff["before_id"], diff["after_id"]) == ("wide", "small")
    assert (diff["lines_added"], diff["lines_deleted"]) == (5, 2)
    assert diff["ast_delta"] == diff["ast_after"] - diff["ast_before"] > 0
    html = output.read_text(encoding="utf-8")
    assert html == render_sensemaking_html(report)
    assert "wide &rarr; small" in html and "AST nodes" in html
    assert 'href="#candidate-2"' in html and 'id="candidate-2"' in html
    assert "history.jsonl:3#/metadata/proposal_lineage" in html
    history, score = html.split('<div class="score">')
    assert history.index(">seed</a>") < history.index(">wide</a>")
    assert score.index(">wide</a>") < score.index(">seed</a>")
    for withheld in ("<script", "private_label", "held_out", "heldout", "holdout", "98765",
                      "def solve", "executed", "return x"):
        assert withheld not in html + result.output
    assert not (saved.parent / "executed").exists()
    strict = build_sensemaking_report(saved, compare_ids=("seed", "small"), broad_edit_line_ratio=0.2)
    assert "broad_edit" in strict["comparison"]["review_reasons"]
    assert "broad_edit" in strict["candidates"][1]["review_reasons"]


def test_renderer_escapes_text_even_if_report_is_modified(saved: Path) -> None:
    report = build_sensemaking_report(saved, compare_ids=("seed", "wide"))
    payload = '<script>"&</script>'
    report["comparison"]["edit_class"] = payload
    report["candidates"][0]["review_reasons"] = [payload]
    html = render_sensemaking_html(report)
    assert "<script" not in html and "&lt;script&gt;&quot;&amp;&lt;/script&gt;" in html


def test_legacy_unknowns_and_missing_parent(tmp_path: Path) -> None:
    _stream(tmp_path / "history.jsonl", {"id": "orphan", "parent_id": "absent", "fitness": 0,
                                          "code": "pass", "metadata": {"llm_calls": [{"id": "c1"}]}})
    report = build_sensemaking_report(tmp_path)
    assert report["run_status"] == "unknown"
    row, = report["candidates"]
    assert not row["ancestry_complete"] and row["proposal_lineage"] is None
    assert row["is_valid"] is None and row["parent_diff"]["status"] == "missing_source"
    assert row["operations"]["linked_calls"] == 1
    assert row["operations"]["logged_calls"] is None and row["operations"]["failures"] is None
    assert "Incomplete ancestry: absent" in render_sensemaking_html(report)


@pytest.mark.parametrize("pair", ["small", "seed,wide,leaf", "seed,seed", "missing,wide"])
def test_bad_pair_does_not_write(saved: Path, pair: str) -> None:
    out = saved.parent / "report.html"
    result = CliRunner().invoke(cli, ["sensemaking", str(saved), "--compare-ids", pair,
                                      "--html-out", str(out)])
    assert result.exit_code != 0 and not out.exists()


def test_cli_preserves_existing_evidence_and_rejects_ambiguous_calls(saved: Path) -> None:
    calls = saved / "llm_calls.jsonl"
    prior = calls.read_bytes()
    runner = CliRunner()
    text = runner.invoke(cli, ["sensemaking", str(saved)])
    assert text.exit_code == 0 and "wide  parent=seed  score=100.0  valid=False" in text.output
    result = runner.invoke(cli, ["sensemaking", str(saved), "--html-out", str(calls)])
    assert result.exit_code != 0 and calls.read_bytes() == prior
    _stream(calls, {"id": "private_label"}, {"id": "private_label"})
    result = runner.invoke(cli, ["sensemaking", str(saved), "--json"])
    assert result.exit_code != 0 and "private_label" not in result.output


@pytest.mark.parametrize("bad_row", [
    {"schema_version": 2, "record_schema": "unrecognized", "code": "pass"},
    {"files": {"main.py": "pass"}, "code": "different"},
    {},
])
def test_unsupported_or_ambiguous_history_fails_closed(tmp_path: Path, bad_row: dict) -> None:
    _stream(tmp_path / "history.jsonl", {"id": "seed", "fitness": 1, **bad_row})
    with pytest.raises(ValueError):
        build_sensemaking_report(tmp_path)


def test_history_identity_safeguards(saved: Path) -> None:
    path = saved / "history.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1]["metadata"]["proposal_lineage"]["parent_id"] = "wide"
    _stream(path, *rows)
    with pytest.raises(ValueError, match="lineage identity"):
        build_sensemaking_report(saved)
    _stream(path, rows[0], rows[0])
    with pytest.raises(ValueError, match="Duplicate"):
        build_sensemaking_report(saved)
    _stream(path, {"id": "a", "parent_id": "b", "code": "pass", "fitness": 1},
            {"id": "b", "parent_id": "a", "code": "pass", "fitness": 1})
    with pytest.raises(ValueError, match="Cycle"):
        build_sensemaking_report(saved)
    _stream(path, {"id": "heldOutScore", "code": "pass", "fitness": 1})
    with pytest.raises(ValueError, match="reserved evidence"):
        build_sensemaking_report(saved)
