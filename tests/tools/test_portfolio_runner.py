"""Offline end-to-end checks of isolated portfolio search and post-search scoring."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core import loop
from libreevolve.core.config import Config
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.tools import portfolio_runner as runner


FIRST_FIT = '''def pack(items, capacity):
    bins = []
    for item in sorted(items, reverse=True):
        for bucket in bins:
            if sum(bucket) + item <= capacity:
                bucket.append(item)
                break
        else:
            bins.append([item])
    return bins
'''


class ScriptedBackend:
    name = 'offline/scripted'

    def __init__(self, config: Config):
        self.config = config
        self.prompts = []

    def generate(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        if self.config.problem_name == 'bin_packing':
            return FIRST_FIT
        return 'def sort_list(lst):\n    return sorted(lst)\n'

    @property
    def provider_response_metadata(self) -> dict:
        if self.config.problem_name == 'sorting' and self.config.seed == 7:
            return {}
        return {'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}


@pytest.fixture(autouse=True)
def refuse_default_provider(monkeypatch):
    monkeypatch.setattr(loop, 'build_llm', lambda *_: pytest.fail('unexpected provider construction'))


def test_two_problems_two_seeds(tmp_path, monkeypatch):
    spec = runner.PortfolioSpec(
        problems=['sorting', 'bin_packing'], seeds=[7, 2],
        config_overrides={'max_generations': 3, 'max_llm_calls': 1, 'max_evaluations': 2},
        targets={'sorting': 1.0, 'bin_packing': 1.0},
    )
    backends = []

    def factory(config):
        backend = ScriptedBackend(config)
        backends.append(backend)
        return LLMEnsemble([backend])

    # Trace the real fresh workers. No split is checked until all runs finish.
    verify = runner.alpha_report._verify
    calls = []

    def trace(code, validator, entrypoint, *, metric):
        assert len(backends) == 4 and all(len(b.prompts) == 1 for b in backends)
        calls.append((code, entrypoint, metric))
        return verify(code, validator, entrypoint, metric=metric)

    monkeypatch.setattr(runner.alpha_report, '_verify', trace)
    out = tmp_path / 'portfolio'
    report = runner.run_benchmark_portfolio(spec, factory, out)
    expected = [(p, s) for p in ('bin_packing', 'sorting') for s in (2, 7)]
    assert [(b.config.problem_name, b.config.seed) for b in backends] == expected
    assert len({b.config.run_id for b in backends}) == 4
    assert len({b.config.log_dir for b in backends}) == 4
    assert report['schema'] == 'libreevolve.portfolio_scoreboard.v1'
    assert report['missing_trials'] == []
    assert [(t['problem'], t['seed']) for t in report['trials']] == expected
    assert len(calls) == 8
    for index, (backend, trial) in enumerate(zip(backends, report['trials'], strict=True)):
        assert '8675309' not in backend.prompts[0] and 'evaluate_holdout' not in backend.prompts[0]
        config = backend.config
        run_dir = Path(config.log_dir) / config.problem_name
        manifest = json.loads((run_dir / 'manifest.json').read_text())
        usage = manifest['runtime']['consumed']
        assert (usage['llm_calls'], usage['evaluations']) == (1, 2)
        assert trial['elapsed_seconds'] == usage['runtime_seconds']
        exported, = (run_dir / 'best_workspace').glob('*.py')
        code = exported.read_bytes()
        metric = 'quality' if config.problem_name == 'bin_packing' else 'accuracy'
        assert calls[index*2:index*2+2] == [(code, 'evaluate', metric), (code, 'evaluate_holdout', metric)]
        assert trial['training']['status'] == 'passed'
        if metric == 'quality':
            assert b'sorted(items, reverse=True)' in code
            assert trial['holdout']['status'] == 'passed'
            assert trial['training']['score'] != trial['holdout']['score']
            assert not trial['threshold_success']
        else:
            assert trial['holdout'] == {'status': 'unavailable', 'score': None}
            assert trial['training']['score'] == 1.0 and trial['threshold_success']
    bins, sorting = report['problems']
    assert bins['total_tokens'] == 30 and bins['holdout_verification_passes'] == 2
    assert sorting['total_tokens'] is None and sorting['known_tokens'] == 15
    assert sorting['holdout_unavailable'] == 2 and sorting['unknown_usage_trials'] == 1
    for row in report['problems']:
        assert row['training_verification_passes'] == 2
        assert row['elapsed_seconds'] == sum(t['elapsed_seconds'] for t in report['trials']
                                             if t['problem'] == row['problem'])
    assert [p['threshold_successes'] for p in report['problems']] == [0, 2]
    text = (out / 'portfolio_scoreboard.json').read_text()
    assert json.loads(text) == report and text == runner.scoreboard_json(report)
    markdown = (out / 'portfolio_scoreboard.md').read_text()
    assert markdown == runner.scoreboard_markdown(report)
    assert 'Training passes' in markdown and 'Holdout passes' in markdown
    assert '0 / 2' in markdown and '2 / 2' in markdown and 'unknown' in markdown
    with pytest.raises(ValueError, match='empty'):
        runner.run_benchmark_portfolio(spec, factory, out)
    assert len(backends) == 4


def _directory_spec(root: Path, *, target: float = 0.75) -> runner.PortfolioSpec:
    problem = root / 'local'
    seeds = problem / 'initial_programs'
    seeds.mkdir(parents=True)
    (seeds / 'seed.py').write_text('def solve(x): return x\n')
    (problem / 'task_description.txt').write_text('Return the input integer.')
    (problem / 'metrics.yaml').write_text(
        'metrics:\n  - {name: accuracy, primary: true, direction: maximize, bounds: [0, 1]}\n')
    (problem / 'validate.py').write_text('''
checked = False

def evaluate(code):
    global checked
    checked = True
    return {'accuracy': 0.75, 'is_valid': True}

def evaluate_holdout(code):
    return {'accuracy': 1.0, 'is_valid': checked}
''')
    return runner.PortfolioSpec([str(problem)], [8], {'max_generations': 0}, {str(problem): target})


def test_local_directory_split_isolation_and_failed_holdout(tmp_path):
    report = runner.run_benchmark_portfolio(
        _directory_spec(tmp_path), lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['holdout'] == {'status': 'failed', 'score': None}
    assert trial['training']['score'] == 0.75 and trial['threshold_success']
    assert report['problems'][0]['holdout_verification_failures'] == 1
    assert trial['total_tokens'] == 0


@pytest.mark.parametrize('validator', [
    pytest.param('''
import numpy as np

def evaluate(code):
    return {'accuracy': np.mean([0.8]), 'is_valid': True}
''', id='numpy-mean'),
    pytest.param('''
from __future__ import annotations
from dataclasses import dataclass

@dataclass
class Result:
    accuracy: float

def evaluate(code):
    return {'accuracy': Result(0.8).accuracy, 'is_valid': True}
''', id='postponed-dataclass'),
    pytest.param('''
def evaluate(code: str):
    return {'accuracy': 0.8, 'is_valid': evaluate.__annotations__['code'] is str}
''', id='native-annotations'),
])
def test_directory_validator_matches_search_on_both_splits(tmp_path, validator):
    spec = _directory_spec(tmp_path)
    (tmp_path / 'local' / 'validate.py').write_text(validator + '\nevaluate_holdout = evaluate\n')
    report = runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['saved_fitness'] == 0.8
    assert trial['training'] == trial['holdout'] == {'status': 'passed', 'score': 0.8}
    assert trial['threshold_success']
    assert report['problems'][0]['threshold_successes'] == 1


@pytest.mark.parametrize(('header', 'encoding', 'expected'), [
    pytest.param('# coding: latin-1\n', 'utf-8', 0.5, id='latin-1-cookie-on-utf8'),
    pytest.param('# coding: latin-1\n', 'latin-1', 1.0, id='latin-1-source'),
    pytest.param('', 'utf-8-sig', 1.0, id='utf8-bom'),
])
def test_validator_source_encoding_matches_search(
    tmp_path: Path, header: str, encoding: str, expected: float,
) -> None:
    spec = _directory_spec(tmp_path, target=0.75)
    # The UTF-8 bytes for é represent two characters under the Latin-1 declaration.
    source = header + '''def evaluate(code):
    return {'accuracy': 1 / len('é'), 'is_valid': True}

evaluate_holdout = evaluate
'''
    (tmp_path / 'local' / 'validate.py').write_bytes(source.encode(encoding))
    report = runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['saved_fitness'] == expected
    assert trial['training'] == trial['holdout'] == {'status': 'passed', 'score': expected}
    assert trial['threshold_success'] is (expected >= 0.75)


def test_optional_workspace_cannot_inflate_verified_training_score(tmp_path: Path) -> None:
    spec = _directory_spec(tmp_path, target=0.8)
    (tmp_path / 'local' / 'validate.py').write_text('''
def evaluate(code, workspace=None):
    return {'accuracy': 0.2 if workspace is not None else 1.0, 'is_valid': True}

evaluate_holdout = evaluate
''')
    report = runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['saved_fitness'] == 0.2
    assert not trial['threshold_success']
    assert report['problems'][0]['threshold_successes'] == 0
    assert trial['training'] == trial['holdout'] == {'status': 'failed', 'score': None}


@pytest.mark.parametrize('outputs', [
    pytest.param("{'rows': [(1, 2)]}", id='nested-tuple'),
    pytest.param("[{'rows': {1: 'value'}}]", id='nested-integer-key'),
])
def test_holdout_rejects_lossy_json_coercion(tmp_path: Path, outputs: str) -> None:
    spec = _directory_spec(tmp_path)
    (tmp_path / 'local' / 'validate.py').write_text(f'''
def evaluate(code):
    return {{'accuracy': 0.8, 'is_valid': True, 'outputs': {{'rows': [[1, 2]]}}}}

def evaluate_holdout(code):
    return {{'accuracy': 1.0, 'is_valid': True, 'outputs': {outputs}}}
''')
    report = runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['training'] == {'status': 'passed', 'score': 0.8} and trial['threshold_success']
    assert trial['holdout'] == {'status': 'failed', 'score': None}
    assert report['problems'][0]['holdout_verification_failures'] == 1


def test_default_export_worker_keeps_its_one_argument_call_and_json_encoding() -> None:
    validator = b'''
def evaluate(code, workspace=None):
    return {'quality': 0.5, 'is_valid': workspace is None, 'outputs': (1, 2)}
'''
    evidence = runner.alpha_report._verify(b'', validator, 'evaluate')
    assert evidence['status'] == 'completed' and evidence['correctness'] is True
    assert evidence['metrics']['outputs'] == [1, 2]


def test_verification_rejects_boolean_primary_score():
    validator = b"def evaluate(code): return {'accuracy': True, 'is_valid': True}"
    evidence = runner.alpha_report._verify(b'', validator, 'evaluate', metric='accuracy')
    assert evidence['status'] == 'error' and evidence['score'] is None


@pytest.mark.parametrize('drift', ['export', 'validator'])
def test_drift_never_falls_back_to_saved_best(tmp_path, monkeypatch, drift):
    spec = _directory_spec(tmp_path)
    evolve = runner.evolve

    def changed(problem, config, **kwargs):
        best = evolve(problem, config, **kwargs)
        exported = Path(config.log_dir) / config.problem_name / 'best_workspace' / best.primary_file
        path = exported if drift == 'export' else problem.validate_path
        path.write_text(path.read_text() + '\n# changed\n')
        return best

    monkeypatch.setattr(runner, 'evolve', changed)
    report = runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('seed only'), tmp_path / 'out')
    trial, = report['trials']
    assert trial['saved_fitness'] == 0.75
    assert trial['training']['status'] == 'failed' and not trial['threshold_success']
    assert report['problems'][0]['threshold_successes'] == 0


def test_reused_ensemble_cannot_carry_state_into_another_seed(tmp_path):
    spec = runner.PortfolioSpec(['sorting'], [1, 2], {'max_llm_calls': 1}, {'sorting': 1})
    backend = ScriptedBackend(Config(problem_name='sorting'))
    shared = LLMEnsemble([backend])
    with pytest.raises(ValueError, match='fresh LLMEnsemble'):
        runner.run_benchmark_portfolio(spec, lambda _: shared, tmp_path)
    assert len(backend.prompts) == 1
    assert not (tmp_path / 'portfolio_scoreboard.json').exists()


@pytest.mark.parametrize('overrides', [{'log_dir': 'elsewhere'}, {'problem_name': 'other'},
                                      {'run_id': 'existing'}, {'run_collision_policy': 'overwrite'},
                                      {'eval_stages': [{'name': 'other'}]},
                                      {'validator_network_policy': 'deny'},
                                      {'evaluator_stdin_text': 'not available in verification'}])
def test_refuses_run_or_stage_overrides_before_search(tmp_path, overrides):
    spec = runner.PortfolioSpec(['sorting'], [0], overrides, {'sorting': 1})
    with pytest.raises(ValueError, match='portfolio'):
        runner.run_benchmark_portfolio(spec, lambda _: pytest.fail('unexpected call'), tmp_path)
    assert not list(tmp_path.iterdir())
