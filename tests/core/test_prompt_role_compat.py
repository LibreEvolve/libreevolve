"""Offline coverage for configured prompt identity and template validation."""

import subprocess
import sys

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.meta_prompt import semantic_template_key
from libreevolve.core.prompt import validate_prompt_variants


TEMPLATE = (
    "Improve {task}.\n{parent_code}\n{mutation_instructions}\n"
    "{parent_feedback}\n{inspirations}"
)


@pytest.mark.parametrize("policy", ["compatibility", "alphaevolve"])
@pytest.mark.parametrize(
    "variant",
    [TEMPLATE, "  " + TEMPLATE.upper().replace("{TASK}", "{task}")
     .replace("{PARENT_CODE}", "{parent_code}")
     .replace("{MUTATION_INSTRUCTIONS}", "{mutation_instructions}")
     .replace("{PARENT_FEEDBACK}", "{parent_feedback}")
     .replace("{INSPIRATIONS}", "{inspirations}") + "  ",
     TEMPLATE + "\n<!-- editor note -->",
     TEMPLATE + "\n<!-- editor\nnote -->"],
)
def test_config_rejects_equivalent_variants(policy, variant):
    with pytest.raises(ConfigError) as error:
        Config(prompt_variants=[TEMPLATE, TEMPLATE + " distinct", variant],
               prompt_variant_semantic_policy=policy)
    message = str(error.value)
    assert "[0]" in message and "[2]" in message
    assert TEMPLATE not in message


@pytest.mark.parametrize("policy", ["compatibility", "alphaevolve"])
def test_distinct_variants_are_preserved(policy):
    variants = [TEMPLATE + "\n# Heading\n<!-- keep this -->", TEMPLATE + "\n# Other heading"]
    config = Config(prompt_variants=variants, prompt_variant_semantic_policy=policy)
    assert config.prompt_variants == variants
    assert validate_prompt_variants(variants, semantic_policy=policy) == variants


@pytest.mark.parametrize("addition", [
    "\n# Heading", "\n    <!-- code sample -->", "\n```html\n<!-- code sample -->\n```",
    "\n```html\n```not a closing fence\n<!-- code sample -->\n```",
    "\nText <!-- inline -->", "\n<!-- {parent_code} -->",
    "\n<!-- [[prompt:tone]] -->", "\n<!-- unfinished",
])
def test_meaningful_content_is_not_removed(addition):
    assert semantic_template_key(TEMPLATE) != semantic_template_key(TEMPLATE + addition)


def test_context_policy_remains_part_of_identity():
    assert semantic_template_key(TEMPLATE) != semantic_template_key(
        TEMPLATE + "\n<!-- note -->", {"inspiration_sample_count": 1}
    )


@pytest.mark.parametrize("bad", ["{", "{unknown}", "{}", "{task.attr}"])
def test_malformed_placeholders_are_validated_before_deduplication(bad):
    with pytest.raises(ConfigError, match=r"variants\[1\]"):
        Config(prompt_variants=[TEMPLATE, TEMPLATE + "\n<!-- " + bad + " -->"])


def test_role_and_policy_requirements_still_apply():
    with pytest.raises(ConfigError, match="missing required"):
        Config(prompt_variants=["no task here"])
    with pytest.raises(ConfigError, match="AlphaEvolve"):
        Config(prompt_variants=["{task}"], prompt_variant_semantic_policy="alphaevolve")
    assert Config(prompt_variants=["{task}"], prompt_variant_semantic_policy="compatibility")


@pytest.mark.parametrize("module", ["libreevolve.core.prompt", "libreevolve.core.meta_prompt", "libreevolve.core.config"])
def test_fresh_imports(module):
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True)
