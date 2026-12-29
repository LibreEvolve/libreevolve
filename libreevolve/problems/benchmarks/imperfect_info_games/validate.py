"""Trusted CFR+ training harness for the exact Kuhn poker oracle."""

from itertools import permutations
from math import isclose, isfinite
from numbers import Real

from libreevolve.problems.benchmarks.imperfect_info_games import kuhn_poker

CARDS = ("J", "Q", "K")
HISTORIES = (("", "cb"), ("c", "b"))
ACTIONS = {"": ("c", "b"), "c": ("c", "b"),
           "b": ("f", "c"), "cb": ("f", "c")}
DEALS = tuple(permutations(CARDS, 2))
ITERATIONS = 20_000
EXPLOITABILITY_THRESHOLD = 0.025


def uniform_update(regrets):
    """Fixed baseline update: ignore regrets and choose both actions evenly."""
    return [0.5, 0.5]


def _policy(update, regrets):
    try:
        values = update(tuple(regrets))
    except Exception as exc:
        raise ValueError("regret_policy failed while producing action probabilities") from exc
    try:
        if not isinstance(values, (list, tuple)) or len(values) != 2:
            raise ValueError("update must return two action probabilities")
        if any(not isinstance(value, Real) or isinstance(value, bool) or
               not isfinite(float(value)) or not 0 <= value <= 1 for value in values):
            raise ValueError("invalid probability returned by update")
        probabilities = tuple(float(value) for value in values)
        if not isclose(sum(probabilities), 1.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError("update probabilities must sum to one")
        return probabilities
    except (TypeError, OverflowError) as exc:
        raise ValueError("invalid action probabilities from update") from exc


def _load_update(source):
    if not isinstance(source, str):
        raise ValueError("candidate source must be text")
    namespace = {}
    try:
        safe_builtins = {"float": float, "max": max, "sum": sum}
        exec(compile(source, "<kuhn-update>", "exec"),
             {"__builtins__": safe_builtins}, namespace)
    except Exception as exc:
        raise ValueError("could not load regret_policy") from exc
    update = namespace.get("regret_policy")
    if not callable(update):
        raise ValueError("candidate must define callable regret_policy(regrets)")
    return update


def _walk(cards, history, profile, reach, target=None, regrets=None, averages=None):
    if history in kuhn_poker.TERMINAL_HISTORIES:
        if history == "bf":
            return 1.0
        if history == "cbf":
            return -1.0
        winner = 1.0 if CARDS.index(cards[0]) > CARDS.index(cards[1]) else -1.0
        return winner * (1 if history == "cc" else 2)

    player = 0 if history in HISTORIES[0] else 1
    key = (cards[player], history)
    probabilities = profile[player][key]
    if averages is not None:
        for index, probability in enumerate(probabilities):
            averages[player][key][index] += reach[player] * probability / len(DEALS)
    action_values = []
    for index, action in enumerate(ACTIONS[history]):
        next_reach = list(reach)
        next_reach[player] *= probabilities[index]
        action_values.append(_walk(cards, history + action, profile, next_reach,
                                   target, regrets, averages))
    value = sum(probability * child for probability, child in zip(probabilities, action_values))
    if player == target:
        opponent_reach = reach[1 - player]
        utility_sign = 1.0 if player == 0 else -1.0
        for index, action_value in enumerate(action_values):
            regrets[player][key][index] += (
                utility_sign * opponent_reach * (action_value - value) / len(DEALS)
            )
    return value


def evaluate(source, *, update=None):
    """Train the editable regret update and score its average strategy exactly."""
    policy_update = _load_update(source) if update is None else update
    regrets = [{(card, history): [0.0, 0.0]
                for card in CARDS for history in HISTORIES[player]} for player in (0, 1)]
    strategy_sum = [{(card, history): [0.0, 0.0]
                     for card in CARDS for history in HISTORIES[player]} for player in (0, 1)]

    for _ in range(ITERATIONS):
        profile = [{key: _policy(policy_update, values) for key, values in player.items()}
                   for player in regrets]
        for deal in DEALS:
            _walk(deal, "", profile, [1.0, 1.0], averages=strategy_sum)
        for player in (0, 1):
            for deal in DEALS:
                _walk(deal, "", profile, [1.0, 1.0], target=player, regrets=regrets)
            for key in regrets[player]:
                regrets[player][key][:] = [max(0.0, value)
                                           for value in regrets[player][key]]

    average = []
    for player, player_sum in enumerate(strategy_sum):
        average.append({key: dict(zip(ACTIONS[key[1]],
                                      _normalize_average(values)))
                        for key, values in player_sum.items()})
    result = kuhn_poker.score(*average)
    return {
        "iterations": ITERATIONS,
        "payoffs": result.payoffs,
        "nash_conv": result.nash_conv,
        "exploitability": result.exploitability,
        "exploitability_direction": "both_players_best_response_gain",
        "equilibrium_certified": False,
        "status": "finite_training_progress",
    }


def _normalize_average(values):
    total = sum(values)
    return (0.5, 0.5) if total <= 0 else (values[0] / total, values[1] / total)
