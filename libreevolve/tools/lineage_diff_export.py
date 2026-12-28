"""Private, offline source-diff exhibit for a recorded best candidate.

Run ``python -m libreevolve.tools.lineage_diff_export RUN --out-dir PRIVATE``.
The destination must be new and outside the run. Both files contain source;
keep them private and separate from public share records. The winner must be
identified by a completed best-artifact validator boundary binding. No source
is read from the current workspace or executed.
"""
from __future__ import annotations

import argparse
import difflib
from fractions import Fraction
import hashlib
from io import StringIO
import json
import math
from pathlib import Path
import re
import shutil
import sys

from libreevolve.core.database import (
    DUPLICATE_WORK_LINEAGE_METADATA_KEY, DUPLICATE_WORK_LINEAGE_SCHEMA,
)
from libreevolve.core.export_validator_boundary import (
    EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA, ValidatorBoundaryBindingError,
    compute_validator_boundary_binding, require_matching_binding,
)
from libreevolve.core.jsonl import iter_strict_jsonl_objects, load_strict_json_object
from libreevolve.core.mutation_operators import CROSSOVER_DECISION_METADATA_KEY, CROSSOVER_DECISION_SCHEMA
from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA
from libreevolve.core.prompt_context_snapshot import PROGRAM_ROLE_PARENT, PROMPT_CONTEXT_SNAPSHOT_SCHEMA
from libreevolve.core.proposal_lineage import lineage_from_history_record
from libreevolve.population.program import (
    ID_DIGEST_HEX_CHARS, PROGRAM_ID_SCHEME_GENERATED, PROGRAM_ID_SCHEME_SEED, program_id_scheme,
)
from libreevolve.problems.loader import SeedValidationCode
from libreevolve.tools.evotrace import EDIT_TAXONOMY_VERSION, classify_edit

SCHEMA = "libreevolve.lineage_diff_export.v1"


class LineageExportError(ValueError):
    """The recorded winner or its history cannot be reconstructed."""


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _effective_primary(row: dict) -> str | None:
    primary = row.get("primary_file")
    if primary is None and "code" in row:
        return "main.py"
    return primary


def _sources(row: dict) -> dict[str, str]:
    versioned = "record_schema" in row or "schema_version" in row
    files = row.get("files")
    if files:
        if not isinstance(files, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) for k, v in files.items()
        ):
            raise LineageExportError(f"unavailable source for {row['id']!r}")
        primary = row.get("primary_file")
        if (versioned or primary is not None) and (not isinstance(primary, str) or primary not in files):
            raise LineageExportError(f"unavailable source for {row['id']!r}")
        if "code" in row:
            code_primary = _effective_primary(row)
            if code_primary not in files or row["code"] != files[code_primary]:
                raise LineageExportError(f"conflicting source for {row['id']!r}")
        return dict(files)
    if versioned or files not in (None, {}):
        raise LineageExportError(f"unavailable source for {row['id']!r}")
    code = row.get("code")
    if isinstance(code, str):
        primary = _effective_primary(row)
        if isinstance(primary, str) and primary:
            return {primary: code}
    raise LineageExportError(f"unavailable source for {row['id']!r}")


def _check_seed_inventory(seed: dict, files: dict[str, str], manifest_source: dict) -> str | None:
    """Validate both inventories and resolve the primary path for digest checks."""
    primary = _effective_primary(seed)
    for record in (_object(seed.get("metadata")), manifest_source):
        if "files" in record:
            paths = record["files"]
            if (not isinstance(paths, list) or not all(isinstance(path, str) for path in paths)
                    or sorted(paths) != sorted(files)):
                raise LineageExportError(f"conflicting source inventory for {seed['id']!r}")
        if "file_count" in record:
            count = record["file_count"]
            if type(count) is not int or count != len(files):
                raise LineageExportError(f"conflicting source file count for {seed['id']!r}")
        if "primary_file" in record:
            recorded = record["primary_file"]
            if (not isinstance(recorded, str) or recorded not in files
                    or (primary is not None and recorded != primary)):
                raise LineageExportError(f"conflicting primary source file for {seed['id']!r}")
            primary = recorded
    return primary


