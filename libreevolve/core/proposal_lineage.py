"""Per-proposal causal lineage: parent, inspirations, model lane and LLM calls.

Every program written to ``history.jsonl`` carries a
``metadata["proposal_lineage"]`` record (schema
``libreevolve.proposal_lineage.v1``). The record is a normalized view of
evidence the loop already captures for each proposal:

- the parent program and the ancestor chain back to an immutable seed;
- the ordered inspiration ids, as sampled, with the role of each;
- the backend, model id, model lane and scheduler strategy of each LLM call;
- the prompt identity (prompt program, rendered-prompt digest and any
  declared template alternative choices);
- the ``llm_calls.jsonl`` record ids and request digests linking the program
  to the calls that produced it.

The record is an optional metadata key, so the frozen
``libreevolve.history.program.v1`` field set is unchanged. Runs saved before
this record existed still load: :func:`lineage_from_history_record` derives
the same view from the underlying metadata fields and marks it
``source="derived"``.

:class:`RunLineage` reads a saved run and checks that every program's lineage
is complete and consistent with ``history.jsonl`` and ``llm_calls.jsonl``.
The checks compare saved records with each other. They do not re-run
providers and are not evidence that remote calls happened as logged.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
import json
from pathlib import Path

from libreevolve.core.jsonl import (
    reject_duplicate_json_object_names,
)
from libreevolve.core.prompt_context_snapshot import (
    PROGRAM_ROLE_INSPIRATION,
    PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
)
from libreevolve.llm.bandit_policies import UNCLASSIFIED_LANE, classify_lane

PROPOSAL_LINEAGE_SCHEMA = "libreevolve.proposal_lineage.v1"
PROPOSAL_LINEAGE_METADATA_KEY = "proposal_lineage"
LINEAGE_SOURCE_RECORDED = "recorded"
LINEAGE_SOURCE_DERIVED = "derived"

CANDIDATE_TYPE_SEED = "seed"
CANDIDATE_TYPE_GENERATED = "generated"

_DEFAULT_INSPIRATION_ROLE = "inspiration"
_MODEL_ID_PATHS: tuple[tuple[str, ...], ...] = (
    ("model",),
    ("backend_metadata", "model"),
    ("provider_profile", "model"),
    ("request_parameters", "model"),
    ("response_model",),
)


class LineageReadError(ValueError):
    """Raised when a run's history or LLM call stream cannot be read."""


