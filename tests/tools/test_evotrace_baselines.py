"""Offline checks for the caller-evaluated constant tuning baseline."""
import ast
import math
import random

import pytest

from libreevolve.tools.constant_retuning_baseline import extract_constants, retune


def test_spans_and_independent_literals_preserve_other_text():
    source = 'é = "2"; a = -2; b = +2; c = 2 # 2\nflag = True\nx = 1e999\ny = 3j\n'
    constants = extract_constants(source)
    assert [c.value for c in constants] == [-2, 2, 2]
    raw = source.encode()
    assert [raw[c.start:c.end].decode() for c in constants] == ['-2', '+2', '2']
    seen = []
    result = retune(source, lambda code: seen.append(code) or 1, budget=3, seed=4,
                    evolved_score=1)
    assert result.evaluations == 3
    assert len(seen) == 3
    assert seen[0] == source
    assert 'é = "2"' in seen[1] and '# 2\nflag = True\nx = 1e999\ny = 3j' in seen[1]
    values = extract_constants(seen[1])
    assert values[0].value != values[1].value
    assert ast.dump(ast.parse(seen[1])).count('Assign') == ast.dump(ast.parse(source)).count('Assign')


def test_quadratic_and_reproducible_local_rng():
    source = 'def f(x):\n    return (x - 0.0) ** 2\n'
    # Read the proposed first constant; no source is executed by the baseline.
    def score(code):
        x = extract_constants(code)[0].value
        return (x - 1.0) ** 2
    random.seed(17)
    state = random.getstate()
    result = retune(source, score, budget=100, seed=3, maximize=False, evolved_score=0.1)
    assert result == retune(source, score, budget=100, seed=3, maximize=False, evolved_score=0.1)
    assert random.getstate() == state
    assert result.best_score < 0.01
    assert result.evaluations == 100
    assert result.evolved_better is False
    assert 'def f(x):\n    return (x - ' in result.best_source


def test_invalid_scores_and_exceptions_consume_budget():
    scores = iter([float('nan'), None, True, float('inf'), 4.0, 2.0])
    def evaluate(_):
        score = next(scores)
        if score is None:
            raise ValueError('bad evaluation')
        return score
    result = retune('x = 1', evaluate, budget=6, seed=0, evolved_score=3)
    assert result.evaluations == 6
    assert result.best_score == 4
    assert result.evolved_better is False
    assert retune('x = 1', lambda _: math.nan, budget=2, evolved_score=1).best_source is None
    assert retune('x = 1', lambda _: math.nan, budget=2, evolved_score=1).evolved_better is None


def test_no_constants_and_seed_only_budget():
    calls = []
    result = retune('x = True\n', lambda s: calls.append(s) or 5, budget=8, evolved_score=6)
    assert calls == ['x = True\n']
    assert result.evaluations == 1 and result.best_score == 5 and result.evolved_better is True
    assert retune('x=2', lambda _: 5, budget=1, evolved_score=5).evaluations == 1


@pytest.mark.parametrize('kwargs', [dict(budget=0), dict(budget=True), dict(budget=1, evolved_score=float('nan')), dict(budget=1, maximize=1)])
def test_reject_invalid_configuration_before_evaluation(kwargs):
    calls = []
    with pytest.raises(ValueError):
        retune('x=1', lambda s: calls.append(s), **kwargs)
    assert not calls


def test_proposals_are_bounded_and_keep_structure():
    source = 'def f(x):\n    if x > 10:\n        return x * -2 + 0.5\n    return x\n'
    proposals = []
    retune(source, lambda code: proposals.append(code) or 0, budget=25, seed=7)
    class Mask(ast.NodeTransformer):
        def visit_UnaryOp(self, node):
            if isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float):
                return ast.Constant(value=0)
            return self.generic_visit(node)
        def visit_Constant(self, node):
            return ast.Constant(value=0) if type(node.value) in (int, float) else node
    structure = ast.dump(Mask().visit(ast.parse(source)))
    for candidate in proposals[1:]:
        assert ast.dump(Mask().visit(ast.parse(candidate))) == structure
        values = [c.value for c in extract_constants(candidate)]
        assert -10 <= values[0] <= 30
        assert -6 <= values[1] <= 2
        assert -1.5 <= values[2] <= 2.5


def test_minimize_comparison_and_invalid_seed_can_recover():
    values = iter([None, 2, 1])
    result = retune('x=1', lambda _: next(values), budget=3, maximize=False, evolved_score=0)
    assert result.evaluations == 3 and result.best_score == 1
    assert result.evolved_better is True


