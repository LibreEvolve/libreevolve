from __future__ import annotations
import math, random
import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from libreevolve.core.config import Config, ISLAND_MIGRATION_TOPOLOGIES
from libreevolve.core.seed_policy import pinned_seed_island
from libreevolve.population.map_elites import MAPElites, _selection_key
from libreevolve.population.cvt_elites import CVTArchive, DescriptorSpace
from libreevolve.population.program import (
    Program,
    validate_program_identity,
    validate_program_metrics,
)
from libreevolve.population.sampling import (
    VISIT_BALANCED_STRATEGY,
    VisitBalancedPlan,
    VisitBalancedPolicy,
    plan_visit_balanced_parent,
    validate_exclude_ids,
    validate_sample_count,
)

ISLAND_STATE_RESUME_STATUS_LEGACY_CURSOR_ONLY = (
    "snapshot_persisted_cursor_restore_available_full_archive_restore_not_implemented"
)
ISLAND_STATE_RESUME_STATUS_RESTORE_SUPPORTED = (
    "snapshot_persisted_cursor_and_full_archive_restore_supported"
)
ISLAND_STATE_ACCEPTED_RESUME_STATUSES = {
    ISLAND_STATE_RESUME_STATUS_LEGACY_CURSOR_ONLY,
    ISLAND_STATE_RESUME_STATUS_RESTORE_SUPPORTED,
}
ISLAND_ARCHIVE_CONTENTS_RESTORE_STATUS = (
    "snapshot_persisted_full_archive_restore_supported"
)
ISLAND_MIGRATION_REPLAY_SCHEMA = "libreevolve.island_migration_replay_policy.v1"
ISLAND_MIGRATION_REPLAY_STATUS = "not_applied_as_restore_engine"
ISLAND_MIGRATION_REPLAY_POLICY = (
    "archive_contents_snapshot_restores_current_placements_without_replaying_migration_events"
)
ISLAND_TOPOLOGY_POLICY_SCHEMA = "libreevolve.island_topology_policy.v1"
ISLAND_TOPOLOGY_STATUS = "configured_synchronous_ring_topology"
ISLAND_TOPOLOGY_POLICY = (
    "config_n_islands_controls_local_synchronous_ring_migration_default_five"
)
# Non-ring configured topologies report these instead; the ring record above
# stays byte-identical for existing runs.
ISLAND_CONFIGURED_TOPOLOGY_STATUS = "configured_synchronous_graph_topology"
ISLAND_CONFIGURED_TOPOLOGY_POLICY = (
    "config_migration_topology_controls_local_synchronous_migration_graph"
)
STAR_HUB_ISLAND = 0
ISLAND_MIGRATION_DECISION_SCHEMA = "libreevolve.island_migration_decision.v1"
ISLAND_MIGRATION_LINEAGE_SCHEMA = "libreevolve.island_migration_lineage.v1"
MIGRATION_TOPOLOGIES = (
    "ring",
    "seeded_random_target",
    "star",
    "hypercube",
    "all_to_all",
)
MIGRATION_SELECTIONS = ("top_elites", "seeded_random_elites")
MIGRATION_DECISION_JOURNAL_LIMIT = 1000


@dataclass(frozen=True)
class MigrationPolicy:
    """Seeded island migration policy.

    ``topology`` picks each source island's targets: ``ring`` sends island
    ``i`` to ``(i + 1) % n``; ``seeded_random_target`` draws one different
    island from the policy RNG; ``star``, ``hypercube`` and ``all_to_all``
    send to every neighbour :func:`migration_targets` lists. ``selection``
    picks the migrants once per source island: ``top_elites`` takes the
    leading elites in archive order; ``seeded_random_elites`` draws them from
    the policy RNG. The policy RNG
    is a run-local ``random.Random(seed)`` owned by the island model and is
    separate from the parent/inspiration sampling RNG.
    """

    topology: str = "ring"
    selection: str = "top_elites"
    seed: int = 0

    def __post_init__(self) -> None:
        if self.topology not in MIGRATION_TOPOLOGIES:
            raise ValueError(
                f"migration topology must be one of {list(MIGRATION_TOPOLOGIES)}"
            )
        if self.selection not in MIGRATION_SELECTIONS:
            raise ValueError(
                f"migration selection must be one of {list(MIGRATION_SELECTIONS)}"
            )
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError("migration policy seed must be an integer")

    @property
    def name(self) -> str:
        return f"{self.topology}+{self.selection}"

    @property
    def uses_rng(self) -> bool:
        return (
            self.topology == "seeded_random_target"
            or self.selection != "top_elites"
        )

    def to_record(self) -> dict:
        return {
            "name": self.name,
            "topology": self.topology,
            "selection": self.selection,
            "seed": self.seed,
        }

    @classmethod
    def from_record(cls, record: object) -> "MigrationPolicy":
        if not isinstance(record, Mapping):
            raise ValueError("migration policy record must be an object")
        policy = cls(
            topology=record.get("topology"),  # type: ignore[arg-type]
            selection=record.get("selection"),  # type: ignore[arg-type]
            seed=record.get("seed"),  # type: ignore[arg-type]
        )
        if record.get("name") != policy.name:
            raise ValueError("migration policy record name does not match its fields")
        return policy


