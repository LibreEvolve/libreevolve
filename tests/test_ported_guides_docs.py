"""Check the architecture/configuration guides (#264) against the code on main.

Every CLI flag, ``Config`` field, default, module path and code-level name the
guides cite must exist, and the "not wired yet" labels must still be true.
Offline only: nothing here builds a backend or runs a candidate.
"""

from __future__ import annotations

import dataclasses
import importlib
import re
from pathlib import Path

import click
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
GUIDES = (
    "architecture.md",
    "backends.md",
    "configuration.md",
    "plugins.md",
    "problem-format.md",
    "archive-event-replay.md",
    "compute-budget.md",
    "compute-budget-config.md",
    "external-command-policy.md",
    "run-artifact-completeness.md",
)
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_FLAG = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")
_MODULE = re.compile(r"`(libreevolve(?:\.[A-Za-z_]\w*)+)(?::([A-Za-z_]\w*))?")
_PATH = re.compile(r"`((?:libreevolve|tests)/[\w./-]+\.py)`")
_CONFIG_ATTR = re.compile(r"`Config\.([a-z_]\w*)")
# Flags of the external ``codex exec`` command that backends.md describes;
# each must appear in the backend source instead of the LibreEvolve CLI.
_CODEX_EXEC_FLAGS = {"--model", "--sandbox", "--cd", "--json"}


