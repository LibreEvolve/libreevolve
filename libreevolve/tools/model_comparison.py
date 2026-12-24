"""Model-comparison helpers.

``validate`` checks fictional declarations for model-combination comparisons
offline. ``backend_locality``, ``backend_label`` and ``small_model_backends``
classify and select configured backends for the equal-budget ablation runner
(``libreevolve.tools.ablation_runner``); they read configuration only and never
contact a provider.
"""
import argparse
import ipaddress
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from libreevolve.tools.comparison_design import unique


def validate(data):
    """Validate stated roles and budgets; this does not verify any execution."""
    if not isinstance(data, dict) or set(data) != {'kind', 'target', 'budget_unit', 'arms'}:
        raise ValueError('unexpected comparison fields')
    if data['kind'] != 'fictional_model_comparison_v1' or data['target'] != 'fictional_target':
        raise ValueError('expected fictional comparison and target')
    if data['budget_unit'] != 'fictional_calls':
        raise ValueError('expected fictional budget unit')
    arms = data['arms']
    expected = {'fast_baseline': ['fast'], 'strong_baseline': ['strong'],
                'combination': ['fast', 'strong']}
    if not isinstance(arms, dict) or set(arms) != set(expected):
        raise ValueError('expected both independent baselines and combination')
    budgets = []
    for name, roles in expected.items():
        arm = arms[name]
        if not isinstance(arm, dict) or set(arm) != {'roles', 'budget', 'uncertainty'}:
            raise ValueError(f'invalid fields in {name}')
        if arm['roles'] != roles:
            raise ValueError(f'invalid roles in {name}')
        budget = arm['budget']
        if type(budget) is not int or budget <= 0:
            raise ValueError(f'invalid budget in {name}')
        if arm['uncertainty'] != 'not_measured':
            raise ValueError(f'expected explicit unmeasured uncertainty in {name}')
        budgets.append(budget)
    if len(set(budgets)) != 1:
        raise ValueError('budgets must match')


LOCALITY_LOCAL_LOOPBACK = 'local_loopback'
LOCALITY_NON_LOOPBACK = 'non_loopback_host'
LOCALITY_REMOTE = 'remote_provider'
LOCALITY_UNKNOWN = 'unknown'


def backend_label(backend: object) -> str:
    """``type:model`` label of a backend mapping, for run records."""
    if not isinstance(backend, Mapping):
        return 'invalid:invalid'
    return f"{backend.get('type', 'unknown')}:{backend.get('model', 'unknown')}"


def backend_locality(backend: object, *, environ: Mapping[str, str] | None = None) -> str:
    """Classify where a backend's requests go, from its configuration alone.

    Only an Ollama backend whose resolved host is a loopback address (or
    ``localhost``) is ``local_loopback``. Every hosted provider, the Codex
    OAuth subprocess (its model runs remotely) and any custom backend is
    ``remote_provider``; an unresolvable host is ``unknown``.
    """
    if not isinstance(backend, Mapping):
        return LOCALITY_UNKNOWN
    if backend.get('type') != 'ollama':
        return LOCALITY_REMOTE
    from libreevolve.llm.ollama import resolve_ollama_host
    try:
        url = resolve_ollama_host(backend.get('host'), environ=environ)
    except ValueError:
        return LOCALITY_UNKNOWN
    hostname = urlparse(url).hostname or ''
    if hostname.lower() == 'localhost':
        return LOCALITY_LOCAL_LOOPBACK
    try:
        return LOCALITY_LOCAL_LOOPBACK if ipaddress.ip_address(hostname).is_loopback \
            else LOCALITY_NON_LOOPBACK
    except ValueError:
        return LOCALITY_NON_LOOPBACK


def small_model_backends(backends: object, model: str) -> list:
    """The backends of an ensemble whose ``model`` is ``model``, in order."""
    if not isinstance(backends, list) or not isinstance(model, str):
        return []
    return [dict(b) for b in backends if isinstance(b, Mapping) and b.get('model') == model]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        validate(json.loads(args.manifest.read_text(encoding='utf-8'), object_pairs_hook=unique))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'invalid comparison: {exc}', file=sys.stderr)
        return 1
    print('valid fictional model comparison declarations')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
