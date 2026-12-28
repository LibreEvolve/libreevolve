"""Exact game-tree evaluation for standard two-player, three-card Kuhn poker.

Each player antes one chip. Cards J, Q, K are ranked in that order; one
additional chip is wagered on a bet. Strategies map (private card, public
history) to a complete distribution over the legal actions. Histories use
``c`` for check/call, ``b`` for bet and ``f`` for fold. Player 0 acts at
``""`` and ``"cb"``; player 1 acts at ``"c"`` and ``"b"``.

NashConv is the sum of the players' unilateral best-response improvements.
Exploitability is NashConv divided by two, in chips per deal. Arithmetic is
floating point; the tree and best-response search are exhaustively enumerated.
"""
from dataclasses import dataclass
from itertools import permutations, product
from math import isclose
from numbers import Real
from collections.abc import Mapping

CARDS = ("J", "Q", "K")
DEALS = tuple(permutations(CARDS, 2))
TERMINAL_HISTORIES = ("cc", "bf", "bc", "cbf", "cbc")
_ACTIONS = {"": ("c", "b"), "c": ("c", "b"),
            "b": ("f", "c"), "cb": ("f", "c")}
_HISTORIES = (("", "cb"), ("c", "b"))
_RANK = {card: rank for rank, card in enumerate(CARDS)}


@dataclass(frozen=True)
class Score:
    """Payoffs and best-response values are in player order and chips per deal."""

    payoffs: tuple[float, float]
    best_response_values: tuple[float, float]
    nash_conv: float
    exploitability: float


def _validate(strategy: Mapping, player: int) -> dict:
    keys = {(card, history) for card in CARDS for history in _HISTORIES[player]}
    if not isinstance(strategy, Mapping) or set(strategy) != keys:
        raise ValueError(f"player {player} must specify every information set exactly once")
    result = {}
    for key in keys:
        dist = strategy[key]
        actions = _ACTIONS[key[1]]
        if not isinstance(dist, Mapping) or set(dist) != set(actions):
            raise ValueError(f"invalid actions at information set {key}")
        values = tuple(dist[action] for action in actions)
        if any(not isinstance(value, Real) or isinstance(value, bool)
               or not 0 <= value <= 1 for value in values):
            raise ValueError(f"invalid probability at information set {key}")
        probabilities = tuple(map(float, values))
        if not isclose(sum(probabilities), 1.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"probabilities must sum to one at information set {key}")
        result[key] = dict(zip(actions, probabilities))
    return result


def _value(profile: tuple[dict, dict]) -> float:
    def play(cards: tuple[str, str], history: str) -> float:
        if history in TERMINAL_HISTORIES:
            if history == "bf":
                return 1.0
            if history == "cbf":
                return -1.0
            winner = 1.0 if _RANK[cards[0]] > _RANK[cards[1]] else -1.0
            return winner * (1 if history == "cc" else 2)
        player = 0 if history in _HISTORIES[0] else 1
        distribution = profile[player][(cards[player], history)]
        return sum(distribution[action] * play(cards, history + action)
                   for action in _ACTIONS[history])

    return sum(play(deal, "") for deal in DEALS) / len(DEALS)


def _best_response(profile: tuple[dict, dict], player: int) -> float:
    # A pure strategy chooses once for each own-card/public-history information
    # set, so the choice cannot depend on the opponent's hidden card.
    keys = tuple((card, history) for card in CARDS for history in _HISTORIES[player])
    best = float("-inf")
    for choices in product((0, 1), repeat=len(keys)):
        response = {key: {action: float(index == choice)
                          for index, action in enumerate(_ACTIONS[key[1]])}
                    for key, choice in zip(keys, choices)}
        candidate = (response, profile[1]) if player == 0 else (profile[0], response)
        value = _value(candidate) * (1 if player == 0 else -1)
        best = max(best, value)
    return best


def score(player0: Mapping, player1: Mapping) -> Score:
    """Validate two complete behavioral strategies and score their profile.

    Normalization accepts an absolute tolerance of 1e-12. A best response is
    chosen across all 64 pure strategies per player, including information
    sets unreachable under the input profile.
    """
    profile = (_validate(player0, 0), _validate(player1, 1))
    value = _value(profile)
    responses = (_best_response(profile, 0), _best_response(profile, 1))
    nash_conv = responses[0] + responses[1]
    return Score((value, -value), responses, nash_conv, nash_conv / 2)
