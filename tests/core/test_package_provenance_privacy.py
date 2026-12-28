import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from libreevolve.core import provenance


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def assert_private(record):
    serialized = json.dumps(record).lower()
    for fragment in ("private.example", "alice", "secretuser", "projectdir", "s3cr3t"):
        assert fragment not in serialized


def test_freeze_snapshot_redacts_references_and_keeps_pins(monkeypatch):
    lines = [
        "normal-package==1.2.3",
        "other_pkg===1.0+local",
        "thing @ https://secretuser:s3cr3t@private.example/projectdir/pkg.whl",  # pragma: allowlist secret
        "-e /home/alice/projectdir",
        r"-e C:\Users\alice\projectdir",
        "git+https://private.example/projectdir/repo.git#egg=thing",
        "name @ file:///home/alice/projectdir/" + "x" * 2000,
        "longpackage==" + "1" * 2000,
    ]
    raw = "\n".join(lines) + "\n"
    monkeypatch.setattr(provenance.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=raw, stderr=""))
    first = provenance._pip_freeze_snapshot()
    assert first == provenance._pip_freeze_snapshot()
    assert first["stdout_sha256"] == digest(raw)
    assert first["hash_scope"] == "raw_pip_freeze_stdout_text_v1"
    assert [r["line"] for r in first["lines"][:2]] == lines[:2]
    assert not first["lines"][0]["line_redacted"]
    for i in range(2, 7):
        assert first["lines"][i]["line_redacted"]
        assert first["lines"][i]["line_hash"] == digest(lines[i])
    assert first["lines"][-1]["line_truncated"]
    assert_private(first)


@pytest.mark.parametrize("pin", [
    "tiktoken==0.7.0",
    "my-secret===1.0+local",
    "some_password==2.0",
    "example-api-key==3.1",
])
def test_freeze_keeps_pins_with_assignment_like_names(pin):
    record = provenance._pip_freeze_line_record(pin)
    assert record == {"line": pin, "line_hash": digest(pin), "line_redacted": False}


@pytest.mark.parametrize("line", [
    "token=s3cr3t",  # pragma: allowlist secret
    "ghp_" + "a" * 20 + "==1.0",
    "tiktoken==1.0+ghp_" + "b" * 20,
])
def test_freeze_masks_assignments_and_secrets_in_pin_fields(line):
    record = provenance._pip_freeze_line_record(line)
    assert record["line"] == "[REDACTED]"
    assert record["line_secret_redacted"] and record["line_redacted"]
    assert record["line_hash"] == digest(line)


def test_freeze_snapshot_masks_version_exceeding_integer_limit(monkeypatch):
    pin = "large==" + "1" * 5000
    raw = f"{pin}\nnormal==1.2.3\n"
    result = SimpleNamespace(returncode=0, stdout=raw, stderr="")
    monkeypatch.setattr(provenance.subprocess, "run", lambda *a, **kw: result)

    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(4300)
        snapshot = provenance._pip_freeze_snapshot()
    finally:
        sys.set_int_max_str_digits(previous_limit)

    assert snapshot["stdout_sha256"] == digest(raw)
    masked, normal = snapshot["lines"]
    assert masked["line"] == "[REDACTED]"
    assert masked["line_redacted"] and masked["line_private_redacted"]
    assert masked["line_hash"] == digest(pin)
    assert normal["line"] == "normal==1.2.3"


def test_freeze_snapshot_masks_invalid_name_endings(monkeypatch):
    invalid = [f"internal.example{ending}==1.0" for ending in (".", "_", "-")]
    valid = ["a==1.0", "Z===2.0", "a._-z==1.0"]
    raw = "\n".join(invalid + valid) + "\n"
    result = SimpleNamespace(returncode=0, stdout=raw, stderr="")
    monkeypatch.setattr(provenance.subprocess, "run", lambda *a, **kw: result)

    snapshot = provenance._pip_freeze_snapshot()

    assert snapshot["stdout_sha256"] == digest(raw)
    for line, record in zip(invalid, snapshot["lines"][:len(invalid)]):
        assert record["line"] == "[REDACTED]"
        assert record["line_redacted"] and record["line_private_redacted"]
        assert record["line_hash"] == digest(line)
    for line, record in zip(valid, snapshot["lines"][len(invalid):]):
        assert record["line"] == line
        assert not record["line_redacted"]
        assert record["line_hash"] == digest(line)


def test_config_snapshot_hides_index_values_and_paths(monkeypatch):
    raw = "\n".join([
        "global.index-url='https://private.example/simple'",
        "global.extra-index-url='https://secretuser:s3cr3t@private.example/simple'",  # pragma: allowlist secret
        "global.find-links='/home/alice/projectdir'",
        r"global.cache-dir='C:\Users\alice\projectdir'",
        "global.timeout='30'",
    ]) + "\n"
    monkeypatch.setattr(provenance.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=raw, stderr=""))
    first = provenance._pip_config_snapshot()
    assert first == provenance._pip_config_snapshot()
    assert first["stdout_sha256"] == digest(raw)
    assert first["hash_scope"] == "raw_pip_config_list_stdout_text_v1"
    assert all(line["line_redacted"] for line in first["lines"])
    assert_private(first)


@pytest.mark.parametrize("snapshot", [provenance._pip_freeze_snapshot, provenance._pip_config_snapshot])
@pytest.mark.parametrize("failure", ["returncode", "timeout", "oserror"])
def test_errors_do_not_expose_private_diagnostics(monkeypatch, snapshot, failure):
    diagnostic = "problem https://secretuser:s3cr3t@private.example/projectdir /home/alice/" + "x" * 2000  # pragma: allowlist secret

    def run(*args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args[0], 10, output=diagnostic, stderr=diagnostic.encode())
        if failure == "oserror":
            raise OSError(diagnostic)
        return SimpleNamespace(returncode=1, stdout="raw", stderr=diagnostic)

    monkeypatch.setattr(provenance.subprocess, "run", run)
    record = snapshot()
    assert record["status"] == ("timeout" if failure == "timeout" else "error")
    assert_private(record)
    if failure == "returncode":
        assert record["stdout_sha256"] == digest("raw")
        assert record["stderr_sha256"] == digest(diagnostic)