class IslandModel:
    """Configurable independent MAP-Elites archives with graph migration.

    Inspired by island population models; this is a synchronous local archive
    rotation and migration policy. ``config.migration_topology`` picks the
    migration graph (``ring`` by default, or ``star``, ``hypercube`` and
    ``all_to_all``); see :func:`migration_targets`.
    """

    def __init__(
        self,
        config: Config,
        perf_bounds: tuple[float, float] = (0.0, 1.0),
        metric_order: list[str] | None = None,
        rng: random.Random | None = None,
        *,
        cvt_descriptor_space: DescriptorSpace | Mapping | None = None,
        cvt_num_centroids: int = 64,
        cvt_samples: int | None = None,
    ):
        self.n_islands = config.n_islands
        self._migration_ratio = config.migration_ratio
        self._topology = getattr(config, "migration_topology", "ring")
        if self._topology not in ISLAND_MIGRATION_TOPOLOGIES:
            raise ValueError(
                "migration topology must be one of "
                f"{list(ISLAND_MIGRATION_TOPOLOGIES)}"
            )
        self._stagnation = MigrationStagnationTracker(
            self.n_islands,
            getattr(config, "migration_stagnation_generations", 0),
        )
        self._metric_order = list(metric_order or [])
        self._rng = rng if rng is not None else random.Random()
        self._sequence = 0
        self._archive_sequences: dict[str, int] = {}
        self._migration_sequence = 0
        self._metric_sample_index = 0
        self._frontier_sample_index = 0
        self._lineage_sample_index = 0
        self._last_sample_metadata: dict = {}
        self._migration_rngs: dict[int, random.Random] = {}
        self._migration_decisions: list[dict] = []
        # ShinkaEvolve-style visit balancing: offspring produced per parent
        # id. Counting is always on (it is cheap and draws no randomness);
        # the counts reach the state snapshot only once visit-balanced
        # sampling is configured or used, so default snapshots are unchanged.
        self._offspring_counts: dict[str, int] = {}
        self._visit_policy = VisitBalancedPolicy(
            offspring_alpha=config.visit_balanced_offspring_alpha,
            rank_exponent=config.visit_balanced_rank_exponent,
        )
        self._visit_balanced_active = (
            config.parent_selection_strategy == VISIT_BALANCED_STRATEGY
        )
        self._last_visit_balanced_plan: VisitBalancedPlan | None = None
        if cvt_descriptor_space is not None and config.archive_replacement_policy != "scalar":
            raise ValueError("CVT archives require scalar replacement policy")
        self.islands: list[MAPElites | CVTArchive]
        if cvt_descriptor_space is None:
            self.islands = [
                MAPElites(
                    bins=config.map_elites_bins,
                    elite_archive_size=config.elite_archive_size,
                    perf_bounds=perf_bounds,
                    complexity_max_chars=config.map_elites_complexity_max_chars,
                    descriptor_axes=config.map_elites_descriptor_axes,
                    metric_order=self._metric_order,
                    rng=self._rng,
                    archive_replacement_policy=config.archive_replacement_policy,
                    pareto_cell_front_size=config.pareto_cell_front_size,
                    pareto_epsilon=config.pareto_epsilon,
                )
                for _ in range(self.n_islands)
            ]
        else:
            centroid_rng = random.Random(config.seed)
            self.islands = [
                CVTArchive(
                    cvt_descriptor_space,
                    cvt_num_centroids,
                    seed=centroid_rng.randrange(2**63),
                    samples=cvt_samples,
                    rng=self._rng,
                )
                for _ in range(self.n_islands)
            ]
        self._current = 0

    def add(self, program: Program) -> dict:
        validate_program_identity(program.id, program.parent_id, program.lineage)
        _validate_program_generation(program)
        program.metrics = validate_program_metrics(program.metrics)
        self._sequence += 1
        program.metadata = dict(program.metadata)
        program.metadata["archive_sequence"] = self._sequence
        # A seed pinned by ``seed_island_assignment`` metadata goes to its
        # island and leaves the rotation alone, so replay rebuilds it alike.
        pinned_island = pinned_seed_island(program.metadata, self.n_islands)
        island_id = self._current if pinned_island is None else pinned_island
        event = self.islands[island_id].add(program)
        event["island_id"] = island_id
        event["archive_sequence"] = self._sequence
        if event.get("search_state_changed") is True:
            self._archive_sequences[program.id] = self._sequence
            if pinned_island is None:
                self._current = (self._current + 1) % self.n_islands
        return event

    def sample(
        self, strategy: str = "exploit", exclude_ids: set[str] | None = None
    ) -> Program | None:
        """Select one parent with ``strategy``.

        ``exclude_ids`` names retained programs that are not sampling-eligible
        (see :mod:`libreevolve.population.candidate_status`). With no
        exclusions every pool is exactly the retained archive, as before.
        """
        exclude = validate_exclude_ids(exclude_ids, "island exclude_ids")
        self._last_sample_metadata = {"strategy": strategy}
        if strategy == "exploit":
            cands = self.island_best_programs(exclude)
            selected = max(cands, key=_selection_key) if cands else None
            self._record_sample_metadata(strategy, selected)
            return selected
        if strategy == "explore":
            pool = self.explore_pool(exclude)
            selected = self._rng.choice(pool) if pool else None
            self._record_sample_metadata(strategy, selected)
            return selected
        if strategy == "metric":
            entries = _metric_leader_entries(self._retained_programs(exclude), self._metric_order)
            if not entries:
                selected = self.sample("exploit", exclude)
                self._last_sample_metadata = {
                    "strategy": strategy,
                    "fallback_strategy": "exploit",
                    "selected_program_id": selected.id if selected is not None else None,
                    "target_metric": None,
                    "metric_target_count": 0,
                }
                return selected
            target_index = self._metric_sample_index % len(entries)
            self._metric_sample_index += 1
            target_metric, selected = entries[target_index]
            self._last_sample_metadata = {
                "strategy": strategy,
                "selected_program_id": selected.id,
                "target_metric": target_metric,
                "metric_target_index": target_index,
                "metric_target_count": len(entries),
            }
            return selected
        if strategy == "frontier":
            frontier = _frontier_programs(
                self._retained_programs(exclude), self._metric_order
            )
            if not frontier:
                selected = self.sample("exploit", exclude)
                self._last_sample_metadata = {
                    "strategy": strategy,
                    "fallback_strategy": "exploit",
                    "selected_program_id": selected.id if selected is not None else None,
                    "frontier_size": 0,
                    "metric_order": list(self._metric_order),
                }
                return selected
            target_index = self._frontier_sample_index % len(frontier)
            self._frontier_sample_index += 1
            selected = frontier[target_index]
            self._last_sample_metadata = {
                "strategy": strategy,
                "selected_program_id": selected.id,
                "frontier_index": target_index,
                "frontier_size": len(frontier),
                "metric_order": list(self._metric_order),
            }
            return selected
        if strategy == "lineage":
            representatives = _lineage_representatives(self._retained_programs(exclude))
            if not representatives:
                selected = self.sample("exploit", exclude)
                self._last_sample_metadata = {
                    "strategy": strategy,
                    "fallback_strategy": "exploit",
                    "selected_program_id": selected.id if selected is not None else None,
                    "lineage_count": 0,
                }
                return selected
            target_index = self._lineage_sample_index % len(representatives)
            self._lineage_sample_index += 1
            lineage_root_id, selected = representatives[target_index]
            self._last_sample_metadata = {
                "strategy": strategy,
                "selected_program_id": selected.id,
                "lineage_root_id": lineage_root_id,
                "lineage_index": target_index,
                "lineage_count": len(representatives),
            }
            return selected
        if strategy == "novelty":
            pool = self._retained_programs(exclude)
            selected = max(pool, key=_novelty_key) if pool else None
            self._record_sample_metadata(strategy, selected)
            return selected
        if strategy == "recency":
            pool = self._retained_programs(exclude)
            selected = max(pool, key=self._recency_key) if pool else None
            self._record_sample_metadata(strategy, selected)
            return selected
        if strategy == VISIT_BALANCED_STRATEGY:
            self._visit_balanced_active = True
            plan = plan_visit_balanced_parent(
                self._retained_programs(exclude),
                self._offspring_counts,
                self._visit_policy,
                self._rng,
            )
            self._last_visit_balanced_plan = plan
            self._last_sample_metadata = plan.policy_metadata()
            return plan.selected
        raise ValueError(f"Unknown strategy: {strategy!r}")

    @property
    def visit_balanced_policy(self) -> VisitBalancedPolicy:
        return self._visit_policy

    def last_visit_balanced_plan(self) -> VisitBalancedPlan | None:
        return self._last_visit_balanced_plan

    def record_offspring(self, parent_id: str | None) -> None:
        """Count one evaluated (or failed) child of ``parent_id``."""
        if parent_id is None:
            return
        validate_program_identity(parent_id)
        self._offspring_counts[parent_id] = self._offspring_counts.get(parent_id, 0) + 1

    def offspring_counts(self) -> dict[str, int]:
        return dict(sorted(self._offspring_counts.items()))

    def novelty_reference_programs(self) -> list[Program]:
        """The retained island archive the pre-evaluation novelty filter checks."""
        return self._retained_programs()

    def last_sample_metadata(self) -> dict:
        return dict(self._last_sample_metadata)

    def state_snapshot(self) -> dict:
        return {
            "schema": "libreevolve.island_state.v1",
            "resume_status": ISLAND_STATE_RESUME_STATUS_RESTORE_SUPPORTED,
            "cursor_policy": "advance_only_on_search_state_changed",
            "n_islands": self.n_islands,
            "next_island_id": self._current,
            "archive_sequence": self._sequence,
            "migration_sequence": self._migration_sequence,
            "metric_sample_index": self._metric_sample_index,
            "frontier_sample_index": self._frontier_sample_index,
            "lineage_sample_index": self._lineage_sample_index,
            **(
                {"offspring_count_by_program_id": self.offspring_counts()}
                if self._visit_balanced_active
                else {}
            ),
            "topology_policy": island_topology_policy(
                self.n_islands, self._topology
            ),
            "migration_replay": _migration_replay_policy(self._migration_sequence),
            "archive_sequence_by_program_id": dict(
                sorted(self._archive_sequences.items())
            ),
            "islands": [
                    {
                        "island_id": island_id,
                        "occupied_cell_count": len(island.occupied_cells()),
                        "elite_count": len(_migration_programs(island)),
                        "pareto_frontier_count": len(
                            island.pareto_frontier_archive()
                            if isinstance(island, MAPElites) else []
                        ),
                        "metric_cell_archive_count": len(
                            island.metric_cell_archive()
                            if isinstance(island, MAPElites) else []
                        ),
                    }
                    for island_id, island in enumerate(self.islands)
                ],
            "archive_contents": {
                "schema": "libreevolve.island_archive_contents.v1",
                "restore_status": ISLAND_ARCHIVE_CONTENTS_RESTORE_STATUS,
                "islands": [
                    {
                        "island_id": island_id,
                        "archive": island.state_snapshot(),
                    }
                    for island_id, island in enumerate(self.islands)
                ],
            },
        }

    def restore_cursor_state(self, snapshot: dict) -> dict:
        """Restore compact cursor/counter state without archive cell contents."""
        restored = _validate_cursor_state_snapshot(
            snapshot, self.n_islands, self._topology
        )
        self._current = restored["next_island_id"]
        self._sequence = restored["archive_sequence"]
        self._migration_sequence = restored["migration_sequence"]
        self._metric_sample_index = restored["metric_sample_index"]
        self._frontier_sample_index = restored["frontier_sample_index"]
        self._lineage_sample_index = restored["lineage_sample_index"]
        self._archive_sequences = dict(restored["archive_sequence_by_program_id"])
        if "offspring_count_by_program_id" in restored:
            self._offspring_counts = dict(restored["offspring_count_by_program_id"])
            self._visit_balanced_active = True
        topology_policy = dict(restored["topology_policy"])
        migration_replay = dict(restored["migration_replay"])
        self._last_sample_metadata = {}
        return {
            "status": "cursor_state_restored",
            "archive_contents_restored": False,
            "full_archive_restore_required": True,
            "next_island_id": self._current,
            "archive_sequence": self._sequence,
            "migration_sequence": self._migration_sequence,
            "metric_sample_index": self._metric_sample_index,
            "frontier_sample_index": self._frontier_sample_index,
            "lineage_sample_index": self._lineage_sample_index,
            "archive_sequence_by_program_id": dict(
                sorted(self._archive_sequences.items())
            ),
            "topology_policy": topology_policy,
            "migration_replay": migration_replay,
        }

    def restore_archive_state(
        self,
        snapshot: dict,
        programs_by_id: dict[str, Program],
    ) -> dict:
        """Restore cursor/counter state and replayable per-island archive contents."""
        _validate_cursor_state_snapshot(snapshot, self.n_islands, self._topology)
        contents = _validate_archive_contents_snapshot(
            snapshot.get("archive_contents"),
            self.n_islands,
        )
        staged = (
            [copy.copy(island) for island in self.islands]
            if isinstance(self.islands[0], CVTArchive) else self.islands
        )
        restored_islands = []
        for island_record in contents["islands"]:
            island_id = island_record["island_id"]
            restored = staged[island_id].restore_state_snapshot(
                island_record["archive"],
                programs_by_id,
            )
            restored_islands.append({"island_id": island_id, **(restored or {})})
        self.islands = staged
        cursor = self.restore_cursor_state(snapshot)
        self._last_sample_metadata = {}
        return {
            **cursor,
            "status": "archive_state_restored",
            "archive_contents_restored": True,
            "full_archive_restore_required": False,
            "restored_islands": restored_islands,
        }

    def sample_diverse(
        self, k: int, exclude_ids: set[str] | None = None, strategy: str = "mixed"
    ) -> list[Program]:
        k = validate_sample_count(k, "island sample count")
        exclude_ids = validate_exclude_ids(exclude_ids, "island exclude_ids")
        if k <= 0:
            self._record_diverse_sample_metadata(strategy, [], k, exclude_ids)
            return []
        if strategy == "random":
            candidates = self._occupied_programs(exclude_ids)
            if not candidates:
                self._record_diverse_sample_metadata(strategy, [], k, exclude_ids)
                return []
            selected = self._rng.sample(candidates, min(k, len(candidates)))
            self._record_diverse_sample_metadata(strategy, selected, k, exclude_ids)
            return selected
        candidates = self._retained_programs(exclude_ids)
        if not candidates:
            self._record_diverse_sample_metadata(strategy, [], k, exclude_ids)
            return []
        if strategy == "selection":
            selected = sorted(candidates, key=_selection_key, reverse=True)[:k]
            self._record_diverse_sample_metadata(strategy, selected, k, exclude_ids)
            return selected
        if strategy == "metric":
            leader_entries = _metric_leader_entries(candidates, self._metric_order)
            selected = _first_unique(
                [program for _, program in leader_entries]
                + sorted(candidates, key=_selection_key, reverse=True),
                k,
            )
            self._record_diverse_sample_metadata(
                strategy,
                selected,
                k,
                exclude_ids,
                target_metrics=[
                    {"metric": metric, "program_id": program.id}
                    for metric, program in leader_entries
                ],
            )
            return selected
        if strategy == "frontier":
            frontier = _frontier_programs(candidates, self._metric_order)
            if not frontier:
                selected = sorted(candidates, key=_selection_key, reverse=True)[:k]
                self._record_diverse_sample_metadata(
                    strategy,
                    selected,
                    k,
                    exclude_ids,
                    fallback_strategy="selection",
                    frontier_size=0,
                    metric_order=list(self._metric_order),
                )
                return selected
            selected = frontier[:k]
            self._record_diverse_sample_metadata(
                strategy,
                selected,
                k,
                exclude_ids,
                frontier_size=len(frontier),
                metric_order=list(self._metric_order),
            )
            return selected
        if strategy == "lineage":
            representatives = _lineage_representatives(candidates)
            selected = _first_unique(
                [program for _, program in representatives]
                + sorted(candidates, key=_selection_key, reverse=True),
                k,
            )
            self._record_diverse_sample_metadata(
                strategy,
                selected,
                k,
                exclude_ids,
                lineages=[
                    {"lineage_root_id": lineage_root_id, "program_id": program.id}
                    for lineage_root_id, program in representatives
                ],
            )
            return selected
        if strategy == "novelty":
            selected = sorted(candidates, key=_novelty_key, reverse=True)[:k]
            self._record_diverse_sample_metadata(strategy, selected, k, exclude_ids)
            return selected
        if strategy == "recency":
            selected = sorted(candidates, key=self._recency_key, reverse=True)[:k]
            self._record_diverse_sample_metadata(strategy, selected, k, exclude_ids)
            return selected
        if strategy == "mixed":
            random_tail = self._rng.sample(candidates, len(candidates))
            selected = _first_unique(
                _metric_leaders(candidates, self._metric_order)
                + sorted(candidates, key=_novelty_key, reverse=True)
                + sorted(candidates, key=_selection_key, reverse=True)
                + random_tail,
                k,
            )
            self._record_diverse_sample_metadata(strategy, selected, k, exclude_ids)
            return selected
        raise ValueError(f"Unknown inspiration strategy: {strategy!r}")

    def _occupied_programs(
        self, exclude_ids: set[str] | None = None
    ) -> list[Program]:
        exclude_ids = validate_exclude_ids(exclude_ids, "island exclude_ids")
        pool: dict[str, Program] = {}
        for island in self.islands:
            for program in island.occupied_cells():
                if program.id not in exclude_ids:
                    pool.setdefault(program.id, program)
        return list(pool.values())

    def _retained_programs(
        self, exclude_ids: set[str] | None = None
    ) -> list[Program]:
        exclude_ids = validate_exclude_ids(exclude_ids, "island exclude_ids")
        pool: dict[str, Program] = {}
        for island in self.islands:
            for program in _island_retained_programs(island):
                if program.id not in exclude_ids:
                    pool.setdefault(program.id, program)
        return list(pool.values())

    def best(self) -> Program | None:
        cands = [i.best() for i in self.islands if i.best()]
        return max(cands, key=_selection_key) if cands else None

    def island_best_programs(
        self, exclude_ids: set[str] | frozenset[str] | None = None
    ) -> list[Program]:
        """Each island's best sampling-eligible program, in island order.

        Without exclusions this is every island's ``best()``. An island whose
        best program is excluded offers its best remaining retained program.
        """
        exclude = validate_exclude_ids(exclude_ids, "island exclude_ids")
        programs: list[Program] = []
        for island in self.islands:
            best = island.best()
            if best is None:
                continue
            if best.id not in exclude:
                programs.append(best)
                continue
            eligible = [
                program
                for program in _island_retained_programs(island)
                if program.id not in exclude
            ]
            if eligible:
                programs.append(max(eligible, key=_selection_key))
        return programs

    def best_eligible(
        self, exclude_ids: set[str] | frozenset[str] | None = None
    ) -> Program | None:
        cands = self.island_best_programs(exclude_ids)
        return max(cands, key=_selection_key) if cands else None

    def explore_pool(
        self, exclude_ids: set[str] | frozenset[str] | None = None
    ) -> list[Program]:
        """Occupied cells across islands (with repeats), minus exclusions."""
        exclude = validate_exclude_ids(exclude_ids, "island exclude_ids")
        return [
            program
            for island in self.islands
            for program in island.occupied_cells()
            if program.id not in exclude
        ]

    @property
    def topology(self) -> str:
        return self._topology

    def stagnant_islands(self, generation: int) -> list[int]:
        """Observe island bests at ``generation``; return the stagnant islands.

        Always ``[]`` when ``migration_stagnation_generations`` is 0. See
        :class:`MigrationStagnationTracker`.
        """
        return self._stagnation.observe(self.islands, generation)

    def note_migration_round(self, generation: int) -> None:
        """Restart every island's stagnation clock after a migration round."""
        self._stagnation.reset(self.islands, generation)

    def migrate(self) -> list[dict]:
        """Island i copies its top migrants to each configured neighbour.

        With the default ``ring`` topology island i sends to (i + 1) % n,
        exactly as before topologies were configurable; ``star``,
        ``hypercube`` and ``all_to_all`` send the same migrants to every
        target :func:`migration_targets` lists, in ascending target order.
        Only programs already retained in a source island's elite archive can
        migrate, so rejected or invalid candidates never do.

        Snapshot all elite archives first so that migrants added during this
        round are not themselves propagated in the same step (i.e. island 0
        does not indirectly reach island 2 via island 1 in a single call).

        Migration uses canonical candidate ids: target islands receive
        additional placement references to the same Program object, not cloned
        candidates with new ids. A target island that already contains that
        candidate id is skipped.
        """
        if self._migration_ratio <= 0:
            return []
        self._migration_sequence += 1
        snapshots = [_migration_programs(src) for src in self.islands]
        routes = _plan_migration_routes(
            [[program.id for program in elites] for elites in snapshots],
            self._migration_ratio,
            MigrationPolicy(topology=self._topology),
            None,
        )
        return self._apply_migration_routes(snapshots, routes, lineage=None)

    def migrate_with_policy(
        self, policy: MigrationPolicy, generation: int
    ) -> list[dict]:
        """Run one seeded migration round and record it with lineage.

        Behaves like :meth:`migrate` (snapshot first, canonical id references,
        ``already_present`` skips) but routes and migrants come from
        ``policy``. Every placement event, and each placed program's
        ``migration_placements`` metadata, carries the generation, policy and
        an ``island_migration_lineage.v1`` record of the migrant's id, parent,
        lineage, score and source-island descriptors. The round is journaled
        as an ``island_migration_decision.v1`` record (see
        :meth:`migration_decisions`) that :func:`replay_migration_decision`
        re-derives and :meth:`apply_migration_decision` re-applies.
        """
        if not isinstance(policy, MigrationPolicy):
            raise ValueError("migration policy must be a MigrationPolicy")
        generation = _validate_migration_generation(generation)
        if self._migration_ratio <= 0:
            return []
        rng = self._migration_rng(policy.seed)
        state_before = _rng_state_sha256(rng)
        snapshots = [_migration_programs(src) for src in self.islands]
        elite_ids = [[program.id for program in elites] for elites in snapshots]
        draws: list[dict] = []
        routes = _plan_migration_routes(
            elite_ids, self._migration_ratio, policy, rng, draws
        )
        state_after = _rng_state_sha256(rng)
        self._migration_sequence += 1
        decision = {
            "schema": ISLAND_MIGRATION_DECISION_SCHEMA,
            "migration_sequence": self._migration_sequence,
            "generation": generation,
            "policy": policy.to_record(),
            "n_islands": self.n_islands,
            "migration_ratio": self._migration_ratio,
            "source_elite_ids": copy.deepcopy(elite_ids),
            "rng": {
                "seed": policy.seed,
                "state_sha256_before": state_before,
                "state_sha256_after": state_after,
                "consumed": state_before != state_after,
                "draws": draws,
            },
            "routes": copy.deepcopy(routes),
        }
        events = self._apply_migration_routes(
            snapshots,
            routes,
            lineage={"generation": generation, "policy": policy},
        )
        decision["placements"] = [
            {
                "program_id": event["program_id"],
                "source_island": event["source_island"],
                "target_island": event["target_island"],
                "admitted": event["admitted"],
                "reason": event["reason"],
            }
            for event in events
        ]
        self._migration_decisions.append(copy.deepcopy(decision))
        if len(self._migration_decisions) > MIGRATION_DECISION_JOURNAL_LIMIT:
            del self._migration_decisions[
                : len(self._migration_decisions) - MIGRATION_DECISION_JOURNAL_LIMIT
            ]
        return events

    def migration_decisions(self) -> list[dict]:
        """Return copies of the journaled policy migration rounds, oldest first.

        At most ``MIGRATION_DECISION_JOURNAL_LIMIT`` records are kept. The
        journal and policy RNG state are in-memory only; they are not part of
        :meth:`state_snapshot`.
        """
        return copy.deepcopy(self._migration_decisions)

    def apply_migration_decision(self, decision: Mapping[str, object]) -> list[dict]:
        """Re-apply a recorded migration round to an identical archive state.

        The current elite archives must match the decision's
        ``source_elite_ids``; the recorded routes are applied without drawing
        from any RNG, and the resulting placements must match the recorded
        ones. Raises ``ValueError`` on any mismatch, before mutating archives
        when the pre-state differs.
        """
        record = _validate_migration_decision(decision)
        if record["n_islands"] != self.n_islands:
            raise ValueError("migration decision n_islands does not match model")
        snapshots = [_migration_programs(src) for src in self.islands]
        current = [[program.id for program in elites] for elites in snapshots]
        if current != record["source_elite_ids"]:
            raise ValueError(
                "current elite archives do not match the decision's source_elite_ids"
            )
        policy = MigrationPolicy.from_record(record["policy"])
        self._migration_sequence += 1
        events = self._apply_migration_routes(
            snapshots,
            record["routes"],
            lineage={"generation": record["generation"], "policy": policy},
        )
        placements = [
            {
                "program_id": event["program_id"],
                "source_island": event["source_island"],
                "target_island": event["target_island"],
                "admitted": event["admitted"],
                "reason": event["reason"],
            }
            for event in events
        ]
        if placements != record["placements"]:
            raise ValueError("re-applied migration placements do not match the record")
        return events

    def _migration_rng(self, seed: int) -> random.Random:
        rng = self._migration_rngs.get(seed)
        if rng is None:
            rng = random.Random(seed)
            self._migration_rngs[seed] = rng
        return rng

    def _apply_migration_routes(
        self,
        snapshots: list[list[Program]],
        routes: list[dict],
        *,
        lineage: dict | None,
    ) -> list[dict]:
        events: list[dict] = []
        source_records = [
            {p.id: dict(src._program_descriptors.get(p.id, {})) for p in snapshots[i]}
            for i, src in enumerate(self.islands)
        ]
        for route in routes:
            source_id = route["source_island"]
            dst_id = route["target_island"]
            by_id = {program.id: program for program in snapshots[source_id]}
            dst = self.islands[dst_id]
            target_ids = _island_program_ids(dst)
            for program_id in route["migrant_ids"]:
                program = by_id[program_id]
                source_descriptors = source_records[source_id][program.id]
                if program.id in target_ids:
                    skipped = _migration_event(
                        self._migration_sequence,
                        source_id,
                        dst_id,
                        program,
                        admitted=False,
                        reason="already_present",
                    )
                    if lineage is not None:
                        _attach_migration_lineage(
                            skipped, program, lineage, source_descriptors
                        )
                    events.append(skipped)
                    continue
                event = (
                    dst.add(program, descriptors=source_descriptors)
                    if isinstance(dst, CVTArchive) else dst.add(program)
                )
                target_ids.add(program.id)
                if event.get("search_state_changed") is True:
                    self._sequence += 1
                    self._archive_sequences[program.id] = self._sequence
                placement = _migration_event(
                    self._migration_sequence,
                    source_id,
                    dst_id,
                    program,
                    admitted=bool(event.get("search_state_changed")),
                    reason=str(event.get("reason", "unknown")),
                    cell=event.get("cell"),
                    selection_score=event.get("selection_score"),
                )
                if lineage is not None:
                    _attach_migration_lineage(
                        placement, program, lineage, source_descriptors
                    )
                    placement["target_descriptors"] = (
                        dict(event["descriptors"])
                        if isinstance(event.get("descriptors"), dict)
                        else {}
                    )
                _record_migration_placement(program, placement)
                events.append(placement)
        return events

    def _recency_key(self, program: Program) -> tuple:
        return (
            self._archive_sequences.get(program.id, 0),
            program.generation,
            *_selection_key(program),
        )

    def _record_sample_metadata(
        self, strategy: str, selected: Program | None, **extra: object
    ) -> None:
        self._last_sample_metadata = {
            "strategy": strategy,
            "selected_program_id": selected.id if selected is not None else None,
            **extra,
        }

    def _record_diverse_sample_metadata(
        self,
        strategy: str,
        selected: list[Program],
        requested_count: int,
        exclude_ids: set[str],
        **extra: object,
    ) -> None:
        self._last_sample_metadata = {
            "strategy": strategy,
            "sample_kind": "diverse",
            "requested_count": requested_count,
            "selected_count": len(selected),
            "selected_program_ids": [program.id for program in selected],
            "excluded_count": len(exclude_ids),
            **extra,
        }


