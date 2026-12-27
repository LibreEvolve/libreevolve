"""Small offline NumPy router experiment, with caller-supplied batches.

The task is mean cross entropy against an expert label per token. Routing uses
pre-capacity top-k choices; ties favor lower expert indices and capacity is
filled in token order. A token is dropped only if none of its choices fit.
Auxiliary gradients use central differences with the selected mask and its
pre-capacity assignment fractions held fixed. Candidate functions run in the
calling process and must be deterministic and free of external side effects.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from collections.abc import Callable, Sequence

import numpy as np

AuxLoss = Callable[[np.ndarray, np.ndarray, np.ndarray], float]
Batch = tuple[np.ndarray, np.ndarray]
# Bound finite-difference cost for this deliberately small experiment.
MAX_WEIGHTS = 4096
MAX_TOKENS = 4096


@dataclass(frozen=True)
class Routing:
    probs: np.ndarray
    selected: np.ndarray
    accepted: np.ndarray
    load_fraction: np.ndarray
    capacity: int
    drop_rate: float


def _matrix(value, name):
    a = np.asarray(value, dtype=float)
    if a.ndim != 2 or not all(a.shape) or not np.isfinite(a).all():
        raise ValueError(f"{name} must be a nonempty finite matrix")
    return a


def _softmax(logits):
    with np.errstate(over='ignore', invalid='ignore', under='ignore'):
        shifted = logits - np.max(logits, axis=1, keepdims=True)
        exp = np.exp(shifted)
        probs = exp / exp.sum(axis=1, keepdims=True)
    if not np.isfinite(probs).all():
        raise ValueError('nonfinite probabilities')
    return probs


def route(logits, k=1, capacity_factor=1.0):
    """Return probabilities, choices, accepted assignments, and token drops."""
    logits = _matrix(logits, 'logits')
    n, experts = logits.shape
    if n > MAX_TOKENS or not isinstance(k, (int, np.integer)) or isinstance(k, (bool, np.bool_)) or not 1 <= k <= experts:
        raise ValueError('invalid token count or k')
    if not np.isfinite(capacity_factor) or capacity_factor <= 0:
        raise ValueError('capacity_factor must be finite and positive')
    capacity = min(n, math.ceil(min(float(capacity_factor), float(experts)) * n * k / experts))
    probs = _softmax(logits)
    choices = np.argsort(-logits, axis=1, kind='stable')[:, :k]
    selected = np.zeros_like(logits, dtype=bool)
    np.put_along_axis(selected, choices, True, axis=1)
    accepted = np.zeros_like(selected)
    for expert in range(experts):
        tokens = np.flatnonzero(selected[:, expert])[:capacity]
        accepted[tokens, expert] = True
    return Routing(probs, selected, accepted, selected.mean(axis=0) / k,
                   capacity, float(np.mean(~accepted.any(axis=1))))


def switch_loss(probs, expert_mask, load_fraction):
    """Switch-style product of mean router probability and assignment fraction."""
    return float(probs.shape[1] * np.dot(probs.mean(axis=0), load_fraction))


def _loss(fn, probs, mask, load):
    value = np.asarray(fn(probs.copy(), mask.copy(), load.copy()))
    if value.ndim != 0 or value.dtype.kind not in 'fiu' or not np.isfinite(value):
        raise ValueError('aux_loss must return a finite real scalar')
    return float(value)


def _inputs(x, weights):
    x = _matrix(x, 'embeddings')
    weights = _matrix(weights, 'weights')
    if x.shape[1] != weights.shape[0] or weights.size > MAX_WEIGHTS or x.shape[0] > MAX_TOKENS:
        raise ValueError('incompatible or oversized router inputs')
    with np.errstate(over='ignore', invalid='ignore'):
        logits = x @ weights
    if not np.isfinite(logits).all():
        raise ValueError('nonfinite logits')
    return x, weights, logits


def aux_gradient(x, weights, aux_loss, k=1, capacity_factor=1.0, epsilon=1e-5):
    """Central finite difference of aux_loss with routing decisions frozen."""
    x, weights, logits = _inputs(x, weights)
    if not np.isfinite(epsilon) or not 1e-8 <= epsilon <= 1e-2:
        raise ValueError('epsilon must be between 1e-8 and 1e-2')
    routed = route(logits, k, capacity_factor)
    _loss(aux_loss, routed.probs, routed.selected, routed.load_fraction)
    grad = np.empty_like(weights)
    for index in np.ndindex(weights.shape):
        plus = weights.copy()
        minus = weights.copy()
        plus[index] += epsilon
        minus[index] -= epsilon
        if plus[index] == weights[index] or minus[index] == weights[index]:
            raise ValueError('epsilon too small for weights')
        _, _, lp = _inputs(x, plus)
        _, _, lm = _inputs(x, minus)
        grad[index] = (_loss(aux_loss, _softmax(lp), routed.selected, routed.load_fraction)
                       - _loss(aux_loss, _softmax(lm), routed.selected, routed.load_fraction)) / (2 * epsilon)
    if not np.isfinite(grad).all():
        raise ValueError('nonfinite auxiliary gradient')
    return grad


def _batch(batch, weights):
    x, y = batch
    x, weights, logits = _inputs(x, weights)
    y = np.asarray(y)
    if y.shape != (len(x),) or y.dtype.kind not in 'iu' or np.any(y < 0) or np.any(y >= weights.shape[1]):
        raise ValueError('labels must be a valid expert index per token')
    return x, y, logits


def _task(logits, y):
    # log-sum-exp avoids log(0) for very small target probabilities.
    with np.errstate(over='ignore', invalid='ignore'):
        shifted = logits - logits.max(axis=1, keepdims=True)
        loss = np.mean(np.log(np.exp(shifted).sum(axis=1)) - shifted[np.arange(len(y)), y])
    if not np.isfinite(loss):
        raise ValueError('nonfinite task loss')
    return float(loss)


def train(batches: Sequence[Batch], n_experts: int, aux_loss: AuxLoss, *, seed=0,
          initial_weights=None, steps=10, learning_rate=0.1, task_weight=1.0,
          aux_weight=1.0, k=1, capacity_factor=1.0, epsilon=1e-5):
    """Train on cyclic batches; return fresh weights without changing inputs."""
    if not batches or not isinstance(n_experts, int) or isinstance(n_experts, bool) or n_experts < 1:
        raise ValueError('batches and positive expert count required')
    if not isinstance(steps, int) or isinstance(steps, bool) or not 0 <= steps <= 10000:
        raise ValueError('invalid steps')
    if not all(np.isfinite(v) and v >= 0 for v in (learning_rate, task_weight, aux_weight)):
        raise ValueError('weights and learning rate must be finite and nonnegative')
    first = _matrix(batches[0][0], 'embeddings')
    if first.shape[1] * n_experts > MAX_WEIGHTS:
        raise ValueError('too many weights')
    weights = (np.random.default_rng(seed).normal(0, 0.01, (first.shape[1], n_experts))
               if initial_weights is None else _matrix(initial_weights, 'weights').copy())
    if weights.shape != (first.shape[1], n_experts):
        raise ValueError('invalid initial weights')
    for batch in batches:
        _batch(batch, weights)
    route(_inputs(first, weights)[2], k, capacity_factor)
    for step in range(steps):
        x, y, logits = _batch(batches[step % len(batches)], weights)
        probs = _softmax(logits)
        probs[np.arange(len(y)), y] -= 1
        with np.errstate(over='ignore', invalid='ignore'):
            task_grad = x.T @ probs / len(y)
            grad = task_weight * task_grad + aux_weight * aux_gradient(x, weights, aux_loss, k, capacity_factor, epsilon)
            updated = weights - learning_rate * grad
        if not np.isfinite(grad).all() or not np.isfinite(updated).all():
            raise ValueError('nonfinite update')
        weights = updated
    return weights


def evaluate(batches: Sequence[Batch], weights, *, k=1, capacity_factor=1.0):
    """Mean per-batch accepted-load CV, token drop rate, and task loss."""
    if not batches:
        raise ValueError('at least one batch required')
    scores = []
    for batch in batches:
        _, y, logits = _batch(batch, weights)
        routed = route(logits, k, capacity_factor)
        loads = routed.accepted.sum(axis=0).astype(float)
        cv = float(loads.std() / loads.mean()) if loads.mean() else 0.0
        scores.append((cv, routed.drop_rate, _task(logits, y)))
    cv, drop, loss = np.mean(scores, axis=0)
    return {'neg_load_cv': -float(cv), 'neg_drop_rate': -float(drop), 'task_loss': float(loss)}


def evaluate_holdout(batches: Sequence[Batch], weights, *, k=1, capacity_factor=1.0):
    """Evaluate separate caller-supplied held-out batches without training."""
    return evaluate(batches, weights, k=k, capacity_factor=capacity_factor)
