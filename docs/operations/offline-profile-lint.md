# Fictional offline profile lint

This independent engineering example validates an inert JSON document. It does not
configure LibreEvolve, inspect a real host or security controls, launch a job, or
verify deployment readiness. Distributed execution, workers, providers and actual
security capabilities are unavailable and are not represented by this format.

The only supported fields are `format: fictional-profile-v1`, `host:
fictional-local`, and `security: no-execution`. Unknown fields, duplicate keys,
other values and malformed JSON are rejected. A trusted SHA-256 must identify the
exact input bytes; a digest supplied alongside untrusted input does not establish
provenance. For the included fictional fixture, obtain its digest independently:

```sh
sha256sum tests/fixtures/offline_profiles/local.json
python -m libreevolve.offline_profile_lint tests/fixtures/offline_profiles/local.json --sha256 <trusted-digest>
```

The command exits nonzero on a mismatch or unsupported document. A successful
result only means the bytes match the digest and this fictional contract.

For real pre-launch config lint under named run profiles, see
[alphaevolve_deployment.md](alphaevolve_deployment.md).
