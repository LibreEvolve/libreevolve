"""Declared stochastic prompt-alternative distributions (AE-M06, #321).

A config or problem declares named ``[[prompt:name]]`` markers, each with a
list of weighted alternative fragments. An alternative is either inline text or
an external file under the problem directory. File alternatives are resolved
once, before validation, into ``text`` plus ``source_path`` and
``source_sha256`` provenance. The prompt validator rejects any declaration
whose text no longer matches its recorded hash.

Weights must be finite and non-negative, and they must not all be zero. A
zero-weight alternative stays declared, for provenance, but is never drawn.

Each draw consumes exactly one ``rng.random()`` value from the caller's
random source. In a run that source is the run-local RNG, and the runtime
checkpoint snapshots its state, so resume and replay draw the same
alternatives. A template without markers draws nothing, so its RNG stream and
its rendered bytes are unchanged.

This module is an engineering reconstruction of the stochastic prompt
formatting described in AlphaEvolve (arXiv 2506.13131, sections 2.2-2.3). It
does not claim parity with Google internals.
"""

from __future__ import annotations

import hashlib
import math
import random
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from libreevolve.core.evidence_partition import HeldOutIsolationError, require_public_paths
from libreevolve.core.prompt_context_policy import PromptTemplateError

PROMPT_ALTERNATIVE_SELECTION_SCHEMA = "libreevolve.prompt_alternative_selection.v1"
PROMPT_ALTERNATIVE_MAX_FILE_BYTES = 64 * 1024

_MARKER_RE = re.compile(r"\[\[prompt:([A-Za-z][A-Za-z0-9_-]{0,63})\]\]")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class PromptVariantError(PromptTemplateError):
    """Raised for an invalid, ambiguous or tampered prompt-alternative declaration."""


def text_sha256(text: str) -> str:
    """Return the SHA-256 of ``text`` encoded as UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_alternative_weight(label: str, value: object) -> float:
    """Return ``value`` as a float, rejecting bools, non-numbers, NaN, inf and negatives."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PromptVariantError(f"{label} must be a finite non-negative number")
    try:
        weight = float(value)
    except OverflowError as exc:
        raise PromptVariantError(f"{label} must be a finite non-negative number") from exc
    if not math.isfinite(weight) or weight < 0.0:
        raise PromptVariantError(f"{label} must be a finite non-negative number")
    return weight


def validate_alternative_weights(label: str, weights: Sequence[object]) -> tuple[float, ...]:
    """Validate a whole weight vector: each weight valid, total finite and positive."""
    if isinstance(weights, (str, bytes)) or not isinstance(weights, Sequence) or not weights:
        raise PromptVariantError(f"{label} must be a non-empty list of weights")
    normalized = tuple(
        validate_alternative_weight(f"{label}[{index}]", weight)
        for index, weight in enumerate(weights)
    )
    try:
        total = math.fsum(normalized)
    except OverflowError:
        total = math.inf
    if not math.isfinite(total):
        raise PromptVariantError(f"{label} weights must have a finite sum")
    if total <= 0.0:
        raise PromptVariantError(f"{label} weights must not all be zero")
    return normalized


def normalized_probabilities(weights: Sequence[float]) -> tuple[float, ...]:
    """Return ``weights`` scaled to sum to one, after strict validation."""
    validated = validate_alternative_weights("weights", weights)
    total = math.fsum(validated)
    return tuple(weight / total for weight in validated)


def weighted_choice_index(weights: Sequence[float], rng: random.Random) -> int:
    """Draw one index in proportion to ``weights`` using one ``rng.random()``.

    Zero-weight entries are never returned, including on the float-rounding
    fallback, which returns the last positive-weight index.
    """
    working_weights = validate_alternative_weights("weights", weights)
    total = math.fsum(working_weights)
    if total < sys.float_info.min:
        # Scale by a power of two so subnormal spacing does not round the
        # threshold onto a cumulative weight boundary.
        working_weights = tuple(weight / sys.float_info.min for weight in working_weights)
        total /= sys.float_info.min
    threshold = rng.random() * total
    cumulative = 0.0
    for index, weight in enumerate(working_weights):
        cumulative += weight
        if weight > 0.0 and threshold < cumulative:
            return index
    return max(index for index, weight in enumerate(working_weights) if weight > 0.0)


def _safe_relative_path(label: str, value: object) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PromptVariantError(f"{label} must be a non-empty relative path")
    if "\\" in value:
        raise PromptVariantError(f"{label} must use '/' separators")
    path = PurePosixPath(value)
    if path.is_absolute() or re.match(r"^[A-Za-z]:", value):
        raise PromptVariantError(f"{label} must be relative to the problem directory")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise PromptVariantError(f"{label} must not contain empty, '.' or '..' segments")
    return path