@dataclass(frozen=True)
class InspirationRef:
    """One sampled inspiration, in sampled order."""

    program_id: str
    order: int
    role: str
    prompt_visible: bool | None = None

    def to_record(self) -> dict:
        return {
            "program_id": self.program_id,
            "order": self.order,
            "role": self.role,
            "prompt_visible": self.prompt_visible,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> InspirationRef:
        program_id = _required_str(record, "program_id", "inspiration")
        order = record.get("order")
        if isinstance(order, bool) or not isinstance(order, int) or order < 0:
            raise ValueError("inspiration order must be a non-negative integer")
        role = _required_str(record, "role", "inspiration")
        visible = record.get("prompt_visible")
        if visible is not None and not isinstance(visible, bool):
            raise ValueError("inspiration prompt_visible must be boolean or null")
        return cls(program_id=program_id, order=order, role=role, prompt_visible=visible)


@dataclass(frozen=True)
class CallLineage:
    """The model lane of one LLM call that produced the proposal."""

    call_id: str | None
    role: str | None
    backend_idx: int | None
    backend_name: str | None
    model: str | None
    lane: str | None
    scheduler_strategy: str | None
    status: str | None
    request_sha256: str | None

    def to_record(self) -> dict:
        return {
            "call_id": self.call_id,
            "role": self.role,
            "backend_idx": self.backend_idx,
            "backend_name": self.backend_name,
            "model": self.model,
            "lane": self.lane,
            "scheduler_strategy": self.scheduler_strategy,
            "status": self.status,
            "request_sha256": self.request_sha256,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> CallLineage:
        backend_idx = record.get("backend_idx")
        if backend_idx is not None and (
            isinstance(backend_idx, bool) or not isinstance(backend_idx, int)
        ):
            raise ValueError("call backend_idx must be an integer or null")
        return cls(
            call_id=_optional_str(record.get("call_id")),
            role=_optional_str(record.get("role")),
            backend_idx=backend_idx,
            backend_name=_optional_str(record.get("backend_name")),
            model=_optional_str(record.get("model")),
            lane=_optional_str(record.get("lane")),
            scheduler_strategy=_optional_str(record.get("scheduler_strategy")),
            status=_optional_str(record.get("status")),
            request_sha256=_optional_str(record.get("request_sha256")),
        )


@dataclass(frozen=True)
class ProposalLineage:
    """Normalized causal lineage of one program."""

    program_id: str
    candidate_type: str | None
    generation: int
    parent_id: str | None
    ancestor_ids: tuple[str, ...]
    root_seed_id: str | None
    seed_digest: str | None
    parent_selection_strategy: str | None
    inspiration_strategy: str | None
    inspirations: tuple[InspirationRef, ...]
    calls: tuple[CallLineage, ...]
    backend_idx: int | None
    prompt_program_id: str | None
    prompt_sha256: str | None
    template_selection: dict | None
    llm_call_ids: tuple[str, ...]
    source: str = field(default=LINEAGE_SOURCE_RECORDED, compare=False)

    @property
    def inspiration_ids(self) -> tuple[str, ...]:
        return tuple(ref.program_id for ref in self.inspirations)

    @property
    def models(self) -> tuple[str, ...]:
        """Distinct model ids of the calls, in call order."""
        return tuple(dict.fromkeys(c.model for c in self.calls if c.model is not None))

    @property
    def lanes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.lane for c in self.calls if c.lane is not None))

    def to_record(self) -> dict:
        return {
            "schema": PROPOSAL_LINEAGE_SCHEMA,
            "program_id": self.program_id,
            "candidate_type": self.candidate_type,
            "generation": self.generation,
            "parent_id": self.parent_id,
            "ancestor_ids": list(self.ancestor_ids),
            "root_seed_id": self.root_seed_id,
            "seed_digest": self.seed_digest,
            "parent_selection_strategy": self.parent_selection_strategy,
            "inspiration_strategy": self.inspiration_strategy,
            "inspirations": [ref.to_record() for ref in self.inspirations],
            "calls": [call.to_record() for call in self.calls],
            "backend_idx": self.backend_idx,
            "prompt_program_id": self.prompt_program_id,
            "prompt_sha256": self.prompt_sha256,
            "template_selection": (
                None if self.template_selection is None else dict(self.template_selection)
            ),
            "llm_call_ids": list(self.llm_call_ids),
        }

    @classmethod
    def from_record(
        cls, record: Mapping[str, object], *, source: str = LINEAGE_SOURCE_RECORDED
    ) -> ProposalLineage:
        if record.get("schema") != PROPOSAL_LINEAGE_SCHEMA:
            raise ValueError(
                f"proposal lineage schema must be {PROPOSAL_LINEAGE_SCHEMA!r}"
            )
        generation = record.get("generation")
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise ValueError("proposal lineage generation must be a non-negative integer")
        backend_idx = record.get("backend_idx")
        if backend_idx is not None and (
            isinstance(backend_idx, bool) or not isinstance(backend_idx, int)
        ):
            raise ValueError("proposal lineage backend_idx must be an integer or null")
        template_selection = record.get("template_selection")
        if template_selection is not None and not isinstance(template_selection, Mapping):
            raise ValueError("proposal lineage template_selection must be a mapping or null")
        return cls(
            program_id=_required_str(record, "program_id", "proposal lineage"),
            candidate_type=_optional_str(record.get("candidate_type")),
            generation=generation,
            parent_id=_optional_str(record.get("parent_id")),
            ancestor_ids=_str_tuple(record.get("ancestor_ids"), "ancestor_ids"),
            root_seed_id=_optional_str(record.get("root_seed_id")),
            seed_digest=_optional_str(record.get("seed_digest")),
            parent_selection_strategy=_optional_str(record.get("parent_selection_strategy")),
            inspiration_strategy=_optional_str(record.get("inspiration_strategy")),
            inspirations=tuple(
                InspirationRef.from_record(item)
                for item in _mapping_list(record.get("inspirations"), "inspirations")
            ),
            calls=tuple(
                CallLineage.from_record(item)
                for item in _mapping_list(record.get("calls"), "calls")
            ),
            backend_idx=backend_idx,
            prompt_program_id=_optional_str(record.get("prompt_program_id")),
            prompt_sha256=_optional_str(record.get("prompt_sha256")),
            template_selection=(
                None if template_selection is None else dict(template_selection)
            ),
            llm_call_ids=_str_tuple(record.get("llm_call_ids"), "llm_call_ids"),
            source=source,
        )


