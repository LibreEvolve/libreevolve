from pathlib import Path

from libreevolve.core.prompt import PromptSampler, _render_program_files_with_metadata
from libreevolve.core.repo_compressor import summarize_python
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def problem():
    return Problem(name="fixture", task_description="Improve main", metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}], primary_metric="score", primary_bounds=(0.0, 1.0), validate_path=Path("validate.py"), initial_programs=["pass"], problem_dir=Path("."))


def test_ast_summary_is_bounded_deterministic_and_never_executes(tmp_path):
    source = '''import os\nfrom pkg import thing\nos.system("do not run")\n@decorate(1)\nclass Service(Base):\n    """''' + 'd' * 1000 + '''"""\n    value: int = dangerous()\n    @staticmethod\n    async def run(x: str = "a") -> int:\n        """Return a result."""\n        return dangerous()\n'''
    result = summarize_python(source)
    assert result == summarize_python(source)
    assert 'from pkg import thing' in result
    assert '@decorate(1)' in result and 'class Service(Base)' in result
    assert 'async def run(x: str=' in result and '-> int' in result
    assert 'value: int' in result and 'Return a result.' in result
    assert 'dangerous()' not in result and 'os.system' not in result
    assert len(result) < 800
    assert summarize_python('def broken(') is None


def test_large_workspace_budget_filters_and_preserves_workspace():
    primary = 'def main():\n    return 42\n'
    sibling = 'from sibling import Helper\n\nclass Helper:\n    def compute(self, x: int) -> str:\n        """Compute a value."""\n' + ''.join(f'        x += {i}  # implementation detail\n' for i in range(350)) + '        return str(x)\n'
    files = {'main.py': primary, 'a.py': sibling, 'b.py': sibling.replace('Helper', 'Other'), 'excluded.py': 'EXCLUDED_SENTINEL = 1\n' + sibling}
    parent = Program(id='parent', files=files, primary_file='main.py', fitness=1)
    before = dict(parent.workspace().files)
    template = '{parent_code}\n{task}\n{mutation_instructions}'
    unbounded = PromptSampler().build(parent, [], problem(), extra_context="", template=template, context_policy={'parent_code_excluded_terms': ['EXCLUDED_SENTINEL']})
    sampler = PromptSampler(max_prompt_chars=5000, protected_notices=('Protected notice',))
    prompt = sampler.build(parent, [], problem(), extra_context="", template=template, context_policy={'parent_code_excluded_terms': ['EXCLUDED_SENTINEL']})
    assert len(prompt) < len(unbounded) * .4
    assert len(prompt) <= 5000 and 'Protected notice' in prompt
    assert 'def compute(self, x: int) -> str' in prompt and 'from sibling import Helper' in prompt
    assert 'return 42' in prompt and 'EXCLUDED_SENTINEL' not in prompt
    assert prompt.index('path=a.py') < prompt.index('path=b.py')
    assert parent.workspace().files == before == files
    assert sampler.build(parent, [], problem(), extra_context="", template=template, context_policy={'parent_code_excluded_terms': ['EXCLUDED_SENTINEL']}) == prompt


def test_small_and_fallback_and_caps():
    files = {'main.py': 'x = 1\n', 'bad.py': 'def broken(\n', 'note.txt': 'plain text'}
    parent = Program(id='parent', files=files, primary_file='main.py', fitness=1)
    a, _ = _render_program_files_with_metadata(parent)
    b = PromptSampler(max_prompt_chars=10000).build(parent, [], problem(), extra_context="", template='{parent_code}\n{task}\n{mutation_instructions}')
    assert a in b
    c, meta = _render_program_files_with_metadata(parent, compress_siblings=True, max_chars_by_path={'bad.py': 5})
    assert 'plain text' in c and 'broken' not in c
    assert next(x for x in meta['content_policy'] if x['path'] == 'bad.py')['rendered_chars'] <= 5


def test_priority_caps_and_fallback_after_filtering():
    body = 'def api(x: int) -> str:\n' + '    x += 1\n' * 100 + '    return str(x)\n'
    parent = Program(id='p', files={'main.py': 'main = 1', 'focus.py': body, 'sib.py': body, 'bad.py': 'def bad(\n', 'note.txt': 'raw contents'}, primary_file='main.py', fitness=1)
    rendered, meta = _render_program_files_with_metadata(parent, selected_paths=['focus.py', 'sib.py', 'bad.py', 'note.txt'], compress_siblings=True, max_chars_by_path={'sib.py': 80})
    assert 'x += 1' in rendered
    assert 'def bad(' in rendered and 'raw contents' in rendered
    assert 'main.py' in meta['omitted_paths']
    assert next(x for x in meta['content_policy'] if x['path'] == 'sib.py')['rendered_chars'] <= 80
    assert parent.files['sib.py'] == body


def test_exact_token_budget_and_small_workspace_with_large_context():
    body = 'def api(x: int) -> str:\n' + '    x += 1\n' * 300 + '    return str(x)\n'
    parent = Program(id='p', files={'main.py': 'main = 1', 'sibling.py': body}, primary_file='main.py', fitness=1)
    counter = lambda text: len(text)
    sampler = PromptSampler(max_prompt_estimated_tokens=2000, prompt_token_counter=counter, protected_notices=('notice',))
    prompt = sampler.build(parent, [], problem(), extra_context='', template='{parent_code}\n{task}\n{mutation_instructions}')
    assert len(prompt) <= 2000 and 'def api(x: int) -> str' in prompt and 'notice' in prompt
    small = Program(id='small', files={'main.py': 'main = 1', 'sibling.py': 'def api():\n    return 2\n'}, primary_file='main.py', fitness=1)
    sampler = PromptSampler(max_prompt_chars=2000)
    prompt = sampler.build(small, [], problem(), extra_context='z' * 3000, template='{parent_code}\n{extra_context}\n{task}\n{mutation_instructions}')
    assert 'return 2' in prompt and 'AST summary' not in prompt
