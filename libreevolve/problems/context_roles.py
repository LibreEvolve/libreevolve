"""Roles supported for context sources."""

CONTEXT_SOURCE_ROLES = frozenset({
    "human_instructions", "equations", "code_snippets", "literature_pdfs",
    "background_references",
})


def context_role_limits(
    roles: list[str], max_chars: dict[str, int], max_estimated_tokens: dict[str, int]
) -> dict[str, int]:
    """Validate the shared Config/sampler policy and return effective text caps."""
    if not isinstance(roles, list) or any(
        not isinstance(role, str) or role not in CONTEXT_SOURCE_ROLES for role in roles
    ) or len(set(roles)) != len(roles):
        raise ValueError("explicit_context_roles must be a list of distinct context source roles")
    limits: dict[str, int] = {}
    for name, budgets, scale in (
        ("explicit_context_role_max_chars", max_chars, 1),
        ("explicit_context_role_max_estimated_tokens", max_estimated_tokens, 4),
    ):
        if not isinstance(budgets, dict):
            raise ValueError(f"{name} must be a mapping")
        for role, budget in budgets.items():
            if not isinstance(role, str) or role not in CONTEXT_SOURCE_ROLES:
                raise ValueError(f"{name} keys must be context source roles")
            if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
                raise ValueError(f"{name} values must be non-negative integers")
            chars = budget * scale
            limits[role] = min(limits.get(role, chars), chars)
    return limits