def _migration_programs(island: MAPElites | CVTArchive) -> list[Program]:
    if isinstance(island, CVTArchive):
        return sorted(island.occupied_cells(), key=_selection_key, reverse=True)
    return island.elite_archive()


def _island_retained_programs(island: MAPElites | CVTArchive) -> list[Program]:
    """Every program one island retains, in the archive's stable order."""
    if isinstance(island, CVTArchive):
        return island.occupied_cells()
    return (
        island.occupied_cells()
        + island.cell_front_archive()
        + island.elite_archive()
        + island.pareto_frontier_archive()
        + island.metric_cell_archive()
    )


def _metric_leaders(
    candidates: list[Program], metric_order: list[str] | None = None
) -> list[Program]:
    return _first_unique(
        [program for _, program in _metric_leader_entries(candidates, metric_order)],
        len(candidates),
    )


def _metric_leader_entries(
    candidates: list[Program], metric_order: list[str] | None = None
) -> list[tuple[str, Program]]:
    declared_names = set(metric_order or [])
    observed_names = {
        name
        for program in candidates
        for name in _normalized_metrics(program, declared_names).keys()
    }
    configured_names = [
        name
        for name in (metric_order or [])
        if name in observed_names
    ]
    names = configured_names + sorted(
        {
            name for name in observed_names if name not in set(configured_names)
        }
    )
    leaders: list[tuple[str, Program]] = []
    for name in names:
        eligible = [
            program
            for program in candidates
            if name in _normalized_metrics(program, declared_names)
        ]
        if eligible:
            leaders.append(
                (
                    name,
                    max(
                        eligible,
                        key=lambda program: (
                            _normalized_metrics(program, declared_names)[name],
                            *_selection_key(program),
                        ),
                    ),
                )
            )
    return leaders


