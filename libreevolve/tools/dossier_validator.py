"""Validate offline evidence pins and version-specific claim attributions.

The record has ``sources`` (id, version, file), a standard SHA256SUMS text
in ``checksums``, and ``claims`` (text, attributions). Each attribution has
source, version and a locator with kind (section, figure or table) and value.
File names are simple local names; bytes are supplied explicitly by the caller.
A matched digest establishes byte equality only, not authenticity or truth.
"""

from dataclasses import dataclass
import hashlib
import re
from typing import Mapping


_CHECKSUM = re.compile(r'([0-9a-fA-F]{64}) [ *]([^/\\\s\x00]+)')
_FILENAME = re.compile(r'[^/\\\s\x00]+')


@dataclass(frozen=True)
class ValidationResult:
    """Field diagnostics and the verification state of each usable pin."""

    diagnostics: tuple[str, ...]
    pins: dict[str, str]


def validate(data: object, fixture_bytes: Mapping[str, bytes] | None = None) -> ValidationResult:
    """Validate a dossier without reading files or making network requests."""
    errors: list[str] = []
    pins: dict[str, str] = {}

    def error(field: str, message: str) -> None:
        errors.append(f'{field}: {message}')

    def nonblank(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())

    if not isinstance(data, dict):
        return ValidationResult(('dossier: expected an object',), {})

    checksums: dict[str, str] = {}
    invalid_checksums: set[str] = set()
    manifest = data.get('checksums')
    if not isinstance(manifest, str) or not manifest.strip():
        error('checksums', 'expected a nonempty SHA256SUMS manifest')
    else:
        lines = manifest.split('\n')
        for index, line in enumerate(lines, 1):
            if index == len(lines) and not line:
                break  # A final LF terminates the preceding entry.
            if index < len(lines):
                line = line.removesuffix('\r')  # Accept CRLF, but not bare CR.
            match = _CHECKSUM.fullmatch(line)
            if not match or match.group(2) in ('.', '..'):
                error(f'checksums[{index}]', 'malformed SHA-256 entry')
                continue
            digest, name = match.groups()
            if name in checksums:
                invalid_checksums.add(name)
                error(f'checksums[{index}]', 'duplicate or conflicting filename')
            else:
                checksums[name] = digest.lower()

    sources = data.get('sources')
    if not isinstance(sources, list) or not sources:
        error('sources', 'expected a nonempty list')
        sources = []
    inventory: list[tuple[int, tuple[str, str] | None, str | None]] = []
    identity_counts: dict[tuple[str, str], int] = {}
    filename_counts: dict[str, int] = {}
    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            inventory.append((index, None, None))
            continue
        source_id, version, name = (source.get(key) for key in ('id', 'version', 'file'))
        identity = (source_id, version) if nonblank(source_id) and nonblank(version) else None
        valid_name = (name if isinstance(name, str) and _FILENAME.fullmatch(name)
                      and name not in ('.', '..') else None)
        inventory.append((index, identity, valid_name))
        if identity is not None:
            identity_counts[identity] = identity_counts.get(identity, 0) + 1
        if valid_name is not None:
            filename_counts[valid_name] = filename_counts.get(valid_name, 0) + 1

    ambiguous_identities = {
        identity for _, identity, name in inventory
        if identity is not None and name is not None and filename_counts[name] > 1
    }
    identities = set(identity_counts)
    seen_identities: set[tuple[str, str]] = set()
    seen_filenames: set[str] = set()
    for index, source in enumerate(sources):
        field = f'sources[{index}]'
        if not isinstance(source, dict):
            error(field, 'expected an object')
            continue
        source_id, version, name = (source.get(key) for key in ('id', 'version', 'file'))
        for key, value in (('id', source_id), ('version', version)):
            if not nonblank(value):
                error(f'{field}.{key}', 'expected a nonblank string')
        identity = (source_id, version) if nonblank(source_id) and nonblank(version) else None
        if identity is not None:
            if identity in seen_identities:
                error(field, 'duplicate source and version')
            seen_identities.add(identity)
        if not isinstance(name, str) or not _FILENAME.fullmatch(name) or name in ('.', '..'):
            error(f'{field}.file', 'expected a simple filename')
            continue
        if name in seen_filenames:
            error(f'{field}.file', 'filename already assigned to a source version')
        seen_filenames.add(name)
        pin_eligible = (identity is not None and identity_counts[identity] == 1
                        and filename_counts[name] == 1)
        if name not in checksums or name in invalid_checksums:
            error(f'{field}.file', 'missing or ambiguous checksum')
            continue
        status = 'unchecked'
        if fixture_bytes is not None and name in fixture_bytes:
            content = fixture_bytes[name]
            if not isinstance(content, bytes):
                error(f'{field}.file', 'fixture must be bytes')
            elif hashlib.sha256(content).hexdigest() == checksums[name]:
                status = 'matched'
            else:
                status = 'mismatch'
                error(f'{field}.file', 'checksum mismatch')
        if pin_eligible:
            pins[name] = status

    claims = data.get('claims')
    if not isinstance(claims, list) or not claims:
        error('claims', 'expected a nonempty list')
        claims = []
    for index, claim in enumerate(claims):
        field = f'claims[{index}]'
        if not isinstance(claim, dict):
            error(field, 'expected an object')
            continue
        if not nonblank(claim.get('text')):
            error(f'{field}.text', 'expected a nonblank string')
        attributions = claim.get('attributions')
        if not isinstance(attributions, list) or not attributions:
            error(f'{field}.attributions', 'expected a nonempty list')
            continue
        for position, attribution in enumerate(attributions):
            path = f'{field}.attributions[{position}]'
            if not isinstance(attribution, dict):
                error(path, 'expected an object')
                continue
            source_id, version = attribution.get('source'), attribution.get('version')
            if not nonblank(source_id):
                error(f'{path}.source', 'expected a nonblank string')
            if not nonblank(version):
                error(f'{path}.version', 'expected a nonblank string')
            elif nonblank(source_id):
                identity = (source_id, version)
                if identity in ambiguous_identities or identity_counts.get(identity, 0) > 1:
                    error(f'{path}.version', 'source and version are ambiguous')
                elif identity not in identities:
                    error(f'{path}.version', 'source and version do not resolve')
            locator = attribution.get('locator')
            if not isinstance(locator, dict):
                error(f'{path}.locator', 'expected an object')
                continue
            if locator.get('kind') not in ('section', 'figure', 'table'):
                error(f'{path}.locator.kind', 'expected section, figure or table')
            if not nonblank(locator.get('value')):
                error(f'{path}.locator.value', 'expected a nonblank string')
    return ValidationResult(tuple(errors), pins)