def build_proposal_lineage(
    *,
    program_id: str,
    generation: int,
    parent_id: str | None,
    lineage: Sequence[str],
    metadata: Mapping[str, object],
) -> dict:
    """Return a ``libreevolve.proposal_lineage.v1`` record from program fields."""
    metadata = metadata if isinstance(metadata, Mapping) else {}
    ancestors = [item for item in lineage if isinstance(item, str)]
    candidate_type = _optional_str(metadata.get("candidate_type"))
    root_seed_id = ancestors[0] if ancestors else (program_id if parent_id is None else None)
    seed_validation = _mapping(metadata.get("seed_validation"))
    prompt_diagnostics = _mapping(metadata.get("prompt_diagnostics"))
    inspiration_selection = _mapping(metadata.get("inspiration_selection"))
    parent_selection = _mapping(metadata.get("parent_selection"))
    calls = [
        _call_lineage(call)
        for call in metadata.get("llm_calls", [])
        if isinstance(call, Mapping)
    ] if isinstance(metadata.get("llm_calls"), list) else []
    backend_idx = metadata.get("backend_idx")
    if isinstance(backend_idx, bool) or not isinstance(backend_idx, int):
        backend_idx = None
    return {
        "schema": PROPOSAL_LINEAGE_SCHEMA,
        "program_id": program_id,
        "candidate_type": candidate_type,
        "generation": generation,
        "parent_id": parent_id,
        "ancestor_ids": ancestors,
        "root_seed_id": root_seed_id,
        "seed_digest": _optional_str(seed_validation.get("pinned_workspace_sha256")),
        "parent_selection_strategy": _optional_str(parent_selection.get("strategy")),
        "inspiration_strategy": _optional_str(inspiration_selection.get("strategy")),
        "inspirations": [
            ref.to_record()
            for ref in _inspiration_refs(inspiration_selection, prompt_diagnostics)
        ],
        "calls": [call.to_record() for call in calls],
        "backend_idx": backend_idx,
        "prompt_program_id": _optional_str(metadata.get("prompt_program_id")),
        "prompt_sha256": _optional_str(prompt_diagnostics.get("prompt_sha256")),
        "template_selection": _template_selection(metadata, prompt_diagnostics),
        "llm_call_ids": [call.call_id for call in calls if call.call_id is not None],
    }


def attach_proposal_lineage(program: object) -> dict:
    """Store the lineage record in ``program.metadata`` and return it.

    The record is rebuilt from the program's current fields every time, so it
    reflects the final ``llm_calls`` the loop attached before logging.
    """
    record = build_proposal_lineage(
        program_id=program.id,
        generation=program.generation,
        parent_id=program.parent_id,
        lineage=list(program.lineage),
        metadata=program.metadata,
    )
    program.metadata[PROPOSAL_LINEAGE_METADATA_KEY] = record
    return record


def lineage_from_history_record(record: Mapping[str, object]) -> ProposalLineage:
    """Return a history row's lineage, deriving it for runs saved without one."""
    program_id = _required_str(record, "id", "history record")
    metadata = _mapping(record.get("metadata"))
    stored = metadata.get(PROPOSAL_LINEAGE_METADATA_KEY)
    if isinstance(stored, Mapping):
        # History owns identity. A nested ID must never redirect a lookup or
        # overwrite a different program. RunLineage.check compares the original.
        parsed = ProposalLineage.from_record(stored, source=LINEAGE_SOURCE_RECORDED)
        if parsed.program_id != program_id:
            return replace(parsed, program_id=program_id)
        return parsed
    generation = record.get("generation", 0)
    lineage = record.get("lineage")
    derived = build_proposal_lineage(
        program_id=program_id,
        generation=generation if isinstance(generation, int) else 0,
        parent_id=_optional_str(record.get("parent_id")),
        lineage=lineage if isinstance(lineage, list) else [],
        metadata=metadata,
    )
    return ProposalLineage.from_record(derived, source=LINEAGE_SOURCE_DERIVED)


@dataclass(frozen=True)
class LineageIssue:
    program_id: str
    code: str
    detail: str

    def to_record(self) -> dict:
        return {"program_id": self.program_id, "code": self.code, "detail": self.detail}