def _read(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(f"\n{heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def _table_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if line.startswith("|") and not set(line) <= set("|-: "):
            rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
    return [row for row in rows if row[0] not in ("Field", "Flag", "Hook", "`type`", "Key",
                                                  "Module", "Concern", "Method",
                                                  "Config field")]


def _yaml_blocks(text: str) -> list[object]:
    return [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", text, re.S)]


def _cli_commands() -> dict[str, click.Command]:
    from libreevolve.cli import cli

    commands: dict[str, click.Command] = {}

    def walk(command: click.Command, path: tuple[str, ...]) -> None:
        if isinstance(command, click.Group):
            for name, child in command.commands.items():
                walk(child, path + (name,))
        else:
            commands[" ".join(path)] = command

    walk(cli, ())
    return commands


def _all_cli_flags() -> set[str]:
    flags: set[str] = set()
    for command in _cli_commands().values():
        for param in command.params:
            if isinstance(param, click.Option):
                flags.update(param.opts)
                flags.update(param.secondary_opts)
    return flags


def _config_fields() -> dict[str, dataclasses.Field]:
    from libreevolve.core.config import Config

    return {field.name: field for field in dataclasses.fields(Config)}


@pytest.mark.parametrize("name", GUIDES)
def test_guide_is_indexed_labelled_and_free_of_private_data(name):
    text = _read(name)
    assert f"]({name})" in _read("README.md"), name
    assert "engineering preview" in " ".join(text.lower().split()), name
    for private in ("libreevolve-experimental", "py -3.12", "/home/", "C:\\Users",
                    "Documents", "duet-", "@gmail", "ghp_", "lighthouse"):
        assert private not in text, (name, private)
    assert not re.search(r"(?<![A-Za-z])sk-[A-Za-z0-9]", text), name
    for claim in ("secure sandbox", "state-of-the-art", "reproduces alphaevolve",
                  "beats alphaevolve", "outperforms"):
        assert claim not in text.lower(), (name, claim)


@pytest.mark.parametrize("name", GUIDES)
def test_guide_links_and_cited_files_resolve(name):
    text = _read(name)
    for target in _LINK.findall(text):
        if "://" in target or target.startswith("#"):
            continue
        relative, _, anchor = target.partition("#")
        path = (DOCS / relative).resolve()
        assert path.is_file(), (name, target)
        if anchor and path.suffix == ".md":
            headings = {
                re.sub(r"[^a-z0-9 -]", "", line.lstrip("#").strip().lower()).replace(" ", "-")
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.startswith("#")
            }
            assert anchor in headings, (name, target)
    for rel in _PATH.findall(text):
        assert (ROOT / rel).is_file(), (name, rel)


@pytest.mark.parametrize("name", GUIDES)
def test_guide_module_and_symbol_references_import(name):
    for dotted, symbol in _MODULE.findall(_read(name)):
        if re.search(r"\.v\d+$", dotted):  # a schema name, not a module
            assert any(f'"{dotted}"' in p.read_text(encoding="utf-8")
                       for p in (ROOT / "libreevolve").rglob("*.py")), (name, dotted)
            continue
        parts = dotted.split(".")
        for cut in range(len(parts), 0, -1):
            try:
                obj = importlib.import_module(".".join(parts[:cut]))
            except ImportError:
                continue
            for attr in parts[cut:]:
                obj = getattr(obj, attr)
            break
        else:  # pragma: no cover - the loop always imports ``libreevolve``
            raise AssertionError(dotted)
        if symbol:
            assert hasattr(obj, symbol), (name, dotted, symbol)


@pytest.mark.parametrize("name", GUIDES)
def test_guide_cli_flags_exist(name):
    flags = _all_cli_flags()
    codex_source = (ROOT / "libreevolve/llm/codex_cli.py").read_text(encoding="utf-8")
    for flag in set(_FLAG.findall(_read(name))):
        if flag in flags:
            continue
        assert flag in _CODEX_EXEC_FLAGS and f'"{flag}"' in codex_source, (name, flag)


@pytest.mark.parametrize("name", GUIDES)
def test_guide_config_attributes_exist(name):
    from libreevolve.core.config import Config

    for attr in _CONFIG_ATTR.findall(_read(name)):
        assert attr in _config_fields() or callable(getattr(Config, attr, None)), (name, attr)


def test_configuration_field_tables_match_the_config_dataclass():
    fields = _config_fields()
    rows = _table_rows(_section(_read("configuration.md"), "## Fields"))
    documented = {row[0].strip("`"): row[1] for row in rows}
    assert set(documented) == set(fields)
    special = {
        "run_id": "a fresh `uuid4().hex`",
        "external_command_policy": "`default_external_command_policy()`",
    }
    for name, field in fields.items():
        if name in special:
            assert documented[name] == special[name], name
            continue
        default = field.default
        if default is dataclasses.MISSING:
            default = field.default_factory()
        assert documented[name] == f"`{default!r}`", name


def test_configuration_flag_table_matches_run_options():
    run = _cli_commands()["run"]
    by_flag = {opt: param for param in run.params if isinstance(param, click.Option)
               for opt in (*param.opts, *param.secondary_opts)}
    fields = _config_fields()
    rows = _table_rows(_section(_read("configuration.md"), "## CLI flags and fields"))
    from libreevolve.cli import _RUN_CONFIG_OVERRIDE_FIELDS

    covered = set()
    for flags_cell, field_cell in rows:
        flags = re.findall(r"`(-[-a-z]+)`", flags_cell)
        assert flags, flags_cell
        params = {by_flag[flag].name for flag in flags}
        assert len(params) == 1, flags_cell
        field = re.match(r"`(\w+)", field_cell).group(1)
        assert field in fields, field
        param = params.pop()
        if param in ("run_name", "overwrite"):
            continue
        assert param == field, (flags_cell, field)
        covered.add(field)
    assert covered == set(_RUN_CONFIG_OVERRIDE_FIELDS)


def test_configuration_allowed_values_match_the_cli_choices():
    from libreevolve import cli

    rows = {row[0]: row[1] for row in _table_rows(_section(_read("configuration.md"),
                                                           "## Allowed values"))}
    for field, choices in (
        ("parent_selection_strategy", cli.PARENT_SELECTION_STRATEGY_CHOICES),
        ("inspiration_strategy", cli.INSPIRATION_STRATEGY_CHOICES),
        ("mutation_mode", cli.MUTATION_MODE_CHOICES),
    ):
        assert re.findall(r"`(\w+)`", rows[f"`{field}`"]) == list(choices), field


def test_configuration_example_builds_a_valid_config():
    from libreevolve.core.config import Config

    (example,) = _yaml_blocks(_read("configuration.md"))
    config = Config(**example)
    assert config.max_generations == example["max_generations"]


def test_engineering_preview_refusals_are_documented_accurately():
    from libreevolve.core.config import Config, ConfigError

    for field in ("max_llm_tokens", "max_llm_cost_microusd"):
        with pytest.raises(ConfigError):
            Config(**{field: 1})
        assert f"`{field}`" in _read("configuration.md")
    with pytest.raises(ConfigError):
        Config(max_llm_calls=None)
    with pytest.raises(ConfigError):
        Config(backends=[{"type": "codex", "model": "gpt-5.6-luna",
                          "reasoning_effort": "low"}])


def test_backend_tables_match_the_registry():
    from libreevolve.llm.backend_registry import builtin_backend_registry

    registry = builtin_backend_registry()
    text = _read("backends.md")
    types = _table_rows(_section(text, "## Built-in types"))
    assert {row[0].strip("`") for row in types} == set(registry)
    for row in types:
        spec = registry[row[0].strip("`")]
        assert row[1] == f"`{spec['constructor']}`"
        extra = spec["optional_dependency"]
        assert row[2] == ("none" if extra is None else f"`{extra}`")
    keys = _table_rows(_section(text, "## Declaring backends"))
    assert {row[0].strip("`") for row in keys} == set(registry)
    for row in keys:
        spec = registry[row[0].strip("`")]
        documented = set(re.findall(r"`(\w+)`", row[1]))
        accepted = set(spec["constructor_fields"]) - {"model", "max_tokens"}
        assert documented == accepted, row[0]


def test_backend_retry_table_defaults_match_config():
    fields = _config_fields()
    for row in _table_rows(_section(_read("backends.md"), "## Selection, retries and fallback")):
        field = row[0].strip("`")
        assert field in fields, field
        match = re.search(r"default `([^`]+)`", row[1])
        if match:
            value = fields[field].default
            assert match.group(1) == str(value).lower(), field


def test_plugin_guide_matches_the_plugin_api():
    from libreevolve.plugins.base import PluginBase
    from libreevolve.plugins.registry import available_plugin_names, builtin_plugin_registry

    text = _read("plugins.md")
    documented = set(re.findall(r"^### `(\w+)`$", text, re.M))
    assert documented == set(builtin_plugin_registry())
    assert set(available_plugin_names()) == documented | {"entry_point"}
    for row in _table_rows(_section(text, "## Hook contract")):
        hook = re.match(r"`(\w+)\(", row[0]).group(1)
        assert callable(getattr(PluginBase, hook)), hook
    assert "plugins" not in _config_fields()


def test_problem_format_guide_matches_the_loader():
    from libreevolve.problems import loader
    from libreevolve.problems.problem_spec import (
        RESERVED_OBJECTIVE_NAMES,
        RESERVED_STAGE_NAMES,
        StageMode,
    )

    text = _read("problem-format.md")
    metric_keys = {row[0].strip("`") for row in _table_rows(_section(text, "## `metrics.yaml`"))}
    assert metric_keys == {"name", "direction", "primary", "bounds", "source", "weight"}
    for field in loader._METRICS_YAML_ROOT_FIELDS:
        assert f"`{field}`" in text
    for method in loader.FITNESS_AGGREGATION_METHODS:
        assert f"`{method}`" in text
    for mode in StageMode:
        assert f"`{mode.value}`" in text
    for name in (*RESERVED_STAGE_NAMES, *RESERVED_OBJECTIVE_NAMES):
        assert f"`{name}`" in text
    bin_packing = ROOT / "libreevolve/problems/examples/bin_packing"
    assert "def evaluate(code: str) -> dict:" in (bin_packing / "validate.py").read_text(
        encoding="utf-8")
    metrics = yaml.safe_load((bin_packing / "metrics.yaml").read_text(encoding="utf-8"))
    documented = _yaml_blocks(text)[0]["metrics"]
    for metric in documented:
        assert metric in metrics["metrics"], metric


def test_compute_budget_config_shape_is_the_normalized_default():
    from libreevolve.core.config import Config

    (block,) = _yaml_blocks(_read("compute-budget-config.md"))
    config = Config(compute_budget=block["compute_budget"])
    expected = dict(block["compute_budget"])
    expected["reservation_lease_seconds"] = float(expected["reservation_lease_seconds"])
    assert config.compute_budget == expected
    minimal = Config(compute_budget={"enabled": True}, run_id="run-42")
    assert minimal.compute_budget == expected


def test_external_command_policy_blocks_match_the_normalizer():
    from libreevolve.core.external_command_policy import (
        default_external_command_policy,
        normalize_external_command_policy,
    )

    default, example = _yaml_blocks(_read("external-command-policy.md"))
    assert default["external_command_policy"] == default_external_command_policy()
    normalized = normalize_external_command_policy(example["external_command_policy"])
    assert normalized["command_allowlist"] == ["cc", "gcc"]


def test_archive_replay_codes_and_schemas_exist():
    source = (ROOT / "libreevolve/core/archive_event_replay.py").read_text(encoding="utf-8")
    database = (ROOT / "libreevolve/core/database.py").read_text(encoding="utf-8")
    text = _read("archive-event-replay.md")
    errors = _section(text, "## Errors")
    codes = re.findall(r"`([a-z_]+)`", errors[errors.index("Codes include"):])
    assert len(codes) >= 10
    for code in codes:
        assert f'"{code}"' in source, code
    assert '"libreevolve.archive_admission_stream_commitment.v1"' in database
    assert '"libreevolve.archive_event_replay.v1"' in source


def test_run_artifact_completeness_matches_the_schema():
    from libreevolve.core.artifact_schema import RUN_ARTIFACT_NAMES

    text = _read("run-artifact-completeness.md")
    for name in RUN_ARTIFACT_NAMES:
        # Quarantine streams are described by pattern ("X_invalid.jsonl").
        base = name.replace("_invalid.jsonl", ".jsonl")
        if name != base and name != "manifest_invalid.jsonl":
            assert f"`{base}`" in text and "_invalid.jsonl" in text, name
            continue
        assert f"`{name}`" in text, name
    assert "evaluator_results_invalid.jsonl" not in RUN_ARTIFACT_NAMES
    loop = (ROOT / "libreevolve/core/loop.py").read_text(encoding="utf-8")
    assert '"libreevolve.run_artifact_bundle_report.v1"' in loop
    assert '"claim_ready": False' in loop
    for row in _table_rows(_section(text, "## The bundle report")):
        for field in re.findall(r"`(\w+)`", row[0]):
            assert f'"{field}"' in loop, field


def test_not_yet_wired_labels_are_still_true():
    """Update the guides when one of these components is wired into a run."""
    loop = (ROOT / "libreevolve/core/loop.py").read_text(encoding="utf-8")
    package = [p for p in (ROOT / "libreevolve").rglob("*.py") if "__pycache__" not in p.parts]
    sources = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in package}
    assert "resource_budget=" not in loop
    assert "warm_worker_pool=" not in loop
    assert ".compute_budget" not in loop
    callers = [path for path, text in sources.items()
               if "install_external_command_policy" in text
               and path != "libreevolve/core/external_command_policy.py"]
    assert callers == []
    restore_users = [path for path, text in sources.items()
                     if re.search(r"(from|import) libreevolve\.core(\.runtime_restore|"
                                  r" import [^\n]*\bruntime_restore\b)", text)
                     and path != "libreevolve/core/runtime_restore.py"]
    # Wired only through the opt-in ``resume --restore-runtime-from-manifest``.
    assert sorted(restore_users) == ["libreevolve/cli.py", "libreevolve/core/loop.py"]
    cli = sources["libreevolve/cli.py"]
    assert "--restore-runtime-from-manifest" in cli
    assert "runtime_restore: RuntimeRestorePlan | None = None" in loop
    architecture = _read("architecture.md")
    unwired = _section(architecture, "## Built but not wired into a run")
    assert "runtime_restore" not in unwired
    assert "--restore-runtime-from-manifest" in architecture
    # Momentum backtracking is wired through its opt-in config mapping and the
    # evolve() keyword; no CLI flag selects it yet.
    assert "momentum_backtracking: MomentumBacktrackingPolicy | None = None" in loop
    assert "momentum_backtracking: dict | None = None" in sources["libreevolve/core/config.py"]
    assert "backtracking.py" not in unwired
    assert "momentum_backtracking=policy" in architecture
    assert "No CLI flag selects it yet" in architecture
    assert "momentum_backtracking" not in cli
    assert "not yet reachable" not in _read("archive-event-replay.md")
    for path, text in sources.items():
        if path.startswith("libreevolve/cli") or path == "libreevolve/alpha.py":
            assert "archive_event_replay" not in text, path
    for name in ("architecture.md", "compute-budget.md", "compute-budget-config.md"):
        assert "not wired" in _read(name).lower() or "not yet" in _read(name).lower(), name


def test_role_route_section_matches_the_router():
    from libreevolve.core.config import Config
    from libreevolve.llm import role_routing

    text = _read("backends.md")
    section = _section(text, "## Per-role routes")
    keys = {row[0].strip("`") for row in _table_rows(section)}
    assert keys == set(role_routing._ROUTE_FIELDS)
    for role in role_routing.ROUTABLE_ROLES:
        assert f"`{role}`" in section, role
    (block,) = [b for b in _yaml_blocks(section)]
    config = Config(**block)
    assert set(config.llm_role_routes) == set(block["llm_role_routes"])
    # "Nothing calls the critique role yet": update the guide when this changes.
    for path in (ROOT / "libreevolve").rglob("*.py"):
        if path.name == "role_routing.py" or "__pycache__" in path.parts:
            continue
        assert 'role="critique"' not in path.read_text(encoding="utf-8"), path
