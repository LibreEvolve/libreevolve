"""Audit of the 54 AlphaEvolve Appendix A matrix multiplication targets.

``appendix_a/appendix_a_matrix_outcomes.json`` records, for every ``<m,n,p>``
target in Table 3 of Novikov et al., "AlphaEvolve: A coding agent for
scientific and algorithmic discovery" (arXiv:2506.13131v1, Appendix A):

* the field (real, or complex where the paper says the decomposition uses
  complex-valued multiplications) and the characteristic (always 0 here);
* the previously best known rank and the rank AlphaEvolve reports, with
  citations to the paper's bibliography;
* LibreEvolve's status for the AlphaEvolve rank:

  ``certified``
      A committed witness file of rank at most the AlphaEvolve rank, over a
      subfield of the target field, passes exact verification.
  ``claimed_only``
      LibreEvolve exactly verified only a weaker (higher-rank) witness for the
      shape. The AlphaEvolve rank rests on the paper's claim alone.
  ``not_attempted``
      No witness for the shape is in the repository and no LibreEvolve search
      has targeted it. Both ranks rest on the cited publications.

:func:`check_audit` is the lint. It fails closed and never raises on bad data:
it checks the document's structure, that all 54 shapes appear exactly once,
that the recorded comparisons agree with the ranks and with the caption's
38/14/2 split, and that every witness file named by the audit exists inside
the audit directory, matches its pinned SHA-256 and passes
:func:`~libreevolve.problems.benchmarks.tensor_rank_witness.verify_witness_record`
in exact arithmetic. Status is never inferred from the paper: a certified
entry with a missing, tampered or failing witness is an error, and so is an
uncertified entry whose committed witness would already certify it.

Honesty boundary: a certified entry is an upper bound reproduced from a
classical published construction (see
:mod:`~libreevolve.problems.benchmarks.appendix_a_constructions`), not a
lower-bound proof and not a LibreEvolve discovery. None of AlphaEvolve's 14
improvements is reproduced here. This module performs no search and makes no
network or model calls.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Mapping, Sequence

from libreevolve.problems.benchmarks.tensor_rank_witness import verify_witness_record

AUDIT_SCHEMA = "libreevolve.appendix_a_matrix_audit"
AUDIT_VERSION = 1
AUDIT_DIR = Path(__file__).resolve().parent / "appendix_a"
AUDIT_PATH = AUDIT_DIR / "appendix_a_matrix_outcomes.json"
STATUSES = ("certified", "claimed_only", "not_attempted")
COMPARISONS = ("matches", "improves", "behind")
TARGET_FIELDS = ("R", "C")

# Independent copy of the target list, so a dropped or duplicated row in the
# data file is caught rather than silently accepted.
EXPECTED_SHAPES: tuple[tuple[int, int, int], ...] = (
    tuple((2, 2, p) for p in range(2, 17))
    + tuple((2, 3, p) for p in range(3, 11))
    + ((2, 4, 4), (2, 4, 5), (2, 4, 6), (2, 4, 7), (2, 4, 8), (2, 5, 5), (2, 5, 6))
    + tuple((3, 3, p) for p in range(3, 9))
    + ((3, 4, 4), (3, 4, 5), (3, 4, 6), (3, 4, 7), (3, 4, 8))
    + ((3, 5, 5), (3, 5, 6), (3, 5, 7))
    + tuple((4, 4, p) for p in range(4, 10))
    + ((4, 5, 5), (4, 5, 6), (5, 5, 5), (6, 6, 6))
)
EXPECTED_TARGET_COUNT = 54
# The caption: 38 matches, 14 improvements, 2 cases behind the state of the art.
EXPECTED_COMPARISON_COUNTS = {"matches": 38, "improves": 14, "behind": 2}
# The caption names these as using complex-valued multiplications.
COMPLEX_SHAPES = frozenset({(3, 4, 7), (4, 4, 4), (4, 4, 8)})
# Witness fields whose elements lie in each target field (F2 never qualifies).
_SUBFIELDS = {"R": ("Z", "Q", "R"), "C": ("Z", "Q", "R", "C")}

_TOP_KEYS = {
    "schema", "version", "source", "notice", "verifier", "references", "witnesses", "targets"
}
_TARGET_KEYS = {"shape", "field", "characteristic", "best_known", "alphaevolve", "libreevolve"}
_OPTIONAL_TARGET_KEYS = {"notes"}
_WITNESS_REF_KEYS = {"path", "sha256", "field", "rank"}
_SHA_RE = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class AuditReport:
    """Result of :func:`check_audit`."""

    valid: bool
    issues: tuple[str, ...]
    status_counts: Mapping[str, int]
    comparison_counts: Mapping[str, int]


def pin(data: bytes) -> str:
    """Return ``sha256:<hex>`` of LF-normalized bytes (stable across checkouts)."""

    return "sha256:" + hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def load_audit(path: Path = AUDIT_PATH) -> Any:
    """Parse the audit JSON; raises on unreadable or non-JSON input."""

    return json.loads(path.read_text(encoding="utf-8"))


def _is_int(value: object, minimum: int = 1) -> bool:
    return type(value) is int and value >= minimum


def _shape(value: object) -> tuple[int, int, int] | None:
    if isinstance(value, list) and len(value) == 3 and all(_is_int(x) for x in value):
        return (value[0], value[1], value[2])
    return None


class _Checker:
    def __init__(self, data: Any, root: Path) -> None:
        self.data = data
        self.root = root
        self.issues: list[str] = []
        self._verified: dict[str, tuple[bool, tuple[int, int, int] | None, str | None, int | None]] = {}
        self.referenced: set[str] = set()

    def fail(self, message: str) -> None:
        self.issues.append(message)

    # -- witness files ---------------------------------------------------

    def _resolve(self, raw: object, where: str) -> Path | None:
        if not isinstance(raw, str) or not raw:
            self.fail(f"{where}: witness path must be a non-empty string")
            return None
        posix = PurePosixPath(raw)
        if posix.is_absolute() or "\\" in raw or ".." in posix.parts:
            self.fail(f"{where}: witness path {raw!r} must be relative to the audit directory")
            return None
        path = self.root.joinpath(*posix.parts)
        if not path.is_file():
            self.fail(f"{where}: witness file {raw!r} does not exist")
            return None
        return path

    def _verify_file(self, path: Path) -> tuple[bool, tuple[int, int, int] | None, str | None, int | None]:
        key = str(path)
        if key not in self._verified:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.fail(f"{path.name}: unreadable witness ({exc.__class__.__name__})")
                self._verified[key] = (False, None, None, None)
            else:
                result = verify_witness_record(record)
                if not result.valid:
                    self.fail(f"{path.name}: exact verification failed: {'; '.join(result.issues)}")
                self._verified[key] = (result.valid, result.shape, result.field, result.claimed_rank)
        return self._verified[key]

    def witness_ref(
        self, ref: object, where: str, shape: tuple[int, int, int], field: str
    ) -> int | None:
        """Check one witness reference; return its rank when it fully passes."""

        if not isinstance(ref, Mapping) or set(ref) != _WITNESS_REF_KEYS:
            self.fail(f"{where}: witness reference must have keys {sorted(_WITNESS_REF_KEYS)}")
            return None
        path = self._resolve(ref["path"], where)
        if path is None:
            return None
        self.referenced.add(str(ref["path"]))
        sha = ref["sha256"]
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            self.fail(f"{where}: sha256 must be 'sha256:' and 64 lowercase hex digits")
            return None
        if pin(path.read_bytes()) != sha:
            self.fail(f"{where}: witness {ref['path']} does not match its pinned sha256")
            return None
        ok, w_shape, w_field, w_rank = self._verify_file(path)
        if not ok:
            self.fail(f"{where}: witness {ref['path']} does not pass exact verification")
            return None
        if w_shape != shape:
            self.fail(f"{where}: witness shape {w_shape} differs from target {shape}")
            return None
        if ref["field"] != w_field:
            self.fail(f"{where}: recorded field {ref['field']!r} differs from witness field {w_field!r}")
            return None
        if w_field not in _SUBFIELDS[field]:
            self.fail(f"{where}: witness field {w_field} does not certify a result over {field}")
            return None
        if ref["rank"] != w_rank:
            self.fail(f"{where}: recorded rank {ref['rank']!r} differs from witness rank {w_rank}")
            return None
        return w_rank

    # -- document --------------------------------------------------------

    def run(self) -> tuple[dict[str, int], dict[str, int]]:
        statuses = {s: 0 for s in STATUSES}
        comparisons = {c: 0 for c in COMPARISONS}
        data = self.data
        if not isinstance(data, Mapping):
            self.fail("audit must be a JSON object")
            return statuses, comparisons
        if data.get("schema") != AUDIT_SCHEMA or data.get("version") != AUDIT_VERSION:
            self.fail(f"audit schema must be {AUDIT_SCHEMA!r} version {AUDIT_VERSION}")
        if set(data) != _TOP_KEYS:
            self.fail(f"audit keys must be exactly {sorted(_TOP_KEYS)}")
        source = data.get("source")
        if not isinstance(source, Mapping) or source.get("arxiv") != "2506.13131v1":
            self.fail("source must name arXiv 2506.13131v1")
        references = data.get("references")
        if not isinstance(references, Mapping) or not references:
            self.fail("references must be a non-empty object")
            references = {}
        for key, ref in references.items():
            if not isinstance(ref, Mapping) or not isinstance(ref.get("citation"), str) or not _is_int(
                ref.get("paper_ref")
            ):
                self.fail(f"reference {key!r} needs a citation string and a paper_ref number")
        registry = data.get("witnesses")
        if not isinstance(registry, Mapping):
            self.fail("witnesses must be an object mapping paths to provenance")
            registry = {}
        for path, entry in registry.items():
            if not isinstance(entry, Mapping) or not isinstance(entry.get("provenance"), str):
                self.fail(f"witness registry entry {path!r} needs a provenance string")
                continue
            for cited in entry.get("references", []):
                if cited not in references:
                    self.fail(f"witness registry entry {path!r} cites unknown reference {cited!r}")

        targets = data.get("targets")
        if not isinstance(targets, list):
            self.fail("targets must be a list")
            return statuses, comparisons
        if len(targets) != EXPECTED_TARGET_COUNT:
            self.fail(f"expected {EXPECTED_TARGET_COUNT} targets, found {len(targets)}")
        seen: dict[tuple[int, int, int], int] = {}
        for index, target in enumerate(targets):
            self._target(index, target, seen, references, statuses, comparisons)
        expected = set(EXPECTED_SHAPES)
        for shape in sorted(expected - set(seen)):
            self.fail(f"missing target {shape}")
        for shape in sorted(set(seen) - expected):
            self.fail(f"unexpected target {shape}")
        if comparisons != EXPECTED_COMPARISON_COUNTS:
            self.fail(
                f"comparison counts {comparisons} differ from the caption's {EXPECTED_COMPARISON_COUNTS}"
            )
        for path in sorted(set(registry) - self.referenced):
            self.fail(f"witness registry entry {path!r} is not used by any target")
        for path in sorted(self.referenced - set(registry)):
            self.fail(f"witness {path!r} has no registry entry with provenance")
        witness_dir = self.root / "witnesses"
        if witness_dir.is_dir():
            for file in sorted(witness_dir.glob("*.json")):
                if f"witnesses/{file.name}" not in self.referenced:
                    self.fail(f"witness file witnesses/{file.name} is not referenced by the audit")
        return statuses, comparisons

    def _target(
        self,
        index: int,
        target: object,
        seen: dict[tuple[int, int, int], int],
        references: Mapping[str, Any],
        statuses: dict[str, int],
        comparisons: dict[str, int],
    ) -> None:
        where = f"targets[{index}]"
        if not isinstance(target, Mapping):
            self.fail(f"{where}: must be an object")
            return
        keys = set(target)
        if not _TARGET_KEYS <= keys or keys - _TARGET_KEYS - _OPTIONAL_TARGET_KEYS:
            self.fail(f"{where}: keys must be {sorted(_TARGET_KEYS)} plus optional notes")
            return
        shape = _shape(target["shape"])
        if shape is None:
            self.fail(f"{where}: shape must be three positive integers")
            return
        where = f"target <{shape[0]},{shape[1]},{shape[2]}>"
        if shape in seen:
            self.fail(f"{where}: duplicate of targets[{seen[shape]}]")
            return
        seen[shape] = index
        if list(shape) != sorted(shape):
            self.fail(f"{where}: shape must be sorted m <= n <= p as in the paper")
        field = target["field"]
        if field not in TARGET_FIELDS:
            self.fail(f"{where}: field must be one of {TARGET_FIELDS}")
            return
        if (field == "C") != (shape in COMPLEX_SHAPES):
            self.fail(f"{where}: field {field} disagrees with the caption's complex-valued shapes")
        if target["characteristic"] != 0:
            self.fail(f"{where}: characteristic must be 0 for every Table 3 target")
        if "notes" in target and not (
            isinstance(target["notes"], list) and all(isinstance(n, str) and n for n in target["notes"])
        ):
            self.fail(f"{where}: notes must be a list of non-empty strings")

        best, alpha = target["best_known"], target["alphaevolve"]
        if not isinstance(best, Mapping) or not _is_int(best.get("rank")):
            self.fail(f"{where}: best_known.rank must be a positive integer")
            return
        cited = best.get("references")
        if not isinstance(cited, list) or not cited:
            self.fail(f"{where}: best_known.references must be a non-empty list")
        else:
            for key in cited:
                if key not in references:
                    self.fail(f"{where}: unknown reference {key!r}")
        if not isinstance(alpha, Mapping) or not _is_int(alpha.get("rank")):
            self.fail(f"{where}: alphaevolve.rank must be a positive integer")
            return
        b_rank, a_rank = best["rank"], alpha["rank"]
        naive = shape[0] * shape[1] * shape[2]
        if b_rank > naive or a_rank > naive:
            self.fail(f"{where}: a rank exceeds the schoolbook rank {naive}")
        actual = "matches" if a_rank == b_rank else ("improves" if a_rank < b_rank else "behind")
        if alpha.get("comparison") != actual:
            self.fail(f"{where}: comparison {alpha.get('comparison')!r} should be {actual!r}")
        comparisons[actual] += 1
        if not isinstance(alpha.get("reported_coefficients"), str):
            self.fail(f"{where}: alphaevolve.reported_coefficients must be a string")

        life = target["libreevolve"]
        if not isinstance(life, Mapping) or set(life) != {"status", "witness", "weaker_witnesses", "note"}:
            self.fail(f"{where}: libreevolve must have status, witness, weaker_witnesses and note")
            return
        status = life["status"]
        if status not in STATUSES:
            self.fail(f"{where}: status must be one of {STATUSES}")
            return
        statuses[status] += 1
        if not isinstance(life["note"], str) or not life["note"].strip():
            self.fail(f"{where}: note must explain the status")
        weaker = life["weaker_witnesses"]
        if not isinstance(weaker, list):
            self.fail(f"{where}: weaker_witnesses must be a list")
            weaker = []

        if status == "certified":
            if life["witness"] is None:
                self.fail(f"{where}: certified without a witness")
            else:
                rank = self.witness_ref(life["witness"], where, shape, field)
                if rank is not None and rank > a_rank:
                    self.fail(f"{where}: certified witness rank {rank} exceeds AlphaEvolve rank {a_rank}")
        elif life["witness"] is not None:
            self.fail(f"{where}: {status} entry must not name a certifying witness")
        if status == "claimed_only" and not weaker:
            self.fail(f"{where}: claimed_only needs at least one weaker verified witness")
        if status == "not_attempted" and weaker:
            self.fail(f"{where}: not_attempted must not list witnesses")
        for position, ref in enumerate(weaker):
            rank = self.witness_ref(ref, f"{where} weaker_witnesses[{position}]", shape, field)
            if rank is not None and rank <= a_rank:
                self.fail(
                    f"{where}: weaker witness of rank {rank} already reaches AlphaEvolve rank "
                    f"{a_rank}; the entry should be certified"
                )


def check_audit(data: Any = None, root: Path = AUDIT_DIR) -> AuditReport:
    """Lint an audit document (default: the committed one); never raises."""

    if data is None:
        try:
            data = load_audit(root / AUDIT_PATH.name)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return AuditReport(False, (f"cannot load audit: {exc.__class__.__name__}",), {}, {})
    checker = _Checker(data, root)
    try:
        statuses, comparisons = checker.run()
    except Exception as exc:  # fail closed on any unexpected structure
        checker.fail(f"audit check aborted: {exc.__class__.__name__}: {exc}")
        statuses, comparisons = {}, {}
    return AuditReport(not checker.issues, tuple(checker.issues), statuses, comparisons)


def summary_lines(data: Any) -> list[str]:
    """One line per target: shape, field, ranks and LibreEvolve status."""

    lines = []
    for target in data["targets"]:
        m, n, p = target["shape"]
        lines.append(
            f"<{m},{n},{p}> {target['field']} best={target['best_known']['rank']} "
            f"alphaevolve={target['alphaevolve']['rank']} ({target['alphaevolve']['comparison']}) "
            f"libreevolve={target['libreevolve']['status']}"
        )
    return lines


def main(argv: Sequence[str] | None = None, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description="Lint the Appendix A matrix audit.")
    parser.add_argument("--table", action="store_true", help="print one line per target")
    args = parser.parse_args(argv)
    report = check_audit()
    if args.table and report.valid:
        for line in summary_lines(load_audit()):
            out(line)
    for issue in report.issues:
        out(f"error: {issue}")
    out(f"status counts: {dict(report.status_counts)}")
    out(f"comparison counts: {dict(report.comparison_counts)}")
    return 0 if report.valid else 1


__all__ = [
    "AUDIT_PATH",
    "AUDIT_SCHEMA",
    "AUDIT_VERSION",
    "COMPLEX_SHAPES",
    "EXPECTED_COMPARISON_COUNTS",
    "EXPECTED_SHAPES",
    "EXPECTED_TARGET_COUNT",
    "STATUSES",
    "AuditReport",
    "check_audit",
    "load_audit",
    "pin",
    "summary_lines",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
