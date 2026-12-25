"""Reproducible offline end-to-end demonstration (LibreEvolve #279).

What it does, per problem family (``circle_packing`` and
``sorting_network_8`` by default):

1. **Install.** ``--install venv`` creates a fresh virtual environment
   (system site-packages supply the runtime dependencies only) and installs
   LibreEvolve into it: a built wheel (``--wheel W``, via pip with
   ``--no-deps --no-index``) or a copy of a working tree's package
   (``--source DIR``). The receipt records where ``import libreevolve``
   resolved. ``--install current`` uses this interpreter's installation.
2. **Prepare.** Copies the *installed* bundled problem into the work
   directory, stages a reference bundle (the problem's ``validate.py`` as
   ``verify.py``, outside every candidate-writable root) and pins, before the
   run, the seed workspace digest and the reference bundle digest.
3. **Run.** Calls the real ``libreevolve run`` Click command in a child
   process with a scripted local provider in place of the Codex lane. Every
   socket connect and DNS lookup in that process raises, so a network
   attempt fails the run. The scripted provider replays one fixed, hand-written
   program; it is not a model.
4. **Export.** ``export_best_artifact`` in another child process.
5. **Verify.** ``libreevolve.export_verification verify`` from the installed
   package, in a fresh ``python -I`` process (network guard on) that only
   reads the export, the problem copy and the reference bundle.
6. **Receipt.** Writes ``e2e_receipt.json`` (:data:`DEMO_RECEIPT_SCHEMA`).

Not demonstrated: any live-model or paid-provider behaviour, search quality,
cost, or protection from hostile candidates (local subprocesses are not a
security sandbox). The socket guard covers the driver processes only, not the
validator and reference-verifier grandchildren they launch; those run bundled
stdlib-only verifiers.

Usage::

    python tools/e2e_offline_demo.py --workdir OUT [--install current]
    python tools/e2e_offline_demo.py --workdir OUT --install venv --wheel dist/libreevolve-*.whl
    python tools/e2e_offline_demo.py --workdir OUT --install venv --source .
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import venv
from pathlib import Path

DEMO_RECEIPT_SCHEMA = "libreevolve.e2e_offline_demo_receipt.v1"
SCRIPTED_PROVIDER = "scripted_offline_replay"
SCRIPT = Path(__file__).resolve()

SCOPE = {
    "demonstrated": [
        "installed package runs the real `libreevolve run` command end to end",
        "scripted local provider; network connects and DNS lookups raise in the run process",
        "best artifact exported with per-file and run-record digests",
        "fresh-process verification: artifact, run manifest, lineage and seed digests",
        "hash-pinned reference verifier rescored the export at the claimed score",
    ],
    "not_demonstrated": [
        "live or paid model behaviour (the provider replays a fixed hand-written program)",
        "search quality, sample efficiency or cost",
        "a security sandbox: candidates and verifiers run as local host subprocesses",
        "network isolation of validator/verifier grandchild processes",
    ],
}


# --------------------------------------------------------------------------
# Families: each has a fixed, hand-written improvement of its bundled seed.

_BATCHER_8 = (
    "def network(n: int = 8) -> list[tuple[int, int]]:\n"
    '    """Batcher odd-even merge sort for 8 wires: 19 comparators, depth 6."""\n'
    "    return [\n"
    "        (0, 1), (2, 3), (4, 5), (6, 7),\n"
    "        (0, 2), (1, 3), (4, 6), (5, 7),\n"
    "        (1, 2), (5, 6),\n"
    "        (0, 4), (1, 5), (2, 6), (3, 7),\n"
    "        (2, 4), (3, 5),\n"
    "        (1, 2), (3, 4), (5, 6),\n"
    "    ]\n"
)


def _improve_circle_packing(seed: str) -> str:
    # Six circles of radius 0.083 plus five 1e-6 gaps fit in the unit width.
    # ``\r?`` keeps the edit working on a CRLF checkout.
    improved, count = re.subn(r"^(    r = )0\.08(\r?)$", r"\g<1>0.083\g<2>", seed, count=1, flags=re.M)
    if count != 1:
        raise ValueError("circle_packing seed changed; the scripted edit no longer applies")
    return improved


def _improve_sorting_network_8(seed: str) -> str:
    # The seed has one EVOLVE-BLOCK, so a full rewrite replaces only its body.
    if "# EVOLVE-BLOCK-START network" not in seed or "# EVOLVE-BLOCK-END" not in seed:
        raise ValueError("sorting_network_8 seed changed; the scripted edit no longer applies")
    return _BATCHER_8.rstrip("\n")


FAMILIES = {
    "circle_packing": {"entrypoint": "solve", "improve": _improve_circle_packing},
    "sorting_network_8": {"entrypoint": "network", "improve": _improve_sorting_network_8},
}


# --------------------------------------------------------------------------
# Network guard and scripted provider (child processes only)


class NetworkBlockedError(RuntimeError):
    """Raised for any socket connect or DNS lookup in a guarded process."""


def install_network_guard() -> None:
    def refuse(*_args, **_kwargs):
        raise NetworkBlockedError("network access is blocked in the offline demo")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.create_connection = refuse  # type: ignore[assignment]
    socket.getaddrinfo = refuse  # type: ignore[assignment]


class ScriptedProvider:
    """Replays fixed responses in the LLM-ensemble interface the loop uses."""

    def __init__(self, responses: list[str]) -> None:
        if not responses:
            raise ValueError("scripted provider needs at least one response")
        self.responses = list(responses)
        self.call_history: list[dict] = []
        self.last_call: dict | None = None
        self.namespace = "scripted"
        self._sink = None
        self._lock = threading.Lock()

    @property
    def call_history_retention(self) -> dict:
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink) -> None:
        self._sink = sink

    def set_call_id_namespace(self, namespace: str) -> None:
        self.namespace = namespace

    def generate(self, prompt: str, role: str = "mutation"):
        with self._lock:
            sequence = len(self.call_history) + 1
            response = self.responses[min(sequence - 1, len(self.responses) - 1)]
            call = {
                "id": f"{self.namespace}:call:{sequence}",
                "sequence_id": sequence,
                "role": role,
                "backend_idx": 0,
                "status": "ok",
                "prompt_chars": len(prompt),
                "output_chars": len(response),
            }
            self.call_history.append(call)
            self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return response, 0

    def record_reward(self, idx, reward, call_id=None) -> dict:
        return {
            "record_type": "reward",
            "call_id": call_id,
            "backend_idx": idx,
            "reward": reward,
            "reward_raw": reward,
            "rewarded": True,
        }


# --------------------------------------------------------------------------
# Child-process steps (run with the installed interpreter, under ``-I``)


def _step_prepare(family: str, workdir: Path) -> dict:
    import libreevolve
    from libreevolve.core.reference_verifier import pin_reference_bundle
    from libreevolve.problems.abstractions import problem_seed_workspace, workspace_sha256
    from libreevolve.problems.loader import load_problem

    bundled = Path(libreevolve.__file__).resolve().parent / "problems" / "examples" / family
    problem_dir = workdir / "problems" / family
    shutil.copytree(bundled, problem_dir, ignore=shutil.ignore_patterns("__pycache__", "runs"))
    reference = workdir / "references" / family
    reference.mkdir(parents=True)
    shutil.copyfile(problem_dir / "validate.py", reference / "verify.py")
    problem = load_problem(problem_dir)
    seed = problem_seed_workspace(problem, 0)
    return {
        "family": family,
        "installed_package": str(Path(libreevolve.__file__).resolve().parent),
        "problem_dir": str(problem_dir),
        "reference_dir": str(reference),
        "reference_digest": pin_reference_bundle(reference, "verify.py").digest,
        "seed_sha256": workspace_sha256(seed),
        "seed_primary_file": seed.primary_file,
        "scripted_response": FAMILIES[family]["improve"](seed.files[seed.primary_file]),
    }


def _step_run(family: str, workdir: Path, prepared: dict) -> dict:
    install_network_guard()
    from unittest.mock import patch

    import libreevolve.cli as cli_module
    import libreevolve.core.loop as loop_module

    provider = ScriptedProvider([prepared["scripted_response"]])
    os.chdir(workdir)
    argv = ["run", prepared["problem_dir"], "--max-generations", "1", "--seed", "279",
            "--run-name", family]
    with patch.object(loop_module, "build_llm", return_value=provider), patch.object(
        cli_module, "_preflight_llm_backends_if_needed", lambda *_args, **_kw: None
    ):
        cli_module.cli.main(argv, prog_name="libreevolve", standalone_mode=False)
    return {"run_dir": str(workdir / "runs" / family), "scripted_calls": len(provider.call_history)}


def _step_export(run_dir: Path, destination: Path) -> dict:
    install_network_guard()
    from libreevolve.export_verification import export_best_artifact

    return export_best_artifact(run_dir, destination).manifest


def _child_main(argv: list[str]) -> int:
    step, payload = argv[0], json.loads(argv[1])
    if step == "prepare":
        result = _step_prepare(payload["family"], Path(payload["workdir"]))
    elif step == "run":
        result = _step_run(payload["family"], Path(payload["workdir"]), payload["prepared"])
    elif step == "export":
        result = _step_export(Path(payload["run_dir"]), Path(payload["destination"]))
    else:
        raise SystemExit(f"unknown step {step!r}")
    sys.stdout.write("\n__E2E_RESULT__" + json.dumps(result) + "\n")
    return 0


# --------------------------------------------------------------------------
# Orchestrator


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _child_env() -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _call_step(python: str, step: str, payload: dict, cwd: Path) -> dict:
    proc = subprocess.run(
        [python, "-I", "-B", str(SCRIPT), "--child", step, json.dumps(payload)],
        cwd=cwd, env=_child_env(), capture_output=True, text=True, encoding="utf-8",
        timeout=600,
    )
    marker = "\n__E2E_RESULT__"
    if proc.returncode != 0 or marker not in proc.stdout:
        raise RuntimeError(
            f"step {step!r} failed (exit {proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
        )
    return json.loads(proc.stdout.rsplit(marker, 1)[1])


def _venv_python(env_dir: Path) -> Path:
    if os.name == "nt":
        return env_dir / "Scripts" / "python.exe"
    return env_dir / "bin" / "python"


def _install_venv(workdir: Path, *, wheel: Path | None, source: Path | None) -> str:
    """Fresh venv with LibreEvolve installed into its own site-packages.

    Runtime dependencies (NumPy, scikit-learn, ...) are not downloaded: a
    ``.pth`` file appends this interpreter's site-packages directories *after*
    the venv's own, so the venv's LibreEvolve wins over any parent install and
    the parent's ``.pth`` hooks (such as an editable finder) are not run.
    ``wheel`` is installed with pip (``--no-deps --no-index``). ``source`` is a
    working tree whose ``libreevolve`` package directory is copied in.
    """
    import site

    env_dir = workdir / "venv"
    venv.EnvBuilder(system_site_packages=False, with_pip=False, symlinks=os.name != "nt").create(env_dir)
    python = str(_venv_python(env_dir))
    purelib = Path(subprocess.run(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        env=_child_env(), capture_output=True, text=True, check=True, timeout=120,
    ).stdout.strip())
    parents = [
        path for path in site.getsitepackages()
        if Path(path).is_dir() and Path(path).name in {"site-packages", "dist-packages"}
    ]
    (purelib / "_libreevolve_e2e_parent_site.pth").write_text(
        "".join(f"{path}\n" for path in parents), encoding="utf-8"
    )
    if wheel is not None:
        subprocess.run(
            [sys.executable, "-m", "pip", "--python", python, "install", "--no-deps", "--no-index",
             "--disable-pip-version-check", "--quiet", str(wheel)],
            check=True, env=_child_env(), timeout=600,
        )
    else:
        shutil.copytree(
            source / "libreevolve", purelib / "libreevolve",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "runs"),
        )
    return python


def _installed_location(python: str, cwd: Path) -> str:
    out = subprocess.run(
        [python, "-I", "-B", "-c", "import libreevolve, pathlib; print(pathlib.Path(libreevolve.__file__).resolve().parent)"],
        cwd=cwd, env=_child_env(), capture_output=True, text=True, check=True, timeout=120,
    )
    return out.stdout.strip()


def _first_and_best(run_dir: Path) -> tuple[float, float]:
    rows = [json.loads(line) for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows[0]["fitness"], max(row["fitness"] for row in rows)


def verify_command(python: str, prepared: dict, export_dir: Path, receipt: Path) -> list[str]:
    """The fresh-process verifier command line for one prepared family.

    It runs ``libreevolve.export_verification verify`` from the installed
    package in a new ``python -I`` process, with the network guard on.
    """
    return [
        python, "-I", "-B", str(SCRIPT), "--verify-guarded",
        "--export", str(export_dir),
        "--problem", prepared["problem_dir"],
        "--reference", prepared["reference_dir"],
        "--entrypoint", FAMILIES[prepared["family"]]["entrypoint"],
        "--expect-reference-digest", prepared["reference_digest"],
        "--expect-seed-sha256", prepared["seed_sha256"],
        "--receipt", str(receipt),
    ]


def run_demo(workdir: Path, python: str, families: list[str], install: dict) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    location = _installed_location(python, workdir)
    results = []
    for family in families:
        prepared = _call_step(python, "prepare", {"family": family, "workdir": str(workdir)}, workdir)
        (workdir / family).mkdir(exist_ok=True)
        (workdir / family / "prepared.json").write_text(json.dumps(prepared, indent=2) + "\n", encoding="utf-8")
        ran = _call_step(python, "run", {"family": family, "workdir": str(workdir), "prepared": prepared}, workdir)
        run_dir = Path(ran["run_dir"])
        export_dir = workdir / family / "export"
        exported = _call_step(python, "export", {"run_dir": str(run_dir), "destination": str(export_dir)}, workdir)
        receipt_path = workdir / family / "verification_receipt.json"
        proc = subprocess.run(
            verify_command(python, prepared, export_dir, receipt_path), cwd=workdir,
            env=_child_env(), capture_output=True, text=True, encoding="utf-8", timeout=600,
        )
        verification = json.loads(receipt_path.read_text(encoding="utf-8"))
        seed_fitness, best_fitness = _first_and_best(run_dir)
        results.append({
            "family": family,
            "run_dir": str(run_dir),
            "provider": SCRIPTED_PROVIDER,
            "scripted_calls": ran["scripted_calls"],
            "seed_fitness": seed_fitness,
            "best_fitness": best_fitness,
            "improved_over_seed": best_fitness > seed_fitness,
            "best_program_id": exported["best_program_id"],
            "claimed_score": exported["claimed_score"],
            "export_dir": str(export_dir),
            "verification_exit_code": proc.returncode,
            "verification_status": verification["status"],
            "verification_reason": verification["reason"],
            "recomputed_score": verification["recomputed_score"],
            "verification_receipt": str(receipt_path),
            "verification_receipt_sha256": _sha256(receipt_path),
            "reference_receipt_digest": (verification.get("reference") or {}).get("receipt_digest"),
            "verifier_pid": verification["verifier_process"]["pid"],
        })
    passed = all(
        item["verification_status"] == "passed" and item["improved_over_seed"] for item in results
    )
    receipt = {
        "schema": DEMO_RECEIPT_SCHEMA,
        "status": "passed" if passed else "failed",
        "orchestrator_pid": os.getpid(),
        "install": dict(install, package_location=location),
        "families": results,
        "scope": SCOPE,
        "live_model_result": False,
    }
    tmp = workdir / "e2e_receipt.json.tmp"
    tmp.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, workdir / "e2e_receipt.json")
    return receipt


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--child":
        return _child_main(argv[1:])
    if argv and argv[0] == "--verify-guarded":
        install_network_guard()
        from libreevolve.export_verification import main as verify_main

        return verify_main(["verify", *argv[1:]])
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--install", choices=("current", "venv"), default="current")
    parser.add_argument("--wheel", type=Path, default=None, help="Wheel to install with --install venv.")
    parser.add_argument("--source", type=Path, default=None,
                        help="Working tree to copy into the venv with --install venv.")
    parser.add_argument("--family", action="append", choices=sorted(FAMILIES), default=None)
    args = parser.parse_args(argv)
    workdir = args.workdir.resolve()
    if workdir.exists() and any(workdir.iterdir()):
        parser.error("--workdir must be new or empty")
    workdir.mkdir(parents=True, exist_ok=True)
    if args.install == "venv":
        if (args.wheel is None) == (args.source is None):
            parser.error("--install venv needs exactly one of --wheel or --source")
        if args.wheel is not None:
            python = _install_venv(workdir, wheel=args.wheel.resolve(), source=None)
            install = {"mode": "venv_wheel", "wheel": args.wheel.name, "wheel_sha256": _sha256(args.wheel)}
        else:
            python = _install_venv(workdir, wheel=None, source=args.source.resolve())
            install = {"mode": "venv_source_tree"}
        install["venv"] = str(workdir / "venv")
    else:
        python = sys.executable
        install = {"mode": "current"}
    receipt = run_demo(workdir, python, args.family or sorted(FAMILIES), install)
    print(json.dumps({"status": receipt["status"], "receipt": str(workdir / "e2e_receipt.json")}))
    return 0 if receipt["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