class RunLineage:
    """Query the per-proposal lineage of a saved run."""

    def __init__(
        self,
        history_rows: Sequence[Mapping[str, object]],
        llm_call_rows: Sequence[Mapping[str, object]] = (),
    ) -> None:
        self._rows: dict[str, Mapping[str, object]] = {}
        self._records: dict[str, ProposalLineage] = {}
        for row in history_rows:
            lineage = lineage_from_history_record(row)
            if lineage.program_id in self._records:
                raise LineageReadError(f"duplicate history program ID {lineage.program_id!r}")
            self._rows[lineage.program_id] = row
            self._records[lineage.program_id] = lineage
        self._calls: dict[str, Mapping[str, object]] = {}
        for row in llm_call_rows:
            if row.get("record_type", "call") != "call":
                continue
            call_id = row.get("id")
            if isinstance(call_id, str):
                if call_id in self._calls:
                    raise LineageReadError(f"duplicate LLM call ID {call_id!r}")
                self._calls[call_id] = row

    @classmethod
    def from_run_dir(cls, run_dir: str | Path) -> RunLineage:
        run_path = Path(run_dir)
        history = run_path / "history.jsonl"
        if not history.exists():
            raise LineageReadError(f"No history.jsonl found in {run_dir}")
        calls_path = run_path / "llm_calls.jsonl"
        calls = list(_read_jsonl(calls_path)) if calls_path.exists() else []
        return cls(list(_read_jsonl(history)), calls)

    def __contains__(self, program_id: object) -> bool:
        return program_id in self._records

    def __len__(self) -> int:
        return len(self._records)

    @property
    def program_ids(self) -> tuple[str, ...]:
        return tuple(self._records)

    def get(self, program_id: str) -> ProposalLineage:
        try:
            return self._records[program_id]
        except KeyError:
            raise KeyError(f"program {program_id!r} is not in this run's history") from None

    def records(self) -> Iterator[ProposalLineage]:
        return iter(self._records.values())

    def ancestry(self, program_id: str) -> list[ProposalLineage]:
        """Return the lineage records from the root seed down to ``program_id``."""
        chain = [self.get(program_id)]
        seen = {program_id}
        while chain[-1].parent_id is not None:
            parent_id = chain[-1].parent_id
            if parent_id in seen or parent_id not in self._records:
                break
            seen.add(parent_id)
            chain.append(self._records[parent_id])
        chain.reverse()
        return chain

    def children(self, program_id: str) -> list[str]:
        return [r.program_id for r in self._records.values() if r.parent_id == program_id]

    def inspired(self, program_id: str) -> list[str]:
        """Programs whose sampled inspirations include ``program_id``."""
        return [
            r.program_id for r in self._records.values() if program_id in r.inspiration_ids
        ]

    def call(self, call_id: str) -> Mapping[str, object] | None:
        return self._calls.get(call_id)

    def chain_record(self, program_id: str) -> dict:
        """A JSON-safe ancestry record, root seed first, for reports and exports."""
        return {
            "schema": "libreevolve.proposal_lineage_chain.v1",
            "program_id": program_id,
            "chain": [record.to_record() for record in self.ancestry(program_id)],
        }

    def check(self) -> list[LineageIssue]:
        """Return every completeness or consistency problem found."""
        issues: list[LineageIssue] = []
        for program_id, record in self._records.items():
            issues.extend(self._check_record(program_id, record))
        return issues

    def _check_record(self, program_id: str, record: ProposalLineage) -> list[LineageIssue]:
        issues: list[LineageIssue] = []

        def issue(code: str, detail: str) -> None:
            issues.append(LineageIssue(program_id, code, detail))

        row = self._rows[program_id]
        if record.source == LINEAGE_SOURCE_RECORDED:
            metadata = _mapping(row.get("metadata"))
            stored = _mapping(metadata.get(PROPOSAL_LINEAGE_METADATA_KEY))
            if stored.get("program_id") != program_id:
                issue("program_id_mismatch", "stored lineage ID differs from the history row")
            generation = row.get("generation", 0)
            lineage = row.get("lineage")
            rebuilt = build_proposal_lineage(
                program_id=program_id,
                generation=generation if isinstance(generation, int) else 0,
                parent_id=_optional_str(row.get("parent_id")),
                lineage=lineage if isinstance(lineage, list) else [],
                metadata={
                    k: v
                    for k, v in metadata.items()
                    if k != PROPOSAL_LINEAGE_METADATA_KEY
                },
            )
            if rebuilt != record.to_record():
                issue("record_mismatch", "stored lineage differs from the program's metadata")
        if record.parent_id is None:
            if record.candidate_type not in (None, CANDIDATE_TYPE_SEED):
                issue("missing_parent", "a non-seed program has no parent_id")
            if record.ancestor_ids:
                issue("root_has_ancestors", "a root program lists ancestors")
            return issues
        if record.candidate_type == CANDIDATE_TYPE_SEED:
            issue("seed_has_parent", "a seed program lists a parent")
        parent = self._records.get(record.parent_id)
        if parent is None:
            issue("unknown_parent", f"parent {record.parent_id} is not in history")
        else:
            # A serial proposal may sample an earlier sibling in its own generation.
            if record.generation < parent.generation:
                issue("parent_generation", "parent was generated after the child")
            expected = parent.ancestor_ids + (parent.program_id,)
            if record.ancestor_ids != expected:
                issue("ancestor_mismatch", "ancestor_ids do not extend the parent's chain")
        if not record.ancestor_ids or record.ancestor_ids[-1] != record.parent_id:
            issue("ancestor_tail_mismatch", "the last ancestor is not the parent")
        root = self._records.get(record.root_seed_id or "")
        if root is None:
            issue("unknown_root_seed", f"root {record.root_seed_id} is not in history")
        elif root.parent_id is not None or root.candidate_type not in (None, CANDIDATE_TYPE_SEED):
            issue("root_not_seed", f"root {root.program_id} is not a seed program")
        for ref in record.inspirations:
            if ref.program_id == program_id:
                issue("self_inspiration", "a program lists itself as an inspiration")
            elif ref.program_id not in self._records:
                issue("unknown_inspiration", f"inspiration {ref.program_id} is not in history")
        if [ref.order for ref in record.inspirations] != list(range(len(record.inspirations))):
            issue("inspiration_order", "inspiration order is not 0..n-1")
        if not record.llm_call_ids:
            issue("missing_llm_calls", "a generated program links no LLM call ids")
        if len(set(record.llm_call_ids)) != len(record.llm_call_ids):
            issue("duplicate_llm_call", "LLM call ids repeat")
        for call in record.calls:
            if call.call_id is None:
                issue("call_without_id", "an LLM call record has no id")
                continue
            logged = self._calls.get(call.call_id)
            if logged is None:
                issue("unknown_llm_call", f"call {call.call_id} is not in llm_calls.jsonl")
                continue
            if _call_lineage(logged) != call:
                issue(
                    "llm_call_mismatch",
                    f"call {call.call_id} differs from its llm_calls.jsonl record",
                )
        if record.backend_idx is not None and record.calls:
            producing = [c for c in record.calls if c.role in (None, "mutation")]
            if producing and producing[-1].backend_idx != record.backend_idx:
                issue("backend_mismatch", "backend_idx differs from the producing call")
        return issues