def test_negative_power_base_preserves_structure_and_value():
    proposals = []
    retune('x = 1.0 ** n\n', lambda code: proposals.append(code) or 0, budget=2, seed=1)
    class Mask(ast.NodeTransformer):
        def visit_UnaryOp(self, node):
            if isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant):
                return ast.Constant(value=0)
            return self.generic_visit(node)

        def visit_Constant(self, node):
            return ast.Constant(value=0) if type(node.value) in (int, float) else node

    tree = ast.parse(proposals[1])
    assert ast.dump(Mask().visit(ast.parse(proposals[1]))) == ast.dump(Mask().visit(ast.parse(proposals[0])))
    power = tree.body[0].value
    assert isinstance(power, ast.BinOp) and isinstance(power.op, ast.Pow)
    assert isinstance(power.left, ast.UnaryOp) and isinstance(power.left.op, ast.USub)
    assert eval(compile(ast.Expression(power), '<test>', 'eval'), {'n': 2}) > 0


@pytest.mark.parametrize('sign, seed', [('-', 0), ('+', 1)])
def test_signed_literal_keeps_intervening_text_when_sign_changes(sign, seed):
    source = f'x = {sign}(\n    # keep this\n    2.0\n)\n'
    proposals = []
    retune(source, lambda code: proposals.append(code) or 0, budget=2, seed=seed)
    candidate = proposals[1]
    assert '(\n    # keep this\n    ' in candidate and '\n)\n' in candidate
    assert math.copysign(1, extract_constants(candidate)[0].value) != (-1 if sign == '-' else 1)


@pytest.mark.parametrize('literal, seed', [('1.7e308', 1), ('-1.7e308', 0)])
def test_large_proposals_remain_inside_bounds(literal, seed):
    proposals = []
    retune('x = ' + literal, lambda code: proposals.append(code) or 0, budget=2, seed=seed)
    value = extract_constants(proposals[1])[0].value
    if literal.startswith('-'):
        assert -float.fromhex('0x1.fffffffffffffp+1023') <= value <= 1.7e308
    else:
        assert -1.7e308 <= value <= float.fromhex('0x1.fffffffffffffp+1023')
    assert value == pytest.approx(((-1 if literal.startswith('-') else 1) + random.Random(seed).uniform(-2, 2)) * 1.7e308)


def test_integer_scores_keep_exact_order_and_comparison():
    scores = iter([2**53, 2**53 + 1])
    result = retune('x = 1', lambda _: next(scores), budget=2, evolved_score=2**53 + 1)
    assert result.best_source != 'x = 1'
    assert result.best_score == 2**53 + 1
    assert result.evolved_better is False


def test_integer_index_and_float_are_usable_in_proposals():
    source = 'def f():\n    return [10, 20, 30][-1] * 1.0\n'
    seen = []
    def evaluate(code):
        namespace = {}
        exec(code, namespace)
        result = namespace['f']()
        seen.append((code, result))
        return result
    result = retune(source, evaluate, budget=40, seed=7)
    assert len(seen) > 1
    assert any(code != source for code, _ in seen)
    assert result.best_score > seen[0][1]
    for code, _ in seen:
        literals = extract_constants(code)
        assert all(type(item.value) is int for item in literals[:-1])
        assert type(literals[-1].value) is float


def test_pattern_literals_stay_parseable_and_other_literals_retune():
    source = ('def f(x):\n    match x:\n'
              '        case {1: value}: return value * 1.0\n'
              '        case -1: return 2.0\n')
    proposals = []
    retune(source, lambda code: proposals.append(code) or 0, budget=30, seed=1)
    for code in proposals[1:]:
        compile(code, '<proposal>', 'exec')
        assert 'case {1: value}' in code
        assert 'case -1:' in code
    assert proposals[1] != source


@pytest.mark.parametrize('base, winner', [(float, 5.0), (int, 2**53 + 1)])
def test_numeric_subclass_scores_are_normalized(base, winner):
    class Score(base):
        def __gt__(self, other):
            raise AssertionError('comparison must use built-in scores')

    scores = iter([Score(winner), winner - 1])
    result = retune('x = 1', lambda _: next(scores), budget=2,
                    evolved_score=winner - 1)
    assert result.best_source == 'x = 1'
    assert type(result.best_score) is base
    assert result.best_score == winner
    assert result.evolved_better is False

    result = retune('x = 1', lambda _: winner - 1, budget=1,
                    evolved_score=Score(winner))
    assert result.evolved_better is True