def _lineage_representatives(candidates: list[Program]) -> list[tuple[str, Program]]:
    by_root: dict[str, Program] = {}
    for program in candidates:
        root_id = _lineage_root_id(program)
        current = by_root.get(root_id)
        if current is None or _selection_key(program) > _selection_key(current):
            by_root[root_id] = program
    return sorted(
        by_root.items(),
        key=lambda item: _selection_key(item[1]),
        reverse=True,
    )


def _lineage_root_id(program: Program) -> str:
    if program.lineage:
        return program.lineage[0]
    return program.id


def _frontier_programs(
    candidates: list[Program], metric_order: list[str] | None = None
) -> list[Program]:
    metric_order = [
        name for name in (metric_order or []) if isinstance(name, str) and name
    ]
    if not metric_order:
        return []
    declared_names = set(metric_order)
    records: list[tuple[Program, dict[str, float]]] = []
    for program in candidates:
        metrics = _normalized_metrics(program, declared_names)
        if all(name in metrics for name in metric_order):
            records.append((program, {name: metrics[name] for name in metric_order}))
    frontier = [
        program
        for index, (program, metrics) in enumerate(records)
        if not any(
            other_index != index
            and _frontier_dominates(other_metrics, metrics, metric_order)
            for other_index, (_, other_metrics) in enumerate(records)
        )
    ]
    return sorted(frontier, key=_selection_key, reverse=True)