def _manifest_seed_source(seed: dict, manifest: dict) -> dict:
    metadata = _object(seed.get("metadata"))
    validation = _object(metadata.get("seed_validation"))
    match = _seed_id_parts(seed)
    index = int(match.group(1)) if match else None
    for record in (metadata, validation):
        if "seed_index" not in record:
            continue
        recorded = record["seed_index"]
        if type(recorded) is not int or recorded < 0:
            raise LineageExportError(f"invalid seed index for {seed['id']!r}")
        if index is not None and recorded != index:
            raise LineageExportError(f"conflicting seed index for {seed['id']!r}")
        index = recorded

    problem = _object(manifest.get("problem"))
    if index is None or "seed_sources" not in problem:
        return {}
    sources = problem["seed_sources"]
    if not isinstance(sources, list):
        raise LineageExportError(f"invalid seed sources for {seed['id']!r}")
    if index >= len(sources):
        raise LineageExportError(f"invalid seed index for {seed['id']!r}")
    source = sources[index]
    if not isinstance(source, dict):
        raise LineageExportError(f"invalid seed source for {seed['id']!r}")
    recorded = source.get("seed_index", index)
    if type(recorded) is not int or recorded != index:
        raise LineageExportError(f"conflicting seed index for {seed['id']!r}")
    return source


def _seed_id_parts(seed: dict):
    return re.fullmatch(
        rf"candidate-seed-(0|[1-9][0-9]*)-([0-9a-f]{{{ID_DIGEST_HEX_CHARS}}})",
        seed["id"],
    )


def _seed_workspace_digests(seed: dict, manifest_source: dict) -> list[str]:
    metadata = _object(seed.get("metadata"))
    validation = _object(metadata.get("seed_validation"))
    proposal = _object(metadata.get("proposal_lineage"))
    pins = []
    if "pinned_workspace_sha256" in validation:
        pins.append(validation["pinned_workspace_sha256"])
    if proposal.get("seed_digest") is not None:
        pins.append(proposal["seed_digest"])
    # A seed policy can also record the load-time pin in both source records.
    for source in (metadata, manifest_source):
        if "seed_sha256" in source:
            pins.append(source["seed_sha256"])

    observed = validation.get("observed_workspace_sha256")
    if validation.get("code") == SeedValidationCode.WORKSPACE_MUTATED.value:
        # The pin describes the original seed. Only the observation describes
        # the changed workspace saved after evaluation.
        if observed is None or observed in pins:
            raise LineageExportError(f"conflicting mutated workspace evidence for {seed['id']!r}")
        for pin in pins:
            if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin) or pin != pins[0]:
                raise LineageExportError(f"invalid original workspace pin for {seed['id']!r}")
        match = _seed_id_parts(seed)
        if match and (not pins or not pins[0].startswith(match.group(2))):
            raise LineageExportError(f"conflicting original workspace pin for {seed['id']!r}")
        return [observed]
    if observed is not None:
        pins.append(observed)
    return pins