def load_prompt_alternative_file(
    base_dir: Path | str,
    relative_path: object,
    *,
    expected_sha256: object | None = None,
    label: str = "prompt alternative",
) -> dict[str, str]:
    """Read one UTF-8 alternative file under ``base_dir`` with hash provenance.

    The hash covers the raw file bytes, which equal the UTF-8 encoding of the
    returned text because decoding is strict and newlines are not translated.
    A declared ``expected_sha256`` that does not match fails closed.
    """
    rel = _safe_relative_path(f"{label}.path", relative_path)
    root = Path(base_dir).resolve()
    candidate = root.joinpath(*rel.parts)
    for current in [candidate, *candidate.parents]:
        if current == root:
            break
        if current.is_symlink():
            raise PromptVariantError(f"{label}.path must not traverse links")
    resolved = candidate.resolve()
    if root != resolved and root not in resolved.parents:
        raise PromptVariantError(f"{label}.path escapes the problem directory")
    try:
        require_public_paths(root, [resolved], label="prompt alternative")
    except HeldOutIsolationError:
        raise PromptVariantError(
            "prompt alternative path must not resolve into the held-out partition"
        ) from None
    if not resolved.is_file():
        raise PromptVariantError(f"{label}.path {rel.as_posix()!r} is not a file")
    if resolved.stat().st_size > PROMPT_ALTERNATIVE_MAX_FILE_BYTES:
        raise PromptVariantError(
            f"{label}.path exceeds {PROMPT_ALTERNATIVE_MAX_FILE_BYTES} bytes"
        )
    raw = resolved.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PromptVariantError(f"{label}.path is not valid UTF-8") from exc
    if not text:
        raise PromptVariantError(f"{label}.path is empty")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or not _SHA256_RE.fullmatch(expected_sha256):
            raise PromptVariantError(f"{label}.sha256 must be 64 lowercase hex characters")
        if expected_sha256 != digest:
            raise PromptVariantError(
                f"{label}.path {rel.as_posix()!r} sha256 mismatch: declared "
                f"{expected_sha256}, found {digest}"
            )
    return {"text": text, "source_path": rel.as_posix(), "source_sha256": digest}


def resolve_prompt_alternative_sources(
    options: object,
    base_dir: Path | str,
) -> object:
    """Replace ``{"path": ..., "sha256"?: ..., "weight"?: ...}`` alternatives with text.

    Inline string and ``{"text": ...}`` alternatives pass through unchanged, so
    a declaration without file alternatives returns an equal mapping. Anything
    that is not a mapping of lists is returned as-is for the regular
    validator to reject.
    """
    if not isinstance(options, Mapping):
        return options
    resolved: dict[object, object] = {}
    for name, alternatives in options.items():
        if not isinstance(alternatives, list):
            resolved[name] = alternatives
            continue
        items: list[object] = []
        for index, alternative in enumerate(alternatives):
            if isinstance(alternative, Mapping) and "path" in alternative:
                label = f"prompt_format_options[{name!r}][{index}]"
                unsupported = sorted(
                    repr(key) for key in alternative if key not in {"path", "sha256", "weight"}
                )
                if unsupported:
                    raise PromptVariantError(
                        f"{label} file alternative has unsupported fields "
                        f"[{', '.join(unsupported)}]"
                    )
                loaded = load_prompt_alternative_file(
                    base_dir,
                    alternative["path"],
                    expected_sha256=alternative.get("sha256"),
                    label=label,
                )
                entry: dict[str, object] = dict(loaded)
                if "weight" in alternative:
                    entry["weight"] = alternative["weight"]
                items.append(entry)
            else:
                items.append(alternative)
        resolved[name] = items
    return resolved


def verify_alternative_provenance(label: str, text: str, source_sha256: object) -> str:
    """Fail closed when a resolved alternative's text no longer matches its hash."""
    if not isinstance(source_sha256, str) or not _SHA256_RE.fullmatch(source_sha256):
        raise PromptVariantError(f"{label}.source_sha256 must be 64 lowercase hex characters")
    actual = text_sha256(text)
    if actual != source_sha256:
        raise PromptVariantError(
            f"{label}.text does not match source_sha256 (tampered or stale alternative)"
        )
    return source_sha256


def selection_record(
    name: str,
    alternatives: Sequence[Mapping[str, object]],
    index: int,
    *,
    weight_source: str,
    occurrences: int,
) -> dict[str, object]:
    """Build the per-marker provenance record for one draw."""
    weights = [float(item["weight"]) for item in alternatives]
    probabilities = normalized_probabilities(weights)
    chosen = alternatives[index]
    text = str(chosen["text"])
    record: dict[str, object] = {
        "name": name,
        "choice_index": index,
        "weight": chosen["weight"],
        "weight_source": weight_source,
        "text_sha256": text_sha256(text),
        "occurrences": occurrences,
        "probability": probabilities[index],
        "alternative_count": len(alternatives),
    }
    if "source_path" in chosen:
        record["source_path"] = chosen["source_path"]
        record["source_sha256"] = chosen["source_sha256"]
    return record