def _frontier_dominates(
    left: dict[str, float],
    right: dict[str, float],
    metric_order: list[str],
) -> bool:
    return all(left[name] >= right[name] for name in metric_order) and any(
        left[name] > right[name] for name in metric_order
    )


def _normalized_metrics(program: Program, declared_names: set[str] | None = None) -> dict[str, float]:
    raw = program.metadata.get("normalized_metrics")
    if not isinstance(raw, dict):
        return {}
    declared_names = declared_names or set()
    normalized: dict[str, float] = {}
    for name, value in raw.items():
        if not isinstance(name, str):
            continue
        if declared_names and name not in declared_names:
            continue
        if _is_valid_normalized_metric(value):
            normalized[name] = float(value)
    return normalized


def _novelty_key(program: Program) -> tuple[float, float, float]:
    return (_descriptor_value(program, "diversity"), *_selection_key(program))


def _validate_program_generation(program: Program) -> None:
    if (
        isinstance(program.generation, bool)
        or not isinstance(program.generation, int)
        or program.generation < 0
    ):
        raise ValueError("Program generation must be a non-negative integer")


def _descriptor_value(program: Program, name: str) -> float:
    admission = program.metadata.get("archive_admission")
    if not isinstance(admission, dict):
        return 0.0
    descriptors = admission.get("descriptors")
    if not isinstance(descriptors, dict):
        return 0.0
    raw = descriptors.get(name)
    return float(raw) if _is_finite_number(raw) else 0.0


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_valid_normalized_metric(value: object) -> bool:
    return _is_finite_number(value) and 0.0 <= float(value) <= 1.0


def _island_program_ids(island: MAPElites | CVTArchive) -> set[str]:
    if isinstance(island, CVTArchive):
        return {program.id for program in island.occupied_cells()}
    programs = (
        island.occupied_cells()
        + island.cell_front_archive()
        + island.elite_archive()
        + island.metric_cell_archive()
    )
    return {
        program.id
        for program in programs
    }


def _migration_event(
    sequence: int,
    source_island: int,
    target_island: int,
    program: Program,
    *,
    admitted: bool,
    reason: str,
    cell: object = None,
    selection_score: object = None,
) -> dict:
    event = {
        "migration_sequence": sequence,
        "program_id": program.id,
        "canonical_program_id": program.id,
        "source_island": source_island,
        "target_island": target_island,
        "identity_policy": "canonical_id_reference",
        "clone_id": None,
        "admitted": admitted,
        "reason": reason,
        "cell": cell if isinstance(cell, list) else None,
    }
    if _is_finite_number(selection_score):
        event["selection_score"] = float(selection_score)
    else:
        event["selection_score"] = None
    event["objective_vector"] = _migration_objective_vector(program)
    return event


def _migration_objective_vector(program: Program) -> dict | None:
    metadata = program.metadata if isinstance(program.metadata, dict) else {}
    normalized_metrics = metadata.get("normalized_metrics")
    if not isinstance(normalized_metrics, dict):
        return None
    metrics: dict[str, float] = {}
    for name, value in sorted(normalized_metrics.items()):
        if isinstance(name, str) and _is_finite_number(value):
            numeric = float(value)
            if 0.0 <= numeric <= 1.0:
                metrics[name] = numeric
    if not metrics:
        return None
    record: dict[str, object] = {
        "policy": "normalized_declared_metric_vector_v1",
        "normalized_metrics": metrics,
    }
    selection_policy = metadata.get("selection_policy")
    if isinstance(selection_policy, dict):
        record["selection_policy"] = copy.deepcopy(selection_policy)
    return record


def migration_targets(topology: str, n_islands: int, source: int) -> list[int]:
    """Deterministic migration neighbours of ``source``, in ascending order.

    * ``ring``: ``[(source + 1) % n]``.
    * ``star``: island ``STAR_HUB_ISLAND`` (0) sends to every other island and
      every other island sends to the hub.
    * ``all_to_all``: every other island.
    * ``hypercube``: islands whose id differs from ``source`` in exactly one
      bit, over ``(n - 1).bit_length()`` bits. When ``n`` is not a power of
      two the graph is the *incomplete hypercube*: neighbours with an id
      ``>= n`` are dropped. Every island keeps at least one neighbour for
      ``n >= 2`` (island 0 flips bit 0; any other island clears its highest
      set bit), and the graph stays symmetric.

    With one island every topology returns ``[0]``, matching ring's
    historical self-route (which records ``already_present`` skips).
    ``seeded_random_target`` has no fixed neighbours and is rejected here.
    """
    if isinstance(n_islands, bool) or not isinstance(n_islands, int) or n_islands < 1:
        raise ValueError("n_islands must be a positive integer")
    if isinstance(source, bool) or not isinstance(source, int) or not 0 <= source < n_islands:
        raise ValueError("source island is out of range")
    if topology == "ring" or n_islands == 1:
        if topology not in ISLAND_MIGRATION_TOPOLOGIES:
            raise ValueError(f"unknown fixed migration topology {topology!r}")
        return [(source + 1) % n_islands]
    if topology == "star":
        if source == STAR_HUB_ISLAND:
            return [i for i in range(n_islands) if i != STAR_HUB_ISLAND]
        return [STAR_HUB_ISLAND]
    if topology == "all_to_all":
        return [i for i in range(n_islands) if i != source]
    if topology == "hypercube":
        dims = (n_islands - 1).bit_length()
        return sorted(
            neighbour
            for neighbour in (source ^ (1 << bit) for bit in range(dims))
            if neighbour < n_islands
        )
    raise ValueError(f"unknown fixed migration topology {topology!r}")


