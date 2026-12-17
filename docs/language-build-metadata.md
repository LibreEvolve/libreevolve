# Declared language and build input metadata

This document describes a portable **declaration**, not a build or execution
contract. It records what a producer claims about an input and its language. It
does not select a toolchain, invoke a compiler, execute a program, or establish
that a build succeeded. Consumers must apply their own validation and trust
policy; these fields alone do not authenticate a producer or prove provenance.

A declaration consists of the following fields:

| Field | Meaning |
| --- | --- |
| `schema` | The literal `language-build-input/v1`. |
| `language.family` | A nonempty, case-sensitive identifier for the declared language family, such as `python` or `c`. It is a claim, not language detection. |
| `language.version` | A nonempty version identifier as supplied by the producer; it need not identify a specific implementation. |
| `input.digest.algorithm` | The literal `sha256`. |
| `input.digest.value` | Exactly 64 lowercase hexadecimal characters: the SHA-256 digest of the input bytes. |
| `input.media_type` | A nonempty media type describing those bytes. |
| `provenance.version` | A nonempty producer-supplied revision or release identifier for the input. |
| `provenance.kind` | `revision`, `release`, or `other`, describing the identifier's meaning. |

The digest identifies exact bytes, not a file path or a normalized text
representation. A declaration covers one byte sequence; a multi-file input
must first have an independently specified representation. The version field
is an opaque claim and is not a substitute for the digest. Do not put secrets,
private paths, or personal data in declarations. If origin, licensing, or
integrity matters, verify it through a separate trusted process.

For interoperable consumers, reject missing, empty, malformed, or unknown
required values rather than guessing. A consumer checking input identity must
hash the supplied bytes and reject a mismatch. Preserve the declared version
verbatim; do not infer a compiler version from it. Additional fields should
not change the meaning of these fields, and consumers should explicitly define
whether they accept extensions. A future incompatible interpretation requires
a new schema identifier.

For example, a fictional declaration of an empty input can be represented as:

```json
{
  "schema": "language-build-input/v1",
  "language": {"family": "python", "version": "3.12"},
  "input": {
    "digest": {
      "algorithm": "sha256",
      "value": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    },
    "media_type": "text/plain"
  },
  "provenance": {"kind": "revision", "version": "example-revision"}
}
```

The example is metadata only. It does not demonstrate a working Python program,
a toolchain, a build log, artifact preservation, or reproducibility. A non-Python
family can be declared using the same fields without changing their meaning.