def _check_workspace(row: dict, files: dict[str, str], manifest: dict) -> None:
    metadata = _object(row.get("metadata"))
    evaluation_metadata = _object(_object(row.get("evaluation")).get("metadata"))
    digests = []
    seed_prefix = None
    if row.get("parent_id") is None:
        source = _manifest_seed_source(row, manifest)
        primary = _check_seed_inventory(row, files, source)
        digests = _seed_workspace_digests(row, source)
        match = _seed_id_parts(row)
        validation = _object(metadata.get("seed_validation"))
        if match and validation.get("code") != SeedValidationCode.WORKSPACE_MUTATED.value:
            seed_prefix = match.group(2)
    else:
        primary = _effective_primary(row)
    for container in (metadata, evaluation_metadata):
        cache = _object(container.get("evaluation_cache"))
        if (cache.get("schema") == "libreevolve.evaluation_cache_record.v1"
                and "workspace_sha256" in cache):
            digests.append(cache["workspace_sha256"])
    # A cache hit can reuse a different workspace. Only check the attempt.
    duplicate = _object(metadata.get(DUPLICATE_WORK_LINEAGE_METADATA_KEY))
    if duplicate.get("schema") == DUPLICATE_WORK_LINEAGE_SCHEMA:
        attempt = _object(duplicate.get("attempt"))
        if "workspace_sha256" in attempt:
            digests.append(attempt["workspace_sha256"])
    if not digests and seed_prefix is None:
        return

    static = row.get("static_files", [])
    if not isinstance(static, list) or not all(isinstance(item, dict) for item in static):
        raise LineageExportError(f"invalid static workspace metadata for {row['id']!r}")
    # Match core.loop._workspace_sha256 without normalizing saved paths or contents.
    payload = {
        "primary_file": primary or "main.py",
        "files": [[path, files[path]] for path in sorted(files)],
        "static_files": static,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    actual = hashlib.sha256(encoded).hexdigest()
    if any(digest != actual for digest in digests) or (seed_prefix and not actual.startswith(seed_prefix)):
        raise LineageExportError(f"conflicting workspace source digest for {row['id']!r}")


def _check_scores(row: dict) -> None:
    evaluation = _object(row.get("evaluation"))
    if "fitness" in row and "fitness" in evaluation:
        if not _same_score(row["fitness"], evaluation["fitness"]):
            raise LineageExportError(f"conflicting fitness for {row['id']!r}")
    metrics = _object(row.get("metrics"))
    evaluated = _object(evaluation.get("metrics"))
    for key in metrics.keys() & evaluated.keys():
        if not _same_score(metrics[key], evaluated[key]):
            raise LineageExportError(f"conflicting metric {key!r} for {row['id']!r}")


def _same_score(a: object, b: object) -> bool:
    # JSON booleans compare equal to 0 and 1 in Python but never produce deltas.
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _numeric(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _delta(a: object, b: object) -> int | float | None:
    for operand in (a, b):
        if not _numeric(operand):
            return None
    if type(a) is int and type(b) is int:
        return b - a
    if type(a) is float and type(b) is float:
        value = b - a
        if math.isfinite(value):
            return round(value, 9)
    # Exact ratios preserve mixed integer precision and avoid float overflow.
    difference = round(Fraction(b) - Fraction(a), 9)
    if difference.denominator == 1:
        return difference.numerator
    try:
        return float(difference)
    except OverflowError as exc:
        raise LineageExportError("fractional delta exceeds floating-point range") from exc


def _metric_deltas(parent: dict, child: dict) -> dict:
    a, b = _object(parent.get("metrics")), _object(child.get("metrics"))
    result = {}
    for key in sorted(a.keys() & b.keys()):
        delta = _delta(a[key], b[key])
        if delta is not None:
            result[key] = delta
    return result


def _diff(path: str, old: str | None, new: str | None) -> str:
    # Only LF ends a diff line. Keep bare CR and other separators in the source.
    lines = difflib.unified_diff(
        StringIO(old or "", newline="\n").readlines(),
        StringIO(new or "", newline="\n").readlines(),
        fromfile="/dev/null" if old is None else "a/" + path,
        tofile="/dev/null" if new is None else "b/" + path,
        lineterm="\n",
    )
    output = []
    for line in lines:
        output.append(line)
        if not line.endswith("\n"):
            output.append("\n\\ No newline at end of file\n")
    # Empty added/deleted files still need an explicit file header.
    if not output and (old is None or new is None):
        output = [f"--- {'/dev/null' if old is None else 'a/' + path}\n",
                  f"+++ {'/dev/null' if new is None else 'b/' + path}\n"]
    return "".join(output)


def _check_parent_evidence(row: dict, parent_row: dict | None) -> None:
    pid = row["id"]
    metadata = _object(row.get("metadata"))
    parent = row.get("parent_id")
    score = parent_row.get("fitness") if parent_row is not None else None
    diagnostics = _object(metadata.get("prompt_diagnostics"))
    snapshot = _object(diagnostics.get("prompt_context_snapshot"))
    if snapshot.get("schema") == PROMPT_CONTEXT_SNAPSHOT_SCHEMA:
        programs = snapshot.get("programs", [])
        if not isinstance(programs, list):
            raise LineageExportError(f"invalid prompt_context_snapshot programs for {pid!r}")
        for entry in programs:
            if not isinstance(entry, dict):
                raise LineageExportError(f"invalid prompt_context_snapshot program for {pid!r}")
            if entry.get("role") != PROGRAM_ROLE_PARENT:
                continue
            if entry.get("program_id", parent) != parent:
                raise LineageExportError(f"conflicting parent in prompt_context_snapshot for {pid!r}")
            recorded = entry.get("fitness")
            if _numeric(recorded):
                # Snapshot entries serialize fitness as a float.
                try:
                    matches = _numeric(score) and float(score) == recorded
                except OverflowError:
                    matches = False
                if not matches:
                    raise LineageExportError(f"conflicting parent fitness in prompt_context_snapshot for {pid!r}")

    for container, field, schema in (
        (diagnostics, "crossover_context", CROSSOVER_PROMPT_CONTEXT_SCHEMA),
        (metadata, CROSSOVER_DECISION_METADATA_KEY, CROSSOVER_DECISION_SCHEMA),
    ):
        evidence = _object(container.get(field))
        if evidence.get("schema") == schema and evidence.get("primary_parent_id", parent) != parent:
            raise LineageExportError(f"conflicting parent in {field} for {pid!r}")

    if parent_row is None:
        return
    baseline = _object(metadata.get("causal_reward_baseline"))
    if (baseline.get("source") == "parent_program" and "score" in baseline
            and not _same_score(baseline["score"], score)):
        raise LineageExportError(f"conflicting parent baseline score for {pid!r}")

    raw = _object(metadata.get("backend_reward")).get("raw_improvement")
    if _numeric(raw):
        # The loop subtracts before reward clipping, penalties or display rounding.
        child_score = row.get("fitness")
        try:
            matches = _numeric(score) and _numeric(child_score) and child_score - score == raw
        except OverflowError:
            matches = False
        if not matches:
            raise LineageExportError(f"conflicting raw_improvement for {pid!r}")


def _check_lineage(row: dict, ancestors: list[str]) -> None:
    pid = row["id"]
    metadata = _object(row.get("metadata"))
    admission = metadata.get("archive_admission")
    if admission is not None and (not isinstance(admission, dict) or admission.get("program_id", pid) != pid):
        raise LineageExportError(f"conflicting archive_admission for {pid!r}")
    stored = metadata.get("proposal_lineage")
    if stored is not None and (not isinstance(stored, dict) or stored.get("program_id") != pid):
        raise LineageExportError(f"ambiguous program id for {pid!r}")
    parent = row.get("parent_id")
    scheme = program_id_scheme(pid)
    if scheme == PROGRAM_ID_SCHEME_SEED and parent is not None:
        raise LineageExportError(f"seed candidate id has a parent: {pid!r}")
    if scheme == PROGRAM_ID_SCHEME_GENERATED:
        if parent is None:
            raise LineageExportError(f"generated candidate id lacks a parent: {pid!r}")
        if pid.split("-", 3)[2] != str(row["generation"]):
            raise LineageExportError(f"conflicting generation in candidate id {pid!r}")

    for field, key in (("proposal_lineage", "parent_id"),
                       ("parent_selection", "selected_program_id"),
                       ("causal_reward_baseline", "parent_id")):
        evidence = metadata.get(field)
        if evidence is None:
            continue
        if not isinstance(evidence, dict) or evidence.get(key, parent) != parent:
            raise LineageExportError(f"conflicting parent in {field} for {pid!r}")

    # Only the attempt belongs to this chain. The original evaluation may
    # have been cached on a different branch or in another run.
    duplicate = _object(metadata.get(DUPLICATE_WORK_LINEAGE_METADATA_KEY))
    if duplicate.get("schema") == DUPLICATE_WORK_LINEAGE_SCHEMA:
        attempt = duplicate.get("attempt", {})
        if not isinstance(attempt, dict):
            raise LineageExportError(f"invalid cache attempt for {pid!r}")
        generation = attempt.get("generation", row["generation"])
        if (attempt.get("program_id", pid) != pid
                or attempt.get("parent_id", parent) != parent
                or attempt.get("lineage", ancestors) != ancestors
                or type(generation) is not int or generation != row["generation"]):
            raise LineageExportError(f"conflicting cache attempt for {pid!r}")

    try:
        lineage = lineage_from_history_record(row)
    except (TypeError, ValueError) as exc:
        raise LineageExportError(f"unreadable lineage for {pid!r}: {exc}") from exc
    if lineage.parent_id != parent or lineage.generation != row["generation"]:
        raise LineageExportError(f"ambiguous parent or generation for {pid!r}")

    # Check raw values separately so parser defaults cannot hide a conflict.
    proposal = _object(stored)
    if "lineage" in row and row["lineage"] != ancestors:
        raise LineageExportError(f"conflicting history lineage for {pid!r}")
    if "ancestor_ids" in proposal and proposal["ancestor_ids"] != ancestors:
        raise LineageExportError(f"conflicting ancestor_ids for {pid!r}")
    root = ancestors[0] if ancestors else pid
    if proposal.get("root_seed_id") not in (None, root):
        raise LineageExportError(f"conflicting root_seed_id for {pid!r}")
    digest = proposal.get("seed_digest")
    pinned = _object(metadata.get("seed_validation")).get("pinned_workspace_sha256")
    if digest is not None and pinned is not None and digest != pinned:
        raise LineageExportError(f"conflicting seed_digest for {pid!r}")
    for evidence in (metadata, proposal):
        kind = evidence.get("candidate_type")
        if kind is not None and (kind == "seed") != (not ancestors):
            raise LineageExportError(f"conflicting seed status for {pid!r}")


def build_export(run_dir: str | Path) -> dict:
    """Read a saved run and return the chronological source-bearing exhibit."""
    root = Path(run_dir)
    try:
        manifest = load_strict_json_object(root / "manifest.json", source="manifest.json")
        rows = list(iter_strict_jsonl_objects(root / "history.jsonl", stream_name="history.jsonl"))
    except (OSError, ValueError) as exc:
        raise LineageExportError(f"unreadable run records: {exc}") from exc
    export = _object(_object(manifest.get("runtime")).get("best_artifact_export"))
    binding = _object(export.get("validator_boundary_binding"))
    winner = binding.get("best_program_id")
    if (export.get("status") != "completed"
            or binding.get("schema") != EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA
            or binding.get("validator_boundary_verified") is not True
            or not isinstance(winner, str) or not winner):
        raise LineageExportError("recorded winner unavailable in completed best-artifact binding")
    indexed = {}
    for row in rows:
        pid = row.get("id")
        if not isinstance(pid, str) or not pid:
            raise LineageExportError("history contains a malformed program id")
        if pid in indexed:
            raise LineageExportError(f"duplicate program id {pid!r}")
        indexed[pid] = row
    chain = []
    seen = set()
    current = winner
    while current is not None:
        if current in seen:
            raise LineageExportError(f"cycle in ancestry at {current!r}")
        if current not in indexed:
            raise LineageExportError(f"missing ancestor {current!r}")
        seen.add(current)
        row = indexed[current]
        parent = row.get("parent_id")
        if parent is not None and (not isinstance(parent, str) or not parent):
            raise LineageExportError(f"malformed parent_id for {current!r}")
        generation = row.get("generation")
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise LineageExportError(f"malformed generation for {current!r}")
        chain.append(row)
        current = parent
    chain.reverse()
    if chain[0].get("generation") != 0:
        raise LineageExportError("ancestry does not reach a generation-0 seed")
    if any(a["generation"] > b["generation"] for a, b in zip(chain, chain[1:])):
        raise LineageExportError("ancestor generation is later than child generation")
    ids = []
    sources = []
    for i, row in enumerate(chain):
        _check_lineage(row, ids)
        _check_parent_evidence(row, chain[i - 1] if i else None)
        ids.append(row["id"])
        files = _sources(row)
        _check_workspace(row, files, manifest)
        _check_scores(row)
        sources.append(files)
    try:
        computed = compute_validator_boundary_binding(root, manifest, rows, winner)
        require_matching_binding(binding, computed)
    except ValidatorBoundaryBindingError as exc:
        raise LineageExportError(f"invalid winner binding: {exc}") from exc
    steps = []
    for i in range(1, len(chain)):
        parent, child = chain[i - 1], chain[i]
        old, new = sources[i - 1], sources[i]
        files = []
        for path in sorted(old.keys() | new.keys()):
            if path in old and path in new and old[path] == new[path]:
                continue
            change = "added" if path not in old else "deleted" if path not in new else "modified"
            files.append({"path": path, "change": change,
                          "diff": _diff(path, old.get(path), new.get(path))})
        evaluation_a = _object(parent.get("evaluation")).get("is_valid")
        evaluation_b = _object(child.get("evaluation")).get("is_valid")
        classification = classify_edit(old, new, ancestors=sources[:i - 1],
                                       parent_valid=evaluation_a if isinstance(evaluation_a, bool) else None,
                                       child_valid=evaluation_b if isinstance(evaluation_b, bool) else None)
        steps.append({"parent_id": parent["id"], "child_id": child["id"],
                      "generation": child.get("generation"),
                      "fitness_delta": _delta(parent.get("fitness"), child.get("fitness")),
                      "metric_deltas": _metric_deltas(parent, child),
                      "classification": classification.to_record(), "files": files})
    return {"schema": SCHEMA, "taxonomy": EDIT_TAXONOMY_VERSION,
            "winner_id": winner, "lineage": ids, "steps": steps}


def render_json(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _fenced(text: str, language: str = "") -> list[str]:
    longest = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence + language, text.removesuffix("\n"), fence, ""]


def render_markdown(report: dict) -> str:
    lines = ["# Private lineage diff chain", "", "Contains source code; keep this exhibit private.", ""]
    lines.extend(_fenced(
        f"Winner: {json.dumps(report['winner_id'])}\n"
        f"Lineage: {json.dumps(report['lineage'])}"
    ))
    for index, step in enumerate(report["steps"], 1):
        lines.extend([f"## Step {index}", ""])
        metadata = "\n".join([
            f"Parent: {json.dumps(step['parent_id'])}",
            f"Child: {json.dumps(step['child_id'])}",
            f"Fitness delta: {json.dumps(step['fitness_delta'])}",
            f"Metric deltas: {json.dumps(step['metric_deltas'], sort_keys=True)}",
            f"Edit label: {step['classification']['edit_class']}",
        ])
        lines.extend(_fenced(metadata))
        for item in step["files"]:
            lines.extend(_fenced(f"File: {json.dumps(item['path'])} ({item['change']})"))
            lines.extend(_fenced(item["diff"], "diff"))
    return "\n".join(lines) + "\n"


def write_export(run_dir: str | Path, out_dir: str | Path) -> None:
    """Write a new private directory only after the whole chain is validated."""
    root, out = Path(run_dir).resolve(), Path(out_dir).resolve()
    if out == root or root in out.parents:
        raise LineageExportError("destination must be outside the run directory")
    if out.exists() or Path(out_dir).is_symlink():
        raise LineageExportError("destination already exists")
    report = build_export(root)
    json_text, markdown = render_json(report), render_markdown(report)
    try:
        out.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise LineageExportError("destination already exists") from exc
    try:
        (out / "lineage_diff.json").write_text(json_text, encoding="utf-8", newline="\n")
        (out / "lineage_diff.md").write_text(markdown, encoding="utf-8", newline="\n")
    except BaseException:
        shutil.rmtree(out)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir")
    parser.add_argument("--out-dir", required=True, help="new private output directory")
    args = parser.parse_args(argv)
    try:
        write_export(args.run_dir, args.out_dir)
    except (LineageExportError, OSError) as exc:
        print(f"lineage export: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
