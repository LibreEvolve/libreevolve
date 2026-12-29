"""Exact fixed-limit Leduc poker best-response oracle.

This two-player variant uses two physical copies of each rank J < Q < K,
one-chip antes, 2-chip first-round bets and 4-chip public-round bets. Each
street permits at most two raises after a bet. Player 0 starts each street;
check/check ends it, and bets may be called or folded to. The public card is
drawn uniformly from the four undealt physical cards. A pair of the public
rank beats any non-pair; otherwise private rank wins; equal hands split the
pot. Payoffs are net chips per deal including antes and sum to zero.

Strategies map (private rank, public rank or None, public history) to a
complete legal-action distribution. Public actions use c (check/call), b
(bet), r (raise), f (fold). Histories are first-street actions before the
public card and first_street + '|' + second_street afterward. The opponent's
private card is hidden. Chance, payoff and best responses are evaluated
exhaustively without sampling. NashConv sums unilateral best-response net
values; exploitability is NashConv / 2, in chips per deal.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import permutations
from math import isclose, isfinite
from numbers import Real

CARDS = ("J", "Q", "K")
DECK = tuple(rank for rank in CARDS for _ in range(2))
_RANK = {rank: index for index, rank in enumerate(CARDS)}

@dataclass(frozen=True)
class Score:
    """Expected payoffs and response values in net chips per deal."""
    payoffs: tuple[float, float]
    best_response_values: tuple[float, float]
    nash_conv: float
    exploitability: float


def _legal(to_call, raises):
    return ("f", "c", "r") if to_call and raises < 2 else (("f", "c") if to_call else ("c", "b"))


def _terminal(cards, public, contributions, folder=None):
    pot = sum(contributions)
    if folder is not None:
        winner = folder ^ 1
    else:
        hands = tuple((int(card == public), _RANK[card]) for card in cards)
        if hands[0] == hands[1]:
            return (pot / 2 - contributions[0], pot / 2 - contributions[1])
        winner = int(hands[1] > hands[0])
    result = [-float(amount) for amount in contributions]
    result[winner] += pot
    return tuple(result)


def terminal_payoffs(private_cards, public_card, contributions):
    """Return showdown net payoffs for two private ranks and contributions."""
    if len(private_cards) != 2 or len(contributions) != 2:
        raise ValueError("two private cards and contributions are required")
    if any(card not in CARDS for card in private_cards) or public_card not in CARDS:
        raise ValueError("cards must be J, Q, or K")
    if any(not isinstance(amount, Real) or isinstance(amount, bool)
           or not isfinite(float(amount)) or amount < 0 for amount in contributions):
        raise ValueError("contributions must be nonnegative numbers")
    return _terminal(tuple(private_cards), public_card, tuple(contributions))


def _tree():
    nodes, infos = [], ({}, {})
    def add(kind, **data):
        ix = len(nodes)
        nodes.append({"kind": kind, **data})
        return ix
    def finish(cards, public, contrib, folder=None):
        return add("terminal", payoff=_terminal(cards, public, contrib, folder))
    def end_street(cards, public, contrib, old_history, street):
        if street == 1:
            return finish(cards, public, contrib)
        ix = add("chance", children=(), divisor=4)
        remaining = list(DECK)
        for card in cards:
            remaining.remove(card)
        children = [betting(cards, pub, contrib, 0, 1, old_history, "", 0, 0)
                    for pub in remaining]
        nodes[ix]["children"] = tuple(children)
        return ix
    def betting(cards, public, contrib, player, street, prior, history, to_call, raises):
        full_history = history if street == 0 else prior + "|" + history
        key = (cards[player], public, full_history)
        actions = _legal(to_call, raises)
        infos[player][key] = actions
        ix = add("decision", player=player, key=key, children={})
        size = 2 if street == 0 else 4
        children = {}
        for action in actions:
            next_contrib = list(contrib)
            if action == "f":
                child = finish(cards, public, contrib, player)
            elif action == "c" and to_call:
                next_contrib[player] += to_call
                child = end_street(cards, public, next_contrib, history + action, street)
            elif action == "c" and history.endswith("c"):
                child = end_street(cards, public, contrib, history + action, street)
            elif action == "c":
                child = betting(cards, public, contrib, player ^ 1, street, prior,
                                history + action, 0, raises)
            elif action == "b":
                next_contrib[player] += size
                child = betting(cards, public, next_contrib, player ^ 1, street, prior,
                                history + action, size, raises)
            else:
                next_contrib[player] += to_call + size
                child = betting(cards, public, next_contrib, player ^ 1, street, prior,
                                history + action, size, raises + 1)
            children[action] = child
        nodes[ix]["children"] = children
        return ix
    root = add("chance", children=(), divisor=30)
    children = []
    for first, second in permutations(range(6), 2):
        cards = (DECK[first], DECK[second])
        children.append(betting(cards, None, [1, 1], 0, 0, "", "", 0, 0))
    nodes[root]["children"] = tuple(children)
    return nodes, infos, root


_NODES, INFOSETS, _ROOT = _tree()
_DEPTH = { _ROOT: 0 }
for _ix, _item in enumerate(_NODES):
    if _item["kind"] == "chance":
        _children = _item["children"]
    elif _item["kind"] == "decision":
        _children = _item["children"].values()
    else:
        _children = ()
    for _child in _children:
        _DEPTH[_child] = _DEPTH[_ix] + 1
_LEVELS = {}
for _ix, _depth in _DEPTH.items():
    _LEVELS.setdefault(_depth, []).append(_ix)
ACTIONS = {key: acts for player_infos in INFOSETS for key, acts in player_infos.items()}
DEALS = tuple((DECK[a], DECK[b], DECK[c]) for a, b in permutations(range(6), 2)
              for c in range(6) if c not in (a, b))


def _validate(strategy: Mapping, player):
    expected = INFOSETS[player]
    if not isinstance(strategy, Mapping) or set(strategy) != set(expected):
        raise ValueError(f"player {player} must specify every information set exactly once")
    valid = {}
    for key, actions in expected.items():
        distribution = strategy[key]
        if not isinstance(distribution, Mapping) or set(distribution) != set(actions):
            raise ValueError(f"invalid actions at information set {key}")
        raw = tuple(distribution[action] for action in actions)
        if any(not isinstance(v, Real) or isinstance(v, bool) for v in raw):
            raise ValueError(f"invalid probability at information set {key}")
        try:
            probs = tuple(float(v) for v in raw)
        except (OverflowError, ValueError):
            raise ValueError(f"invalid probability at information set {key}") from None
        if any(not isfinite(value) or not 0 <= value <= 1 for value in probs):
            raise ValueError(f"invalid probability at information set {key}")
        if not isclose(sum(probs), 1, rel_tol=0, abs_tol=1e-12):
            raise ValueError(f"probabilities must sum to one at information set {key}")
        valid[key] = dict(zip(actions, probs))
    return valid


def _evaluate(profile, responder=None):
    """Evaluate profile or exact pure best response by infoset induction."""
    count = len(_NODES)
    reach, values = [0.0] * count, [None] * count
    reach[_ROOT] = 1.0
    groups, resolved = {}, set()
    for ix, item in enumerate(_NODES):
        if item["kind"] == "decision" and item["player"] == responder:
            groups.setdefault(item["key"], []).append(ix)
        if item["kind"] == "chance":
            for child in item["children"]:
                reach[child] += reach[ix] / item["divisor"]
        elif item["kind"] == "decision":
            if item["player"] == responder:
                for child in item["children"].values():
                    reach[child] += reach[ix]
            else:
                for action, child in item["children"].items():
                    reach[child] += reach[ix] * profile[item["player"]][item["key"]][action]
    for depth in sorted(_LEVELS, reverse=True):
        layer = _LEVELS[depth]
        for ix in layer:
            item = _NODES[ix]
            if item["kind"] == "terminal":
                values[ix] = item["payoff"]
            elif item["kind"] == "chance":
                values[ix] = tuple(sum(values[ch][p] for ch in item["children"])
                                   / item["divisor"] for p in (0, 1))
            elif item["player"] != responder:
                strategy = profile[item["player"]][item["key"]]
                values[ix] = tuple(sum(strategy[a] * values[ch][p]
                                       for a, ch in item["children"].items()) for p in (0, 1))
        if responder is not None:
            layer_keys = { _NODES[ix]["key"] for ix in layer
                           if _NODES[ix]["kind"] == "decision"
                           and _NODES[ix]["player"] == responder }
            for key in layer_keys:
                members = groups[key]
                actions = tuple(_NODES[members[0]]["children"])
                action_values = {a: sum(reach[m] * values[_NODES[m]["children"][a]][responder]
                                        for m in members) for a in actions}
                best = max(action_values.values())
                chosen = next(a for a in actions if isclose(action_values[a], best,
                                                            rel_tol=0, abs_tol=1e-14))
                for member in members:
                    values[member] = values[_NODES[member]["children"][chosen]]
    return values[_ROOT]


def score(player0: Mapping, player1: Mapping) -> Score:
    """Validate complete strategies and return exact deterministic metrics.

    Probability sums may differ from one by at most 1e-12. Best responses
    choose a shared action per information set, weighted by chance and
    opponent reach, without observing the responder's hidden card.
    """
    profile = (_validate(player0, 0), _validate(player1, 1))
    payoffs = _evaluate(profile)
    br0 = _evaluate(profile, 0)[0]
    br1 = -_evaluate(profile, 1)[0]
    nash_conv = br0 + br1
    return Score(payoffs, (br0, br1), nash_conv, nash_conv / 2)
