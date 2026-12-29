"""Join symbolic-regression scores to MAP-Elites' per-cell Pareto archive."""

from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program
from libreevolve.problems.benchmarks.symbolic_regression import score_expression


def test_symbolic_scores_form_a_pareto_cell_tradeoff():
    samples = [
        ({"x": x}, x * x + 2 * x + 1)
        for x in (-2.0, -1.0, 0.0, 1.0, 2.0)
    ]

    def scored_program(program_id, expression):
        score = score_expression(expression, samples)
        # Since neg_rmse <= 0, 1 / (1 - neg_rmse) maps it monotonically into
        # (0, 1], with exact fits at 1.0. Simplicity is already in (0, 1] and
        # remains a separate maximized objective.
        accuracy = 1.0 / (1.0 - score.neg_rmse)
        selection_score = (accuracy + score.simplicity) / 2.0
        return Program(
            id=program_id,
            code=expression,
            fitness=selection_score,
            evaluation={"is_valid": True},
            metadata={
                "selection_score": selection_score,
                "normalized_metrics": {
                    "accuracy": accuracy,
                    "simplicity": score.simplicity,
                },
            },
        )

    simple_inexact = scored_program("simple-inexact", "x*x")
    exact = scored_program("exact", "x*x + 2*x + 1")
    bloated_exact = scored_program("bloated-exact", "x*x + 2*x + 1 + 0")
    archive = MAPElites(
        bins=1,
        metric_order=("accuracy", "simplicity"),
        archive_replacement_policy="pareto_front",
    )

    assert archive.add(simple_inexact)["reason"] == "empty_cell"
    tradeoff = archive.add(exact)
    assert tradeoff["reason"] == "pareto_front_tradeoff"
    assert tradeoff["cell_replacement_reason"] == "pareto_non_dominated"
    assert {program.id for program in archive.cell_front((0, 0, 0))} == {
        simple_inexact.id,
        exact.id,
    }

    rejected = archive.add(bloated_exact)
    assert rejected["reason"] == "pareto_dominated"
    assert rejected["cell_replacement_reason"] == "pareto_dominated"
    assert rejected["entered_cell"] is False
    assert {program.id for program in archive.cell_front((0, 0, 0))} == {
        simple_inexact.id,
        exact.id,
    }
