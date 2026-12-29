"""Bounded on-disk retention for per-candidate workspace copies.

A run that sets ``retain_candidate_workspaces`` keeps a materialized copy of
every logged candidate under ``RUN/candidate_workspaces/<program_id>/``. That
store is the only thing this module ever deletes. ``history.jsonl``, the other
JSONL streams, ``best.py`` and ``best_workspace/`` are never touched, and every
logged candidate keeps its full record (files included) in ``history.jsonl``,
so a pruned copy can always be rebuilt with
:func:`rebuild_candidate_workspace_from_history`.

Garbage collection is mark-then-sweep with a journal:

1. **Mark.** Compute the retained set for the policy, then append a ``mark``
   record naming every victim to ``candidate_workspaces/.gc_journal.jsonl``
   and fsync it. Nothing is renamed before the mark is durable.
2. **Sweep.** Rename each victim to a ``.trash-`` sibling (atomic), delete the
   trash trees, then append a ``commit`` record.

A crash between the two leaves an uncommitted mark. The next collection
recovers it first, against the *current* roots: a victim that has since
become reachable is renamed back, every other victim is deleted, and a
``commit`` with ``recovered: true`` closes the transaction.
Trash without a matching validated mark is kept and reported as refused.

The retained set never excludes live archive elites, Pareto frontier members,
the best program, explicitly pinned (replay or audit) ids or programs an
admission ledger references. Store entries that are not indexed by
``history.jsonl`` and anything that is or contains a link are kept and
reported, never deleted. Links are never followed.

Collection must not run concurrently with :func:`store_candidate_workspace`
on the same run; :class:`~libreevolve.core.database.ProgramDatabase` orders
both on its owner thread.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from uuid import uuid4

from libreevolve.core.candidate import (
    materialized_tree_digests,
    tree_sha256_from_digests,
    workspace_file_digests,
)
from libreevolve.core.jsonl import (
    StrictJsonlError,
    iter_strict_jsonl_objects,
    reject_duplicate_json_object_names,
)
from libreevolve.core.path_utils import is_path_link
from libreevolve.population.program import Program, validate_program_identity


WORKSPACE_RETENTION_POLICIES: tuple[str, ...] = (
    "all",
    "elites_and_ancestors",
    "elites_only",
)
CANDIDATE_WORKSPACE_STORE = "candidate_workspaces"
GC_JOURNAL_NAME = ".gc_journal.jsonl"
ENTRY_FILE_NAME = "entry.json"
ENTRY_TREE_NAME = "tree"
CANDIDATE_WORKSPACE_ENTRY_SCHEMA = "libreevolve.candidate_workspace_entry.v1"
WORKSPACE_GC_JOURNAL_SCHEMA = "libreevolve.workspace_gc_journal_record.v1"
WORKSPACE_GC_REPORT_SCHEMA = "libreevolve.workspace_gc_report.v1"
_STAGING_PREFIX = ".staging-"
_TRASH_PREFIX = ".trash-"


class WorkspaceRetentionError(RuntimeError):
    """The store or its inputs are unsafe; nothing further was deleted."""


@dataclass(frozen=True)
class RetentionRoots:
    """Program ids a collection must keep, independent of policy.

    ``elite_ids`` are live archive elites, Pareto frontier members and the
    best program. ``pinned_ids`` are replay or audit inputs (sampling
    decisions, admission ledger programs, caller pins).
    """

    elite_ids: frozenset[str] = frozenset()
    pinned_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for label, ids in (("elite_ids", self.elite_ids), ("pinned_ids", self.pinned_ids)):
            if not isinstance(ids, frozenset):
                raise ValueError(f"{label} must be a frozenset")
            for program_id in ids:
                validate_program_identity(program_id)


@dataclass(frozen=True)
class WorkspaceGcReport:
    policy: str
    dry_run: bool
    retained_ids: tuple[str, ...]
    deleted_ids: tuple[str, ...]
    unindexed_ids: tuple[str, ...]
    refused: tuple[dict[str, str], ...]
    removed_staging: tuple[str, ...]
    reclaimed_bytes: int
    recovered: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    gc_id: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": WORKSPACE_GC_REPORT_SCHEMA,
            "gc_id": self.gc_id,
            "policy": self.policy,
            "dry_run": self.dry_run,
            "retained_ids": list(self.retained_ids),
            "deleted_ids": list(self.deleted_ids),
            "unindexed_ids": list(self.unindexed_ids),
            "refused": [dict(item) for item in self.refused],
            "removed_staging": list(self.removed_staging),
            "reclaimed_bytes": self.reclaimed_bytes,
            "recovered": [dict(item) for item in self.recovered],
        }


def validate_workspace_retention_policy(value: object) -> str:
    if value not in WORKSPACE_RETENTION_POLICIES:
        raise ValueError(
            "workspace_retention_policy must be one of "
            f"{list(WORKSPACE_RETENTION_POLICIES)}"
        )
    return str(value)


def candidate_workspace_store(run_dir: Path) -> Path:
    return Path(run_dir) / CANDIDATE_WORKSPACE_STORE


# --------------------------------------------------------------------- store


def store_candidate_workspace(run_dir: Path, program: Program) -> dict[str, Any]:
    """Materialize ``program``'s workspace into the store and return its entry.

    The copy is staged in a sibling directory, verified byte for byte against
    the workspace digests and then renamed into place, so a crash never leaves
    a partial entry under the program id. Storing the same tree again is a
    no-op; a different tree under an existing id is refused.
    """

    if not isinstance(program, Program):
        raise ValueError("program must be a Program")
    validate_program_identity(program.id, program.parent_id, program.lineage)
    store = _store_root(run_dir, create=True)
    workspace = program.workspace()
    digests = workspace_file_digests(workspace)
    tree_sha256 = tree_sha256_from_digests(digests)
    entry = {
        "schema": CANDIDATE_WORKSPACE_ENTRY_SCHEMA,
        "program_id": program.id,
        "parent_id": program.parent_id,
        "lineage": list(program.lineage),
        "primary_file": program.primary_file,
        "tree_sha256": tree_sha256,
        "file_digests": digests,
    }
    final = store / program.id
    if final.exists() or is_path_link(final):
        existing = load_candidate_workspace_entry(run_dir, program.id)
        if existing["tree_sha256"] != tree_sha256:
            raise WorkspaceRetentionError(
                f"candidate workspace {program.id!r} already stored with a different tree"
            )
        return existing
    staging = Path(tempfile.mkdtemp(prefix=f"{_STAGING_PREFIX}{program.id}-", dir=store))
    try:
        workspace.materialize(staging / ENTRY_TREE_NAME)
        written = materialized_tree_digests(staging / ENTRY_TREE_NAME)
        if written != digests:
            raise WorkspaceRetentionError(
                f"candidate workspace {program.id!r} did not materialize byte for byte"
            )
        _write_json_durable(staging / ENTRY_FILE_NAME, entry)
        os.replace(staging, final)
    except BaseException:
        remove_tree_refusing_links(staging, missing_ok=True)
        raise
    _fsync_directory(store)
    return entry


def load_candidate_workspace_entry(run_dir: Path, program_id: str) -> dict[str, Any]:
    """Return a stored entry after re-verifying every file digest on disk."""

    validate_program_identity(program_id)
    store = _store_root(run_dir, create=False)
    if store is None:
        raise FileNotFoundError(f"no candidate workspace store for {program_id!r}")
    entry_dir = store / program_id
    if is_path_link(entry_dir):
        raise WorkspaceRetentionError(f"candidate workspace {program_id!r} is a link")
    entry_path = entry_dir / ENTRY_FILE_NAME
    if is_path_link(entry_path):
        raise WorkspaceRetentionError(f"candidate workspace {program_id!r} entry is a link")
    try:
        entry = json.loads(entry_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise WorkspaceRetentionError(
            f"candidate workspace {program_id!r} entry is unreadable: {exc.__class__.__name__}"
        ) from exc
    if (
        not isinstance(entry, dict)
        or entry.get("schema") != CANDIDATE_WORKSPACE_ENTRY_SCHEMA
        or entry.get("program_id") != program_id
        or not isinstance(entry.get("file_digests"), dict)
    ):
        raise WorkspaceRetentionError(f"candidate workspace {program_id!r} entry is malformed")
    try:
        on_disk = materialized_tree_digests(entry_dir / ENTRY_TREE_NAME)
    except Exception as exc:  # CandidateMaterializationError, OSError
        raise WorkspaceRetentionError(
            f"candidate workspace {program_id!r} tree is unreadable: {exc}"
        ) from exc
    if on_disk != entry["file_digests"] or tree_sha256_from_digests(on_disk) != entry.get(
        "tree_sha256"
    ):
        raise WorkspaceRetentionError(
            f"candidate workspace {program_id!r} does not match its recorded digests"
        )
    return entry


def stored_candidate_workspace_ids(run_dir: Path) -> list[str]:
    """Program ids with a store entry (no digest verification)."""

    store = _store_root(run_dir, create=False)
    if store is None:
        return []
    return sorted(
        child.name
        for child in store.iterdir()
        if not child.name.startswith(".") and _is_program_id(child.name)
    )


def rebuild_candidate_workspace_from_history(
    run_dir: Path, program_id: str, destination: Path
) -> Path:
    """Materialize ``program_id`` from its ``history.jsonl`` record.

    Pruning only removes the store copy, so this rebuild is how a pruned
    candidate stays fully inspectable.
    """

    from libreevolve.core.database import _program_from_history_record

    validate_program_identity(program_id)
    history = Path(run_dir) / "history.jsonl"
    if is_path_link(history):
        raise WorkspaceRetentionError("history.jsonl is a link")
    for index, record in enumerate(
        iter_strict_jsonl_objects(history, stream_name="history")
    ):
        if record.get("id") == program_id:
            program = _program_from_history_record(record, line_label=str(index + 1))
            program.workspace().materialize(Path(destination))
            return Path(destination)
    raise KeyError(f"program {program_id!r} is not in history.jsonl")


# ------------------------------------------------------------------- roots


def history_lineage_index(run_dir: Path) -> dict[str, tuple[str, ...]]:
    """Map each ``history.jsonl`` program id to its ancestor ids.

    Ancestors are the record's ``parent_id`` followed by its ``lineage``.
    An unreadable or linked history raises: reachability must not be guessed.
    """

    history = Path(run_dir) / "history.jsonl"
    if is_path_link(history):
        raise WorkspaceRetentionError("history.jsonl is a link")
    if not history.exists():
        return {}
    index: dict[str, tuple[str, ...]] = {}
    try:
        for record in iter_strict_jsonl_objects(history, stream_name="history"):
            program_id = record.get("id")
            parent_id = record.get("parent_id")
            lineage = record.get("lineage") or []
            validate_program_identity(program_id, parent_id, list(lineage))
            ancestors = ([parent_id] if parent_id is not None else []) + list(lineage)
            index[program_id] = tuple(dict.fromkeys(ancestors))
    except (StrictJsonlError, ValueError, TypeError) as exc:
        raise WorkspaceRetentionError(f"history.jsonl is unreadable: {exc}") from exc
    return index


def admission_ledger_program_ids(ledger_path: Path) -> frozenset[str]:
    """Program ids (and their ancestors) referenced by an admission ledger.

    A missing, linked or malformed ledger raises instead of being treated as
    referencing nothing.
    """

    ledger_path = Path(ledger_path)
    if is_path_link(ledger_path):
        raise WorkspaceRetentionError("admission ledger is a link")
    if not ledger_path.is_file():
        raise WorkspaceRetentionError("admission ledger does not exist")
    ids: set[str] = set()
    try:
        for record in iter_strict_jsonl_objects(ledger_path, stream_name="admission ledger"):
            program = record.get("program")
            if not isinstance(program, Mapping):
                raise ValueError("ledger record has no program object")
            program_id = program.get("id")
            parent_id = program.get("parent_id")
            lineage = program.get("lineage") or []
            validate_program_identity(program_id, parent_id, list(lineage))
            ids.add(program_id)
    except (StrictJsonlError, ValueError, TypeError) as exc:
        raise WorkspaceRetentionError(f"admission ledger is unreadable: {exc}") from exc
    return frozenset(ids)


def compute_retained_ids(
    policy: str,
    roots: RetentionRoots,
    lineage_index: Mapping[str, Iterable[str]],
    candidate_ids: Iterable[str],
) -> frozenset[str]:
    """Return the subset of ``candidate_ids`` the policy must keep."""

    policy = validate_workspace_retention_policy(policy)
    candidates = frozenset(candidate_ids)
    if policy == "all":
        return candidates
    keep = set(roots.elite_ids) | set(roots.pinned_ids)
    if policy == "elites_and_ancestors":
        frontier = list(keep)
        while frontier:
            current = frontier.pop()
            for ancestor in lineage_index.get(current, ()):
                if ancestor not in keep:
                    keep.add(ancestor)
                    frontier.append(ancestor)
    return frozenset(keep & candidates)


# ---------------------------------------------------------------------- gc


def collect_workspace_garbage(
    run_dir: Path,
    *,
    policy: str,
    roots: RetentionRoots,
    ledger_paths: Iterable[Path] = (),
    dry_run: bool = False,
) -> WorkspaceGcReport:
    """Prune store entries the policy does not retain; see the module docs."""

    policy = validate_workspace_retention_policy(policy)
    if not isinstance(roots, RetentionRoots):
        raise ValueError("roots must be RetentionRoots")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")
    store = _store_root(run_dir, create=False)
    if store is None:
        return WorkspaceGcReport(policy, dry_run, (), (), (), (), (), 0)

    pinned = set(roots.pinned_ids)
    for ledger_path in ledger_paths:
        pinned |= admission_ledger_program_ids(Path(ledger_path))
    roots = RetentionRoots(elite_ids=roots.elite_ids, pinned_ids=frozenset(pinned))
    lineage_index = history_lineage_index(run_dir)

    journal = store / GC_JOURNAL_NAME
    pending, marked_trash = _journal_transactions(journal)
    plan = _plan(store, policy, roots, lineage_index, pending, marked_trash)
    if dry_run:
        return WorkspaceGcReport(
            policy=policy,
            dry_run=True,
            retained_ids=plan.retained_ids,
            deleted_ids=tuple(plan.victims),
            unindexed_ids=tuple(plan.unindexed),
            refused=tuple(plan.refused),
            removed_staging=tuple(plan.removable_staging),
            reclaimed_bytes=plan.reclaimable,
            recovered=tuple(
                {"gc_id": tx["gc_id"], "pending_victims": sorted(tx["victims"])}
                for tx in pending
            ),
        )

    recovered = [
        _recover_transaction(store, journal, tx, plan.retained) for tx in pending
    ]
    if pending:
        plan = _plan(store, policy, roots, lineage_index, [], marked_trash)
    refused = list(plan.refused)
    victims = list(plan.victims)
    indexed = plan.indexed
    unindexed = plan.unindexed
    removable_staging = plan.removable_staging
    reclaimed = 0
    for name in removable_staging:
        reclaimed += _tree_size_refusing_links(store / name) or 0
        remove_tree_refusing_links(store / name, missing_ok=True)

    gc_id = uuid4().hex
    deleted: list[str] = []
    if victims:
        _append_journal(
            journal,
            {
                "op": "mark",
                "gc_id": gc_id,
                "policy": policy,
                "victims": sorted(victims),
                "roots_sha256": _roots_sha256(roots),
            },
        )
        for program_id in victims:
            os.replace(store / program_id, store / _trash_name(gc_id, program_id))
        _fsync_directory(store)
        for program_id in victims:
            trash = store / _trash_name(gc_id, program_id)
            size = _tree_size_refusing_links(trash)
            if size is None:  # a link appeared after marking: keep it, restore name
                os.replace(trash, store / program_id)
                refused.append({"entry": program_id, "reason": "contains_link"})
                continue
            remove_tree_refusing_links(trash, missing_ok=False)
            reclaimed += size
            deleted.append(program_id)
        _fsync_directory(store)
        _append_journal(
            journal,
            {
                "op": "commit",
                "gc_id": gc_id,
                "deleted": sorted(deleted),
                "restored": sorted(set(victims) - set(deleted)),
                "recovered": False,
            },
        )
    final_retained = tuple(
        sorted((set(indexed) - set(deleted)) | set(unindexed))
    )
    return WorkspaceGcReport(
        policy=policy,
        dry_run=False,
        retained_ids=final_retained,
        deleted_ids=tuple(sorted(deleted)),
        unindexed_ids=tuple(unindexed),
        refused=tuple(refused),
        removed_staging=tuple(removable_staging),
        reclaimed_bytes=reclaimed,
        recovered=tuple(recovered),
        gc_id=gc_id if victims else None,
    )


@dataclass(frozen=True)
class _GcPlan:
    indexed: list[str]
    unindexed: list[str]
    victims: list[str]
    retained: frozenset[str]
    retained_ids: tuple[str, ...]
    refused: list[dict[str, str]]
    removable_staging: list[str]
    reclaimable: int


def _require_removable_trash(trash: Path) -> None:
    if (
        is_path_link(trash)
        or not trash.is_dir()
        or _tree_size_refusing_links(trash) is None
    ):
        raise WorkspaceRetentionError("cannot safely remove transaction trash")


def _plan(
    store: Path,
    policy: str,
    roots: RetentionRoots,
    lineage_index: Mapping[str, Iterable[str]],
    pending: list[dict[str, Any]],
    marked_trash: set[str],
) -> _GcPlan:
    refused: list[dict[str, str]] = []
    candidates: list[str] = []
    staging: list[str] = []
    recovered_trash: list[str] = []
    unmatched_victims: set[str] = set()
    pending_trash = {
        _trash_name(tx["gc_id"], victim) for tx in pending for victim in tx["victims"]
    }
    for child in sorted(store.iterdir(), key=lambda p: p.name):
        name = child.name
        if name == GC_JOURNAL_NAME:
            if is_path_link(child):
                raise WorkspaceRetentionError("workspace GC journal is a link")
            continue
        # Journal validation checks trash names regardless of entry type. A new
        # mark for one of these victims would make interrupted recovery fail.
        if name.startswith(_TRASH_PREFIX) and name not in marked_trash:
            _, separator, victim = name.removeprefix(_TRASH_PREFIX).partition("-")
            if separator:
                unmatched_victims.add(victim)
        if is_path_link(child):
            refused.append({"entry": name, "reason": "link"})
            continue
        if name.startswith(_STAGING_PREFIX) and child.is_dir():
            staging.append(name)
        elif name.startswith(_TRASH_PREFIX) and child.is_dir():
            if name not in marked_trash:
                refused.append({"entry": name, "reason": "unmatched_trash"})
            elif name not in pending_trash:
                recovered_trash.append(name)
        elif _is_program_id(name) and child.is_dir():
            candidates.append(name)
        else:
            refused.append({"entry": name, "reason": "unrecognized"})

    indexed = [pid for pid in candidates if pid in lineage_index]
    unindexed = [pid for pid in candidates if pid not in lineage_index]
    pending_victims = _pending_victims(pending)
    retained = compute_retained_ids(
        policy, roots, lineage_index, set(indexed) | pending_victims
    ) | frozenset(pid for pid in pending_victims if pid not in lineage_index)
    # A file or link blocking restoration cannot stand in for a kept
    # workspace. Refuse before recovery writes a conflicting commit.
    for tx in pending:
        for victim in tx["victims"]:
            trash = store / _trash_name(tx["gc_id"], victim)
            if not (is_path_link(trash) or trash.exists()):
                continue
            if victim in retained:
                live = store / victim
                if is_path_link(live) or (live.exists() and not live.is_dir()):
                    raise WorkspaceRetentionError("cannot restore retained workspace")
                if not live.exists():
                    if is_path_link(trash) or not trash.is_dir():
                        raise WorkspaceRetentionError("cannot restore retained workspace")
                    continue  # Restore the sole copy instead of deleting trash.
            _require_removable_trash(trash)
    victims: list[str] = []
    reclaimable = 0
    for program_id in indexed:
        if program_id in retained or program_id in unmatched_victims:
            continue
        size = _tree_size_refusing_links(store / program_id)
        if size is None:
            refused.append({"entry": program_id, "reason": "contains_link"})
            continue
        victims.append(program_id)
        reclaimable += size
    removable_staging: list[str] = []
    for name in staging + recovered_trash:
        size = _tree_size_refusing_links(store / name)
        if size is None:
            refused.append({"entry": name, "reason": "contains_link"})
            continue
        removable_staging.append(name)
        reclaimable += size
    return _GcPlan(
        indexed=indexed,
        unindexed=unindexed,
        victims=victims,
        retained=retained,
        retained_ids=tuple(sorted((set(indexed) - set(victims)) | set(unindexed))),
        refused=refused,
        removable_staging=removable_staging,
        reclaimable=reclaimable,
    )


def read_workspace_gc_journal(run_dir: Path) -> list[dict[str, Any]]:
    store = _store_root(run_dir, create=False)
    if store is None:
        return []
    return _read_journal(store / GC_JOURNAL_NAME)


# ----------------------------------------------------------------- helpers


def _store_root(run_dir: Path, *, create: bool) -> Path | None:
    run_dir = Path(run_dir)
    if is_path_link(run_dir):
        raise WorkspaceRetentionError("run directory is a link")
    store = run_dir / CANDIDATE_WORKSPACE_STORE
    if is_path_link(store):
        raise WorkspaceRetentionError("candidate workspace store is a link")
    if store.exists():
        if not store.is_dir():
            raise WorkspaceRetentionError("candidate workspace store is not a directory")
        return store
    if not create:
        return None
    store.mkdir(parents=True, exist_ok=True)
    return store


def _is_program_id(name: str) -> bool:
    try:
        validate_program_identity(name)
    except ValueError:
        return False
    return True


def _trash_name(gc_id: str, program_id: str) -> str:
    return f"{_TRASH_PREFIX}{gc_id}-{program_id}"


def _tree_size_refusing_links(root: Path) -> int | None:
    """Total file bytes under ``root``, or ``None`` if any entry is a link."""

    if is_path_link(root):
        return None
    total = 0
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            if is_path_link(Path(current) / name):
                return None
        for name in filenames:
            total += os.lstat(Path(current) / name).st_size
    return total


def remove_tree_refusing_links(root: Path, *, missing_ok: bool) -> None:
    if not root.exists() and not is_path_link(root):
        if missing_ok:
            return
        raise FileNotFoundError(str(root))
    if _tree_size_refusing_links(root) is None:
        raise WorkspaceRetentionError(f"refusing to delete a tree that contains a link: {root.name}")

    def _retry_writable(func, path, _exc):  # Windows read-only members
        os.chmod(path, 0o700)
        func(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=_retry_writable)
    else:  # pragma: no cover - exercised on Python 3.11 CI
        shutil.rmtree(root, onerror=_retry_writable)


def _write_json_durable(path: Path, value: Mapping[str, Any]) -> None:
    text = json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _roots_sha256(roots: RetentionRoots) -> str:
    payload = json.dumps(
        {"elite_ids": sorted(roots.elite_ids), "pinned_ids": sorted(roots.pinned_ids)},
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _append_journal(journal: Path, record: dict[str, Any]) -> None:
    _repair_torn_journal_tail(journal)
    line = json.dumps(
        {"schema": WORKSPACE_GC_JOURNAL_SCHEMA, **record},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    with open(journal, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_directory(journal.parent)


def _repair_torn_journal_tail(journal: Path) -> None:
    """Drop a final line without a newline: it was never durably appended."""

    if is_path_link(journal):
        raise WorkspaceRetentionError("workspace GC journal is a link")
    if not journal.exists():
        return
    data = journal.read_bytes()
    if not data or data.endswith(b"\n"):
        return
    keep = data.rfind(b"\n") + 1
    with open(journal, "r+b") as handle:
        handle.truncate(keep)
        handle.flush()
        os.fsync(handle.fileno())


def _journal_ids(value: object) -> bool:
    return (
        isinstance(value, list)
        and all(isinstance(item, str) and _is_program_id(item) for item in value)
        and len(value) == len(set(value))
    )


def _read_journal(
    journal: Path, *, for_collection: bool = False
) -> list[dict[str, Any]]:
    if is_path_link(journal):
        raise WorkspaceRetentionError("workspace GC journal is a link")
    if not journal.exists():
        return []
    data = journal.read_bytes()
    # Only LF terminates a record, as in _repair_torn_journal_tail.
    complete, terminator, _ = data.rpartition(b"\n")
    if not terminator:
        return []
    records: list[dict[str, Any]] = []
    marks: dict[str, set[str]] = {}
    active: dict[str, set[str]] = {}

    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    for number, raw in enumerate(complete.split(b"\n"), start=1):
        try:
            record = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=reject_duplicate_json_object_names,
                parse_constant=reject_constant,
            )
            if (
                not isinstance(record, dict)
                or record.get("schema") != WORKSPACE_GC_JOURNAL_SCHEMA
            ):
                raise ValueError("invalid schema")
            gc_id = record.get("gc_id")
            if not isinstance(gc_id, str) or re.fullmatch(r"[0-9a-f]{32}", gc_id) is None:
                raise ValueError("invalid transaction id")
            op = record.get("op")
            if op == "mark":
                victims = record.get("victims")
                policy = record.get("policy")
                digest = record.get("roots_sha256")
                if (
                    not victims
                    or not _journal_ids(victims)
                    or not isinstance(policy, str)
                    or policy == "all"
                    or policy not in WORKSPACE_RETENTION_POLICIES
                    or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                    or gc_id in marks
                ):
                    raise ValueError("invalid mark")
                victim_set = set(victims)
                if any(victim_set & pending for pending in active.values()):
                    raise ValueError("overlapping pending marks")
                marks[gc_id] = victim_set
                active[gc_id] = victim_set
            elif op == "commit":
                deleted = record.get("deleted")
                restored = record.get("restored")
                if (
                    gc_id not in active
                    or not _journal_ids(deleted)
                    or not _journal_ids(restored)
                    or not isinstance(record.get("recovered"), bool)
                ):
                    raise ValueError("invalid commit")
                deleted_set, restored_set = set(deleted), set(restored)
                accounted = deleted_set | restored_set
                marked = active[gc_id]
                # Recovery may find victims already deleted before a crash.
                # Older recovery could list a victim in both outcomes after
                # removing its trash and keeping a linked live tree.
                overlap = deleted_set & restored_set
                if (
                    (overlap and not record["recovered"])
                    or not accounted <= marked
                    or (not record["recovered"] and accounted != marked)
                ):
                    raise ValueError("commit does not match mark")
                for victim in marked:
                    trash = journal.parent / _trash_name(gc_id, victim)
                    if not (is_path_link(trash) or trash.exists()):
                        continue
                    if victim in overlap:
                        raise ValueError("legacy commit conflicts with transaction trash")
                    # Recovery records a retained live copy as restored before
                    # the next plan removes its redundant trash.
                    live = journal.parent / victim
                    if not (
                        record["recovered"]
                        and victim in restored_set
                        and not is_path_link(live)
                        and live.is_dir()
                    ):
                        raise ValueError("commit conflicts with transaction trash")
                del active[gc_id]
            else:
                raise ValueError("invalid operation")
        except (ValueError, TypeError, RecursionError) as exc:
            raise WorkspaceRetentionError(
                f"workspace GC journal line {number} is malformed"
            ) from exc
        records.append(record)
    # Check the reverse direction too. A damaged mark can omit the only
    # copy of a workspace, which would otherwise look like orphan trash.
    pending_ids = set().union(*active.values())
    for child in journal.parent.iterdir():
        if not child.name.startswith(_TRASH_PREFIX):
            continue
        gc_id, separator, victim = child.name.removeprefix(_TRASH_PREFIX).partition("-")
        if not separator:
            continue
        if gc_id not in marks:
            if victim in pending_ids:
                raise WorkspaceRetentionError("unmatched trash for pending victim")
            continue
        if victim not in marks[gc_id]:
            raise WorkspaceRetentionError("transaction trash missing from GC mark")
        if for_collection and gc_id not in active:
            # A recovered commit depends on its live copy until cleanup.
            # Pending recovery runs before cleanup and could remove it early.
            if victim in pending_ids:
                raise WorkspaceRetentionError("pending mark conflicts with recovered trash")
            _require_removable_trash(child)
    return records


def _journal_transactions(journal: Path) -> tuple[list[dict[str, Any]], set[str]]:
    pending: dict[str, dict[str, Any]] = {}
    marked_trash: set[str] = set()
    for record in _read_journal(journal, for_collection=True):
        gc_id = record["gc_id"]
        if record["op"] == "mark":
            victims = list(record["victims"])
            pending[gc_id] = {"gc_id": gc_id, "victims": victims}
            marked_trash.update(_trash_name(gc_id, victim) for victim in victims)
        else:
            del pending[gc_id]
    return list(pending.values()), marked_trash


def _pending_victims(pending: list[dict[str, Any]]) -> set[str]:
    return {victim for tx in pending for victim in tx["victims"]}


def _recover_transaction(
    store: Path, journal: Path, tx: dict[str, Any], retained: frozenset[str]
) -> dict[str, Any]:
    deleted: list[str] = []
    restored: list[str] = []
    kept: list[str] = []
    for program_id in tx["victims"]:
        live = store / program_id
        trash = store / _trash_name(tx["gc_id"], program_id)
        trash_exists = trash.exists() or is_path_link(trash)
        if program_id in retained:
            if trash_exists and not live.exists() and not is_path_link(live):
                os.replace(trash, live)
                restored.append(program_id)
            else:
                kept.append(program_id)
            continue
        if trash_exists:
            remove_tree_refusing_links(trash, missing_ok=False)
        if is_path_link(live):
            kept.append(program_id)
            continue
        if live.exists() and not is_path_link(live):
            if _tree_size_refusing_links(live) is None:
                kept.append(program_id)
                continue
            remove_tree_refusing_links(live, missing_ok=False)
            deleted.append(program_id)
        elif trash_exists:
            deleted.append(program_id)
    _fsync_directory(store)
    _append_journal(
        journal,
        {
            "op": "commit",
            "gc_id": tx["gc_id"],
            "deleted": sorted(deleted),
            "restored": sorted(restored + kept),
            "recovered": True,
        },
    )
    return {
        "gc_id": tx["gc_id"],
        "deleted": sorted(deleted),
        "restored": sorted(restored),
        "kept": sorted(kept),
    }