def read_run_lineage(run_dir: str | Path) -> RunLineage:
    """Load the lineage of every program in a saved run."""
    return RunLineage.from_run_dir(run_dir)


def lineage_summary_parts(record: ProposalLineage) -> list[str]:
    """Short ``key=value`` parts for one-line displays such as ``show``."""
    parts: list[str] = []
    if record.inspirations:
        parts.append(
            "inspirations="
            + ",".join(f"{ref.program_id}({ref.role})" for ref in record.inspirations)
        )
    if record.models:
        parts.append("models=" + ",".join(record.models))
    lanes = [lane for lane in record.lanes if lane != UNCLASSIFIED_LANE]
    if lanes:
        parts.append("lanes=" + ",".join(lanes))
    if record.prompt_program_id is not None:
        parts.append(f"prompt_program={record.prompt_program_id}")
    if record.llm_call_ids:
        parts.append("llm_calls=" + ",".join(record.llm_call_ids))
    return parts


def _call_lineage(call: Mapping[str, object]) -> CallLineage:
    backend_idx = call.get("backend_idx")
    if isinstance(backend_idx, bool) or not isinstance(backend_idx, int):
        backend_idx = None
    backend_metadata = _mapping(call.get("backend_metadata"))
    lane = classify_lane(backend_metadata) if backend_metadata else None
    scheduler = _mapping(call.get("scheduler_policy"))
    strategy = _optional_str(call.get("strategy")) or _optional_str(scheduler.get("strategy"))
    return CallLineage(
        call_id=_optional_str(call.get("id")),
        role=_optional_str(call.get("role")),
        backend_idx=backend_idx,
        backend_name=_optional_str(call.get("backend_name")),
        model=_model_id(call),
        lane=lane,
        scheduler_strategy=strategy,
        status=_optional_str(call.get("status")),
        request_sha256=_optional_str(call.get("prompt_sha256")),
    )


