"""Exercise sorting network benchmark verification through the real CLI workers."""

import json
import re

from click.testing import CliRunner
import pytest

from libreevolve import cli_benchmarks as bench
from libreevolve.cli import EXIT_VERIFICATION_FAILED, cli


@pytest.mark.parametrize("wires", [8, 9])
@pytest.mark.parametrize("candidate_kind", ["seed", "unsorted", "out_of_range"])
def test_sorting_network_cli_verification(tmp_path, wires, candidate_kind):
    name = f"sorting_network_{wires}"
    args = ["benchmark", "verify", name, "--json", "--timeout-sec", "60"]
    if candidate_kind != "seed":
        candidate = tmp_path / "candidate.py"
        # Fail execution if the protocol sends anything other than the wire count.
        network = (
            "[(i, i + 1) for end in range(n - 1, 0, -1) for i in range(end)][:-1]"
            if candidate_kind == "unsorted" else "[(0, n)]"
        )
        candidate.write_text(
            f"def network(n):\n    assert n == {wires}\n    return {network}\n",
            encoding="utf-8",
        )
        args.extend(["--candidate", str(candidate)])

    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    accepted = candidate_kind == "seed"
    assert result.exit_code == (0 if accepted else EXIT_VERIFICATION_FAILED), result.output
    verdict = json.loads(result.output)
    record = verdict["reference_verification"]
    assert verdict["schema"] == bench.BENCHMARK_VERDICT_SCHEMA
    assert verdict["benchmark"] == name
    assert verdict["accepted"] is accepted
    assert verdict["validity"]["passed"] is accepted
    assert verdict["validity"]["is_valid"] is accepted
    assert verdict["validity"]["status"] == "completed"
    assert verdict["validity"]["case_count"] == 1
    assert verdict["quality"]["passed"] is accepted
    assert verdict["quality"]["metric"] == "score"
    assert verdict["quality"]["min_score"] == 0.0
    assert verdict["quality"]["inclusive"] is False
    assert verdict["quality"]["observed"] == record["score"]
    if accepted:
        assert record["score"] > 0.0
    else:
        assert record["score"] == 0.0
    assert record["schema"] == "libreevolve.reference_verification.v2"
    assert record["status"] == "completed"
    assert record["is_valid"] is accepted
    assert record["acceptance_usable"] is accepted
    # One wire-count case yields a network; its verifier checks every binary input.
    execution = record["execution"]
    assert execution["case_count"] == 1
    assert execution["entrypoint"] == "network"
    assert execution["primary_file"] == ("seed.py" if accepted else "main.py")
    assert execution["verifier_path"] == "verify.py"
    for digest in (record["reference_digest"], record["candidate_digest"],
                   execution["verifier_sha256"], record["receipt_digest"]):
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert verdict["receipt_digest"] == record["receipt_digest"]
    assert record["boundary"] == "local_host_subprocesses_not_a_security_sandbox"
    if not accepted:
        assert record["metrics"]["reason"] == (
            "unsorted" if candidate_kind == "unsorted" else "comparator_out_of_range"
        )