def _plan_migration_routes(
    elite_ids: list[list[str]],
    ratio: float,
    policy: MigrationPolicy,
    rng: random.Random | None,
    draws: list[dict] | None = None,
) -> list[dict]:
    """Pick each source island's targets and migrants under ``policy``.

    Islands are visited in id order. For ``ring`` and
    ``seeded_random_target`` each non-empty island has one route and its
    target is drawn before its migrants, so the RNG draw order is fixed. For
    the multi-target graphs the migrants are chosen once per source island
    and sent along one route per target, in ascending target order.
    """
    n_islands = len(elite_ids)
    routes: list[dict] = []
    for source, ids in enumerate(elite_ids):
        if not ids:
            continue
        others = [island for island in range(n_islands) if island != source]
        if policy.topology == "seeded_random_target" and others:
            if rng is None:
                raise ValueError("seeded migration policy requires an rng")
            target = rng.choice(others)
            if draws is not None:
                draws.append(
                    {
                        "kind": "target",
                        "source_island": source,
                        "choices": list(others),
                        "result": target,
                    }
                )
            targets = [target]
        elif policy.topology == "seeded_random_target":
            targets = [(source + 1) % n_islands]
        else:
            targets = migration_targets(policy.topology, n_islands, source)
        count = max(1, math.ceil(len(ids) * ratio))
        if policy.selection == "top_elites":
            migrants = list(ids[:count])
        else:
            if rng is None:
                raise ValueError("seeded migration policy requires an rng")
            migrants = rng.sample(list(ids), min(count, len(ids)))
            if draws is not None:
                draws.append(
                    {
                        "kind": "migrants",
                        "source_island": source,
                        "population": list(ids),
                        "result": list(migrants),
                    }
                )
        for target in targets:
            routes.append(
                {
                    "source_island": source,
                    "target_island": target,
                    "migrant_ids": list(migrants),
                }
            )
    return routes


class MigrationStagnationTracker:
    """Stagnation trigger for extra synchronous migration rounds.

    ``observe(islands, generation)`` records, per island, the generation at
    which its best program's selection key last rose. An island is stagnant
    once it has a best program and ``generation - last_improvement >= N``.
    Islands first observed at ``generation`` start their clock there.
    ``reset`` restarts every clock after a migration round, so a stagnant
    island triggers at most one round per ``N`` generations.

    The tracker is in-memory scheduler state. It is not part of
    ``IslandModel.state_snapshot()``: a stagnation-triggered round is an
    ordinary topology round, so ``archive_events.jsonl`` replay re-runs it
    with :meth:`IslandModel.migrate` like any scheduled round, but the
    trigger time itself is not re-derived (rows carry no generation), and a
    resumed run restarts the clocks.
    """

    def __init__(self, n_islands: int, generations: int) -> None:
        if isinstance(generations, bool) or not isinstance(generations, int) or generations < 0:
            raise ValueError(
                "migration_stagnation_generations must be a non-negative integer"
            )
        self.generations = generations
        self._best_keys: list[tuple | None] = [None] * n_islands
        self._since: list[int | None] = [None] * n_islands

    @property
    def enabled(self) -> bool:
        return self.generations > 0

    def observe(self, islands: list[MAPElites], generation: int) -> list[int]:
        generation = _validate_migration_generation(generation)
        if not self.enabled:
            return []
        stagnant: list[int] = []
        for island_id, island in enumerate(islands):
            best = island.best()
            key = _selection_key(best) if best is not None else None
            recorded = self._best_keys[island_id]
            if self._since[island_id] is None or (
                key is not None and (recorded is None or key > recorded)
            ):
                self._best_keys[island_id] = key
                self._since[island_id] = generation
                continue
            since = self._since[island_id]
            if key is not None and generation - since >= self.generations:
                stagnant.append(island_id)
        return stagnant

    def reset(self, islands: list[MAPElites], generation: int) -> None:
        generation = _validate_migration_generation(generation)
        if not self.enabled:
            return
        for island_id, island in enumerate(islands):
            best = island.best()
            self._best_keys[island_id] = (
                _selection_key(best) if best is not None else None
            )
            self._since[island_id] = generation


def replay_migration_decision(
    decision: Mapping[str, object], rng: random.Random
) -> list[dict]:
    """Re-derive a recorded migration round's routes from ``rng``.

    ``rng`` must be in the state recorded as ``state_sha256_before`` (for a
    fresh replay, ``random.Random(policy seed)`` advanced through the earlier
    decisions with the same seed). The routes are planned again from the
    recorded ``source_elite_ids`` and compared with the recorded routes and
    final RNG state; any mismatch raises ``ValueError``. On success ``rng``
    is left in the post-decision state.
    """
    record = _validate_migration_decision(decision)
    rng_record = record["rng"]
    if _rng_state_sha256(rng) != rng_record["state_sha256_before"]:
        raise ValueError("rng state does not match the decision's recorded state")
    policy = MigrationPolicy.from_record(record["policy"])
    if policy.seed != rng_record["seed"]:
        raise ValueError("migration decision rng seed does not match its policy")
    routes = _plan_migration_routes(
        record["source_elite_ids"], record["migration_ratio"], policy, rng
    )
    if routes != record["routes"]:
        raise ValueError(
            f"replayed migration routes {routes!r} do not match the record"
        )
    if _rng_state_sha256(rng) != rng_record["state_sha256_after"]:
        raise ValueError("replayed rng state does not match the recorded final state")
    return copy.deepcopy(routes)


def _validate_migration_decision(decision: object) -> dict:
    if (
        not isinstance(decision, Mapping)
        or decision.get("schema") != ISLAND_MIGRATION_DECISION_SCHEMA
    ):
        raise ValueError("decision must be a recorded island migration decision")
    required = {
        "schema",
        "migration_sequence",
        "generation",
        "policy",
        "n_islands",
        "migration_ratio",
        "source_elite_ids",
        "rng",
        "routes",
        "placements",
    }
    missing = required - set(decision)
    if missing:
        raise ValueError(f"migration decision missing fields: {sorted(missing)}")
    n_islands = decision["n_islands"]
    if isinstance(n_islands, bool) or not isinstance(n_islands, int) or n_islands < 1:
        raise ValueError("migration decision n_islands must be a positive integer")
    _validate_migration_generation(decision["generation"])
    ratio = decision["migration_ratio"]
    if not _is_finite_number(ratio) or not 0.0 < float(ratio) <= 1.0:
        raise ValueError("migration decision migration_ratio must be in (0, 1]")
    elite_ids = decision["source_elite_ids"]
    if (
        not isinstance(elite_ids, list)
        or len(elite_ids) != n_islands
        or not all(
            isinstance(ids, list) and all(isinstance(i, str) for i in ids)
            for ids in elite_ids
        )
    ):
        raise ValueError(
            "migration decision source_elite_ids must list program ids per island"
        )
    rng_record = decision["rng"]
    if not isinstance(rng_record, Mapping) or not {
        "seed",
        "state_sha256_before",
        "state_sha256_after",
    } <= set(rng_record):
        raise ValueError("migration decision is missing its rng record")
    routes = decision["routes"]
    if not isinstance(routes, list):
        raise ValueError("migration decision routes must be a list")
    for index, route in enumerate(routes):
        if (
            not isinstance(route, Mapping)
            or set(route) != {"source_island", "target_island", "migrant_ids"}
        ):
            raise ValueError(f"migration decision routes[{index}] is malformed")
        source = route["source_island"]
        target = route["target_island"]
        for value in (source, target):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value < n_islands
            ):
                raise ValueError(
                    f"migration decision routes[{index}] island is out of range"
                )
        migrants = route["migrant_ids"]
        if not isinstance(migrants, list) or not set(migrants) <= set(
            elite_ids[source]
        ):
            raise ValueError(
                f"migration decision routes[{index}] migrants are not source elites"
            )
    if not isinstance(decision["placements"], list):
        raise ValueError("migration decision placements must be a list")
    return {
        "n_islands": n_islands,
        "generation": decision["generation"],
        "migration_ratio": float(ratio),
        "policy": dict(decision["policy"])
        if isinstance(decision["policy"], Mapping)
        else decision["policy"],
        "source_elite_ids": [list(ids) for ids in elite_ids],
        "rng": dict(rng_record),
        "routes": [
            {
                "source_island": route["source_island"],
                "target_island": route["target_island"],
                "migrant_ids": list(route["migrant_ids"]),
            }
            for route in routes
        ],
        "placements": [dict(p) for p in decision["placements"]],
    }