def test_bool_and_nonfinite_subclass_scores_are_invalid():
    class Score(float):
        pass

    for invalid in (True, False, Score('nan'), Score('inf')):
        assert retune('x = 1', lambda _: invalid, budget=1).best_score is None
        with pytest.raises(ValueError):
            retune('x = 1', lambda _: 0, budget=1, evolved_score=invalid)


@pytest.mark.parametrize('sign', ['', '-'])
def test_integer_literals_beyond_float_range_are_tuned(sign):
    source = 'x = ' + sign + '0x1' + '0' * 256
    original = -(2**1024) if sign else 2**1024
    assert [item.value for item in extract_constants(source)] == [original]
    seen = []
    result = retune(source, lambda code: seen.append(code) or 0, budget=10)
    assert result.evaluations == len(seen) == 10
    assert seen[0] == source
    limit = int(float.fromhex('0x1.fffffffffffffp+1023'))
    values = [extract_constants(code)[0].value for code in seen[1:]]
    assert all(type(value) is int and -limit <= value <= limit for value in values)
    assert len(set(values)) > 1


def test_long_flat_sum_visits_every_literal_and_uses_budget():
    source = 'x = ' + '+'.join(['1'] * 1200)
    compile(source, '<seed>', 'exec')
    constants = extract_constants(source)
    assert [item.start for item in constants] == list(range(4, len(source), 2))
    seen = []
    result = retune(source, lambda code: seen.append(code) or 0, budget=3)
    assert result.evaluations == len(seen) == 3
    assert seen[0] == source
    assert len(set(seen)) == 3


@pytest.mark.parametrize('inner', ['1', '\n # keep grouping\n 1\n', '1 + 1'])
@pytest.mark.parametrize('suffix', ['', ' ** n'])
def test_proposals_compile_at_parenthesis_limit(inner, suffix):
    source = 'x = ' + '(' * 200 + inner + ')' * 200 + suffix
    seen = []
    retune(source, lambda code: seen.append(code) or 0, budget=3, seed=6)
    assert seen[0] == source
    assert len(set(seen)) == 3
    for code in seen:
        compile(code, '<proposal>', 'exec')
    assert any('-' in code for code in seen)


def test_replacements_preserve_keyword_boundary_and_attribute_precedence():
    source = 'def f(): return.5 + 1 .imag'
    seen = []
    retune(source, lambda code: seen.append(code) or 0, budget=2, seed=2)
    expression = ast.parse(seen[1]).body[0].body[0].value
    assert isinstance(expression.left, ast.Constant)
    assert isinstance(expression.right, ast.Attribute)
    assert isinstance(expression.right.value, ast.UnaryOp)


@pytest.mark.parametrize('inner, seed', [('1 ** n', 6), ('0x1.imag', 6), ('1.0 ** n', 1)])
def test_bare_base_at_nesting_limit_still_retunes(inner, seed):
    source = 'x = ' + '(' * 200 + inner + ')' * 200
    seen = []
    retune(source, lambda code: seen.append(code) or 0, budget=3, seed=seed)
    assert len(seen) == 3
    assert seen[0] == source
    for code in seen:
        compile(code, '<proposal>', 'exec')
    assert any(extract_constants(code)[0].value != 1 for code in seen[1:])


def test_grouping_depends_on_sign_and_local_depth():
    source = '# (\nē = [' + '(' * 198 + '0x1.imag' + ')' * 198 + ']'
    seen = []
    retune(source, lambda code: seen.append(code) or 0, budget=3, seed=6)
    assert '3 .imag' in seen[1]
    assert '(-1).imag' in seen[2]
    for code in seen:
        compile(code, '<proposal>', 'exec')


@pytest.mark.parametrize('depth', [198, 199])
def test_fstring_power_base_near_nesting_limit(depth):
    source = '# (\né = f"{' + '(' * depth + '1 ** n' + ')' * depth + '}"'
    seen = []
    retune(source, lambda code: seen.append(code) or 0, budget=3, seed=6)
    assert len(seen) == 3
    assert seen[0] == source
    for code in seen:
        compile(code, '<proposal>', 'exec')
    assert any(code != source for code in seen[1:])
    if depth == 198:
        assert '(-1) ** n' in seen[2]
