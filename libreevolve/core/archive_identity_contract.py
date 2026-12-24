"""Validate fictional archive metadata; no runtime archive operations occur here."""

import hashlib
import json
import re

_ID = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def identity_digest(record):
    """Digest the canonical identity fields (not the promotion declaration)."""
    identity = {k: record[k] for k in ("id", "role", "parent_id")}
    data = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def validate_archive(records):
    """Reject ambiguous identities, cross-role lineage and unmatched declarations.

    Inputs are declarations only: a digest is an integrity check, not proof of
    an evaluation, authorization, or a promotion. Parents must precede children.
    """
    if not isinstance(records, list) or not records:
        raise ValueError("records must be a nonempty list")
    seen = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"id", "role", "parent_id", "identity_sha256", "promotion"}:
            raise ValueError("invalid record fields")
        ident, role, parent = record["id"], record["role"], record["parent_id"]
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in seen:
            raise ValueError("invalid or duplicate identity")
        if role not in ("meta", "candidate"):
            raise ValueError("invalid role")
        if parent is not None and (not isinstance(parent, str) or parent not in seen or seen[parent] != role):
            raise ValueError("parent must be an earlier identity of the same role")
        digest = record["identity_sha256"]
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest) or digest != identity_digest(record):
            raise ValueError("identity digest mismatch")
        promotion = record["promotion"]
        if promotion is not None:
            if not isinstance(promotion, dict) or set(promotion) != {"subject_id", "identity_sha256", "evidence_id"}:
                raise ValueError("invalid promotion declaration")
            evidence = promotion["evidence_id"]
            if (promotion["subject_id"] != ident or promotion["identity_sha256"] != digest
                    or not isinstance(evidence, str) or not _ID.fullmatch(evidence)):
                raise ValueError("promotion declaration does not match identity")
        seen[ident] = role