def _validate_migration_generation(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("migration generation must be a non-negative integer")
    return value


def _rng_state_sha256(rng: random.Random) -> str:
    version, internal_state, gauss_next = rng.getstate()
    payload = json.dumps(
        [version, list(internal_state), gauss_next], separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _attach_migration_lineage(
    event: dict,
    program: Program,
    lineage: dict,
    source_descriptors: dict,
) -> None:
    policy: MigrationPolicy = lineage["policy"]
    event["generation"] = lineage["generation"]
    event["migration_policy"] = policy.name
    event["lineage"] = {
        "schema": ISLAND_MIGRATION_LINEAGE_SCHEMA,
        "program_id": program.id,
        "parent_id": program.parent_id,
        "lineage": list(program.lineage),
        "program_generation": program.generation,
        "fitness": float(program.fitness)
        if _is_finite_number(program.fitness)
        else None,
        "source_island": event["source_island"],
        "target_island": event["target_island"],
        "migration_generation": lineage["generation"],
        "migration_sequence": event["migration_sequence"],
        "policy": policy.to_record(),
        "source_descriptors": dict(source_descriptors),
    }


def _record_migration_placement(program: Program, placement: dict) -> None:
    metadata = dict(program.metadata)
    placements = metadata.get("migration_placements")
    if not isinstance(placements, list):
        placements = []
    metadata["migration_placements"] = placements + [dict(placement)]
    program.metadata = metadata


def _validate_cursor_state_snapshot(
    snapshot: object, n_islands: int, topology: str = "ring"
) -> dict:
    if not isinstance(snapshot, dict):
        raise ValueError("island cursor state snapshot must be an object")
    if snapshot.get("schema") != "libreevolve.island_state.v1":
        raise ValueError("island cursor state snapshot schema is unsupported")
    if snapshot.get("resume_status") not in ISLAND_STATE_ACCEPTED_RESUME_STATUSES:
        raise ValueError("island cursor state snapshot resume status is unsupported")
    if snapshot.get("cursor_policy") != "advance_only_on_search_state_changed":
        raise ValueError("island cursor state snapshot cursor policy is unsupported")
    if snapshot.get("n_islands") != n_islands:
        raise ValueError("island cursor state snapshot n_islands must match model")
    next_island_id = _validate_snapshot_non_negative_int(
        snapshot.get("next_island_id"),
        "next_island_id",
    )
    if next_island_id >= n_islands:
        raise ValueError("island cursor state snapshot next_island_id is out of range")
    archive_sequence = _validate_snapshot_non_negative_int(
        snapshot.get("archive_sequence"),
        "archive_sequence",
    )
    migration_sequence = _validate_snapshot_non_negative_int(
        snapshot.get("migration_sequence"),
        "migration_sequence",
    )
    metric_sample_index = _validate_snapshot_non_negative_int(
        snapshot.get("metric_sample_index"),
        "metric_sample_index",
    )
    frontier_sample_index = _validate_snapshot_non_negative_int(
        snapshot.get("frontier_sample_index", 0),
        "frontier_sample_index",
    )
    lineage_sample_index = _validate_snapshot_non_negative_int(
        snapshot.get("lineage_sample_index", 0),
        "lineage_sample_index",
    )
    archive_sequences = _validate_cursor_archive_sequences(
        snapshot.get("archive_sequence_by_program_id"),
        archive_sequence,
    )
    topology_policy = validate_island_topology_policy(
        snapshot.get("topology_policy"),
        n_islands,
        topology,
    )
    migration_replay = _validate_migration_replay_policy(
        snapshot.get("migration_replay"),
        migration_sequence,
    )
    _validate_cursor_island_summaries(snapshot.get("islands"), n_islands)
    offspring_counts = (
        _validate_offspring_counts(snapshot["offspring_count_by_program_id"])
        if "offspring_count_by_program_id" in snapshot
        else None
    )
    return {
        **(
            {"offspring_count_by_program_id": offspring_counts}
            if offspring_counts is not None
            else {}
        ),
        "next_island_id": next_island_id,
        "archive_sequence": archive_sequence,
        "migration_sequence": migration_sequence,
        "metric_sample_index": metric_sample_index,
        "frontier_sample_index": frontier_sample_index,
        "lineage_sample_index": lineage_sample_index,
        "archive_sequence_by_program_id": archive_sequences,
        "topology_policy": topology_policy,
        "migration_replay": migration_replay,
    }


def _validate_archive_contents_snapshot(value: object, n_islands: int) -> dict:
    if not isinstance(value, dict):
        raise ValueError("island archive contents snapshot must be an object")
    required = {"schema", "restore_status", "islands"}
    missing = required - set(value)
    if missing:
        raise ValueError(
            f"island archive contents snapshot missing fields: {sorted(missing)}"
        )
    unsupported = set(value) - required
    if unsupported:
        raise ValueError(
            f"island archive contents snapshot has unsupported fields: {sorted(unsupported)}"
        )
    if value["schema"] != "libreevolve.island_archive_contents.v1":
        raise ValueError("island archive contents snapshot schema is unsupported")
    if value["restore_status"] != ISLAND_ARCHIVE_CONTENTS_RESTORE_STATUS:
        raise ValueError("island archive contents snapshot restore status is unsupported")
    islands = value["islands"]
    if not isinstance(islands, list) or len(islands) != n_islands:
        raise ValueError("island archive contents snapshot islands length must match n_islands")
    restored = []
    for index, island in enumerate(islands):
        if not isinstance(island, dict):
            raise ValueError(
                f"island archive contents snapshot islands[{index}] must be an object"
            )
        required_island = {"island_id", "archive"}
        missing_island = required_island - set(island)
        if missing_island:
            raise ValueError(
                "island archive contents snapshot islands"
                f"[{index}] missing fields: {sorted(missing_island)}"
            )
        unsupported_island = set(island) - required_island
        if unsupported_island:
            raise ValueError(
                "island archive contents snapshot islands"
                f"[{index}] has unsupported fields: {sorted(unsupported_island)}"
            )
        if island["island_id"] != index:
            raise ValueError(
                "island archive contents snapshot islands"
                f"[{index}].island_id must equal {index}"
            )
        restored.append(
            {
                "island_id": index,
                "archive": island["archive"],
            }
        )
    return {"islands": restored}


def _validate_cursor_archive_sequences(value: object, archive_sequence: int) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("island cursor state archive_sequence_by_program_id must be an object")
    restored: dict[str, int] = {}
    for program_id, sequence in value.items():
        validate_program_identity(program_id)
        sequence = _validate_snapshot_positive_int(
            sequence,
            f"archive_sequence_by_program_id.{program_id}",
        )
        if sequence > archive_sequence:
            raise ValueError(
                "island cursor state archive_sequence_by_program_id value "
                "must be <= archive_sequence"
            )
        restored[program_id] = sequence
    return dict(sorted(restored.items()))


def _validate_offspring_counts(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("island cursor state offspring_count_by_program_id must be an object")
    restored: dict[str, int] = {}
    for program_id, count in value.items():
        validate_program_identity(program_id)
        restored[program_id] = _validate_snapshot_positive_int(
            count, f"offspring_count_by_program_id.{program_id}"
        )
    return dict(sorted(restored.items()))


def _validate_cursor_island_summaries(value: object, n_islands: int) -> None:
    if not isinstance(value, list) or len(value) != n_islands:
        raise ValueError("island cursor state islands length must match n_islands")
    for index, island in enumerate(value):
        if not isinstance(island, dict):
            raise ValueError(f"island cursor state islands[{index}] must be an object")
        if island.get("island_id") != index:
            raise ValueError(f"island cursor state islands[{index}].island_id must equal {index}")
        _validate_snapshot_non_negative_int(
            island.get("occupied_cell_count"),
            f"islands[{index}].occupied_cell_count",
        )
        _validate_snapshot_non_negative_int(
            island.get("elite_count"),
            f"islands[{index}].elite_count",
        )


def _migration_replay_policy(migration_sequence: int) -> dict:
    return {
        "schema": ISLAND_MIGRATION_REPLAY_SCHEMA,
        "status": ISLAND_MIGRATION_REPLAY_STATUS,
        "policy": ISLAND_MIGRATION_REPLAY_POLICY,
        "migration_sequence": migration_sequence,
        "replay_engine_supported": False,
        "archive_contents_restore_covers_current_placements": True,
        "limitations": [
            "migration_event_order_not_applied_as_restore_engine",
            "migration_skip_events_not_reconstructed",
            "controller_pending_work_not_restored",
        ],
    }


def island_topology_policy(n_islands: int, topology: str = "ring") -> dict:
    if topology not in ISLAND_MIGRATION_TOPOLOGIES:
        raise ValueError(
            f"migration topology must be one of {list(ISLAND_MIGRATION_TOPOLOGIES)}"
        )
    if topology == "ring":
        return {
            "schema": ISLAND_TOPOLOGY_POLICY_SCHEMA,
            "status": ISLAND_TOPOLOGY_STATUS,
            "policy": ISLAND_TOPOLOGY_POLICY,
            "configured_n_islands": n_islands,
            "default_n_islands": 5,
            "island_count_configurable": True,
            "migration_topology": "ring",
            "migration_execution": "synchronous_local_generation_boundary",
            "adaptive_island_count_supported": False,
            "non_ring_topologies_supported": False,
            "alphaevolve_policy_ready": False,
            "limitations": [
                "no_adaptive_island_count_policy",
                "no_non_ring_migration_topology",
                "no_topology_specific_ablation_evidence",
                "not_claimed_as_alphaevolve_identical_policy",
            ],
        }
    return {
        "schema": ISLAND_TOPOLOGY_POLICY_SCHEMA,
        "status": ISLAND_CONFIGURED_TOPOLOGY_STATUS,
        "policy": ISLAND_CONFIGURED_TOPOLOGY_POLICY,
        "configured_n_islands": n_islands,
        "default_n_islands": 5,
        "island_count_configurable": True,
        "migration_topology": topology,
        "migration_execution": "synchronous_local_generation_boundary",
        "adaptive_island_count_supported": False,
        "non_ring_topologies_supported": True,
        "alphaevolve_policy_ready": False,
        "limitations": [
            "no_adaptive_island_count_policy",
            "no_topology_specific_ablation_evidence",
            "not_claimed_as_alphaevolve_identical_policy",
        ],
    }


def validate_island_topology_policy(
    value: object, n_islands: int, topology: str | None = None
) -> dict:
    """Validate a ``island_topology_policy.v1`` record.

    ``topology``, when given, is the configured topology the record must
    report; a missing record then defaults to that topology's record.
    Without it any supported topology is accepted, but the record's status,
    policy and ``non_ring_topologies_supported`` must match its topology.
    """
    if value is None:
        return island_topology_policy(n_islands, topology or "ring")
    if not isinstance(value, dict):
        raise ValueError("island topology policy must be an object")
    required = {
        "schema",
        "status",
        "policy",
        "configured_n_islands",
        "default_n_islands",
        "island_count_configurable",
        "migration_topology",
        "migration_execution",
        "adaptive_island_count_supported",
        "non_ring_topologies_supported",
        "alphaevolve_policy_ready",
        "limitations",
    }
    missing = required - set(value)
    if missing:
        raise ValueError(f"island topology policy missing fields: {sorted(missing)}")
    unsupported = set(value) - required
    if unsupported:
        raise ValueError(
            f"island topology policy has unsupported fields: {sorted(unsupported)}"
        )
    if value["schema"] != ISLAND_TOPOLOGY_POLICY_SCHEMA:
        raise ValueError("island topology policy schema is unsupported")
    recorded_topology = value["migration_topology"]
    if recorded_topology not in ISLAND_MIGRATION_TOPOLOGIES:
        raise ValueError("island topology policy migration_topology is unsupported")
    if topology is not None and recorded_topology != topology:
        raise ValueError(
            "island topology policy migration_topology must match the configured topology"
        )
    is_ring = recorded_topology == "ring"
    expected_status = ISLAND_TOPOLOGY_STATUS if is_ring else ISLAND_CONFIGURED_TOPOLOGY_STATUS
    expected_policy = ISLAND_TOPOLOGY_POLICY if is_ring else ISLAND_CONFIGURED_TOPOLOGY_POLICY
    if value["status"] != expected_status:
        raise ValueError("island topology policy status is unsupported")
    if value["policy"] != expected_policy:
        raise ValueError("island topology policy is unsupported")
    if value["configured_n_islands"] != n_islands:
        raise ValueError("island topology policy configured_n_islands must match model")
    if value["default_n_islands"] != 5:
        raise ValueError("island topology policy default_n_islands must remain five")
    if value["island_count_configurable"] is not True:
        raise ValueError("island topology policy must preserve configurable island count")
    if value["migration_execution"] != "synchronous_local_generation_boundary":
        raise ValueError("island topology policy migration_execution is unsupported")
    if value["adaptive_island_count_supported"] is not False:
        raise ValueError("island topology policy must not claim adaptive island counts")
    if value["non_ring_topologies_supported"] is not (not is_ring):
        raise ValueError(
            "island topology policy non_ring_topologies_supported must match "
            "its migration_topology"
        )
    if value["alphaevolve_policy_ready"] is not False:
        raise ValueError("island topology policy must not claim AlphaEvolve parity")
    limitations = value["limitations"]
    if not isinstance(limitations, list) or not limitations:
        raise ValueError("island topology policy limitations must be a non-empty list")
    for index, limitation in enumerate(limitations):
        if not isinstance(limitation, str) or not limitation.strip():
            raise ValueError(
                f"island topology policy limitations[{index}] must be non-empty text"
            )
    return {
        "schema": value["schema"],
        "status": value["status"],
        "policy": value["policy"],
        "configured_n_islands": value["configured_n_islands"],
        "default_n_islands": value["default_n_islands"],
        "island_count_configurable": value["island_count_configurable"],
        "migration_topology": value["migration_topology"],
        "migration_execution": value["migration_execution"],
        "adaptive_island_count_supported": value["adaptive_island_count_supported"],
        "non_ring_topologies_supported": value["non_ring_topologies_supported"],
        "alphaevolve_policy_ready": value["alphaevolve_policy_ready"],
        "limitations": list(limitations),
    }


def _validate_migration_replay_policy(value: object, migration_sequence: int) -> dict:
    if value is None:
        return _migration_replay_policy(migration_sequence)
    if not isinstance(value, dict):
        raise ValueError("island migration replay policy must be an object")
    required = {
        "schema",
        "status",
        "policy",
        "migration_sequence",
        "replay_engine_supported",
        "archive_contents_restore_covers_current_placements",
        "limitations",
    }
    missing = required - set(value)
    if missing:
        raise ValueError(
            f"island migration replay policy missing fields: {sorted(missing)}"
        )
    unsupported = set(value) - required
    if unsupported:
        raise ValueError(
            f"island migration replay policy has unsupported fields: {sorted(unsupported)}"
        )
    if value["schema"] != ISLAND_MIGRATION_REPLAY_SCHEMA:
        raise ValueError("island migration replay policy schema is unsupported")
    if value["status"] != ISLAND_MIGRATION_REPLAY_STATUS:
        raise ValueError("island migration replay policy status is unsupported")
    if value["policy"] != ISLAND_MIGRATION_REPLAY_POLICY:
        raise ValueError("island migration replay policy is unsupported")
    if value["migration_sequence"] != migration_sequence:
        raise ValueError(
            "island migration replay policy migration_sequence must match snapshot"
        )
    if value["replay_engine_supported"] is not False:
        raise ValueError(
            "island migration replay policy must not claim replay engine support"
        )
    if value["archive_contents_restore_covers_current_placements"] is not True:
        raise ValueError(
            "island migration replay policy must preserve archive-content restore coverage"
        )
    limitations = value["limitations"]
    if not isinstance(limitations, list) or not limitations:
        raise ValueError("island migration replay policy limitations must be a non-empty list")
    for index, limitation in enumerate(limitations):
        if not isinstance(limitation, str) or not limitation.strip():
            raise ValueError(
                f"island migration replay policy limitations[{index}] must be non-empty text"
            )
    return {
        "schema": value["schema"],
        "status": value["status"],
        "policy": value["policy"],
        "migration_sequence": value["migration_sequence"],
        "replay_engine_supported": value["replay_engine_supported"],
        "archive_contents_restore_covers_current_placements": value[
            "archive_contents_restore_covers_current_placements"
        ],
        "limitations": list(limitations),
    }


def _validate_snapshot_positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"island cursor state {field} must be a positive integer")
    return value


def _validate_snapshot_non_negative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"island cursor state {field} must be a non-negative integer")
    return value


def _first_unique(programs: list[Program], k: int) -> list[Program]:
    result: list[Program] = []
    seen: set[str] = set()
    for program in programs:
        if program.id in seen:
            continue
        seen.add(program.id)
        result.append(program)
        if len(result) >= k:
            break
    return result