def verify_selection_record(
    record: object,
    options: Mapping[str, Sequence[Mapping[str, object]]],
) -> None:
    """Check a stored selection record against the declared distribution.

    Rejects invalid counts, an unknown marker, an out-of-range or zero-weight
    choice, and a hash, weight or probability that no longer matches the
    declaration. Occurrences cannot be checked against a template here.
    """
    if not isinstance(record, Mapping):
        raise PromptVariantError("prompt alternative selection must be a mapping")
    name = record.get("name")
    if not isinstance(name, str) or name not in options:
        raise PromptVariantError(f"unknown prompt alternative marker {name!r}")
    alternatives = options[name]
    count = record.get("alternative_count")
    if isinstance(count, bool) or not isinstance(count, int) or count != len(alternatives):
        raise PromptVariantError(f"prompt alternative {name!r} alternative_count is invalid")
    occurrences = record.get("occurrences")
    if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences <= 0:
        raise PromptVariantError(f"prompt alternative {name!r} occurrences is invalid")
    index = record.get("choice_index")
    if isinstance(index, bool) or not isinstance(index, int) or not (
        0 <= index < len(alternatives)
    ):
        raise PromptVariantError(f"prompt alternative {name!r} choice_index out of range")
    if record.get("weight_source") != "prompt_format_options":
        # Overridden weights are verified by the caller that knows the policy.
        raise PromptVariantError(
            f"prompt alternative {name!r} uses policy weights; verify against that policy"
        )
    try:
        expected = selection_record(
            name,
            alternatives,
            index,
            weight_source="prompt_format_options",
            occurrences=0,
        )
    except OverflowError as exc:
        raise PromptVariantError(f"prompt alternative {name!r} weight is out of range") from exc
    for key in ("weight", "probability"):
        validate_alternative_weight(f"prompt alternative {name!r} {key}", record.get(key))
    if float(alternatives[index]["weight"]) <= 0.0:
        raise PromptVariantError(f"prompt alternative {name!r} chose a zero-weight entry")
    for key in ("text_sha256", "weight", "probability", "source_path", "source_sha256"):
        if record.get(key) != expected.get(key):
            raise PromptVariantError(
                f"prompt alternative {name!r} {key} does not match the declaration"
            )


def replay_prompt_alternative_selections(
    template: str,
    options: Mapping[str, Sequence[Mapping[str, object]]],
    rng: random.Random,
    *,
    draws: int,
) -> list[list[dict[str, object]]]:
    """Replay ``draws`` renders of ``template`` from ``rng`` without rendering prompts.

    Markers are drawn in first-occurrence order with one ``rng.random()`` each,
    matching ``render_prompt_format_options``, so the same seed or the same
    restored RNG state reproduces the same selections.
    """
    if isinstance(draws, bool) or not isinstance(draws, int) or draws < 0:
        raise PromptVariantError("draws must be a non-negative integer")
    names = _MARKER_RE.findall(template)
    unique = list(dict.fromkeys(names))
    missing = sorted(set(unique) - set(options))
    if missing:
        raise PromptVariantError(f"missing prompt alternatives for markers {missing}")
    replayed: list[list[dict[str, object]]] = []
    for _ in range(draws):
        selections = []
        for name in unique:
            alternatives = options[name]
            index = weighted_choice_index(
                [float(item["weight"]) for item in alternatives], rng
            )
            selections.append(
                selection_record(
                    name,
                    alternatives,
                    index,
                    weight_source="prompt_format_options",
                    occurrences=names.count(name),
                )
            )
        replayed.append(selections)
    return replayed


def choice_frequencies(
    selections: Sequence[Sequence[Mapping[str, object]]],
) -> dict[str, dict[int, int]]:
    """Count chosen indices per marker name across replayed or recorded draws."""
    counts: dict[str, dict[int, int]] = {}
    for draw in selections:
        for record in draw:
            name = str(record["name"])
            index = int(record["choice_index"])  # type: ignore[arg-type]
            per_name = counts.setdefault(name, {})
            per_name[index] = per_name.get(index, 0) + 1
    return {name: dict(sorted(per.items())) for name, per in sorted(counts.items())}


__all__ = [
    "PROMPT_ALTERNATIVE_MAX_FILE_BYTES",
    "PROMPT_ALTERNATIVE_SELECTION_SCHEMA",
    "PromptVariantError",
    "choice_frequencies",
    "load_prompt_alternative_file",
    "normalized_probabilities",
    "replay_prompt_alternative_selections",
    "resolve_prompt_alternative_sources",
    "selection_record",
    "text_sha256",
    "validate_alternative_weight",
    "validate_alternative_weights",
    "verify_alternative_provenance",
    "verify_selection_record",
    "weighted_choice_index",
]