def _model_id(call: Mapping[str, object]) -> str | None:
    for path in _MODEL_ID_PATHS:
        value: object = call
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, str) and value:
            return value
    return None


def _inspiration_refs(
    selection: Mapping[str, object], prompt_diagnostics: Mapping[str, object]
) -> list[InspirationRef]:
    selected = selection.get("selected_program_ids")
    if not isinstance(selected, list):
        return []
    provenance = _mapping(prompt_diagnostics.get("inspiration_provenance"))
    roles: dict[str, str] = {}
    visible: set[str] | None = None
    role_rows = provenance.get("selected_inspiration_roles")
    if isinstance(role_rows, list):
        visible = set()
        for row in role_rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("program_id"), str):
                continue
            visible.add(row["program_id"])
            if isinstance(row.get("role"), str):
                roles[row["program_id"]] = row["role"]
    else:
        diversity = _mapping(selection.get("metric_diversity"))
        visible_ids = diversity.get("visible_program_ids")
        if isinstance(visible_ids, list):
            visible = {item for item in visible_ids if isinstance(item, str)}
    # Sampler roles predate template selection and section packing. A render
    # snapshot can exclude a sampled inspiration, or omit it due to truncation.
    snapshot = _mapping(prompt_diagnostics.get("prompt_context_snapshot"))
    rendered: dict[str, bool] = {}
    if prompt_diagnostics.get("truncated"):
        visible = None
    if snapshot.get("schema") == PROMPT_CONTEXT_SNAPSHOT_SCHEMA:
        visible = None
        programs = snapshot.get("programs")
        if isinstance(programs, list):
            for entry in programs:
                if not isinstance(entry, Mapping) or entry.get("role") != PROGRAM_ROLE_INSPIRATION:
                    continue
                pid, included = entry.get("program_id"), entry.get("included")
                if isinstance(pid, str) and isinstance(included, bool) and not prompt_diagnostics.get("truncated"):
                    rendered[pid] = included or rendered.get(pid, False)
    strategy = _optional_str(selection.get("strategy"))
    default_role = f"{_DEFAULT_INSPIRATION_ROLE}:{strategy}" if strategy else _DEFAULT_INSPIRATION_ROLE
    refs: list[InspirationRef] = []
    for program_id in selected:
        if not isinstance(program_id, str):
            continue
        refs.append(
            InspirationRef(
                program_id=program_id,
                order=len(refs),
                role=roles.get(program_id, default_role),
                prompt_visible=rendered.get(program_id) if visible is None else program_id in visible,
            )
        )
    return refs


def _template_selection(
    metadata: Mapping[str, object], prompt_diagnostics: Mapping[str, object]
) -> dict | None:
    """Prompt template identity and declared alternative choices, when recorded."""
    selection: dict[str, object] = {}
    for source in (prompt_diagnostics, metadata):
        for key in ("prompt_alternative_selection", "stochastic_formatting"):
            value = source.get(key)
            if isinstance(value, Mapping) and key not in selection:
                selection[key] = json.loads(json.dumps(value, sort_keys=True))
    policy = _mapping(prompt_diagnostics.get("prompt_context_policy"))
    variant = policy.get("mutation_instruction_variant")
    if isinstance(variant, str):
        selection["mutation_instruction_variant"] = variant
    if isinstance(policy.get("sha256"), str):
        selection["prompt_context_policy_sha256"] = policy["sha256"]
    return selection or None


def _read_jsonl(path: Path) -> Iterator[dict]:
    try:
        with path.open("rb") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=reject_duplicate_json_object_names,
                    )
                except (ValueError, RecursionError):
                    raise LineageReadError(
                        f"cannot decode {path.name}:{line_number}"
                    ) from None
                if not isinstance(row, dict):
                    raise LineageReadError(f"{path.name}:{line_number} is not a JSON object")
                yield row
    except OSError as exc:
        raise LineageReadError(f"cannot read {path.name}: {exc}") from exc


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _mapping_list(value: object, name: str) -> list[Mapping[str, object]]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise ValueError(f"proposal lineage {name} must be a list of mappings")
    return value


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _required_str(record: Mapping[str, object], key: str, label: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} {key} must be a non-empty string")
    return value


def _str_tuple(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"proposal lineage {name} must be a list of strings")
    return tuple(value)
