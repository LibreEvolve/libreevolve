"""Private subprocess entry point. Local execution, not a security sandbox."""

from __future__ import annotations

import inspect
import json
import math
import os
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any


def _validate_portfolio_json(value: object, active: set[int], depth: int = 0) -> None:
    """Mirror the isolated evaluator's checks before JSON can coerce keys or tuples."""
    if depth > 100:
        raise ValueError("JSON nesting exceeds maximum depth")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Validator returned a nonfinite number")
    if value is None or isinstance(value, (str, int, float)):
        return
    if not isinstance(value, (dict, list)):
        raise TypeError("Validator result must use JSON types")
    if id(value) in active:
        raise ValueError("Circular reference in validator result")
    active.add(id(value))
    try:
        if isinstance(value, dict) and any(not isinstance(key, str) for key in value):
            raise TypeError("Validator result keys must be strings")
        items = value.values() if isinstance(value, dict) else value
        for item in items:
            _validate_portfolio_json(item, active, depth + 1)
    finally:
        active.remove(id(value))


def main() -> None:
    # The parent releases execution only after assigning its Windows job (or
    # establishing the POSIX process group). No candidate runs before this gate.
    release = Path(os.environ.pop("LIBREEVOLVE_ALPHA_RELEASE"))
    deadline = time.monotonic() + 30
    while not release.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("Verification parent did not release worker")
        time.sleep(0.01)
    request = json.loads(sys.stdin.buffer.read(12_100_000))
    # Suppress candidate/validator prints, including writes to the OS descriptors.
    output = os.fdopen(os.dup(1), "w", encoding="utf-8")
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        portfolio = "portfolio_metric" in request
        namespace: dict[str, Any] = {"__name__": "_alpha_bundled_validator"}
        if portfolio:
            # Search imports a module: dataclasses resolve annotations via sys.modules,
            # and only the validator's own future imports affect compilation.
            module = ModuleType(namespace["__name__"])
            sys.modules[module.__name__] = module
            namespace = vars(module)
        result = {"status": "error", "correctness": None, "score": None}
        try:
            # Compile the pinned bytes for portfolios so Python honors the same
            # encoding declaration or UTF-8 BOM as the search module loader.
            source = bytes.fromhex(request["validator_hex"]) if portfolio else request["validator"]
            validator = compile(source, "<bundled-validator>", "exec", dont_inherit=portfolio)
            exec(validator, namespace)
            if portfolio and request["entrypoint"] not in namespace:
                result["status"] = "missing_entrypoint"
                raise ValueError("Validator entrypoint not defined")
            func = namespace[request["entrypoint"]]
            if portfolio:
                # Search supplies workspace/stage even for optional parameters.
                params = list(inspect.signature(func).parameters.values())
                positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                if len(params) != 1 or params[0].kind not in positional:
                    raise ValueError("Portfolio validators must accept exactly one positional argument")
                if (inspect.iscoroutinefunction(func) or inspect.isgeneratorfunction(func)
                        or inspect.isasyncgenfunction(func)):
                    raise ValueError("Portfolio validators must be synchronous functions")
            metrics = func(request["code"])
            if portfolio:
                _validate_portfolio_json(metrics, set())
            if not isinstance(metrics, dict) or type(metrics.get("is_valid")) is not bool:
                raise ValueError("Validator did not return boolean is_valid")
            metric = request.get("portfolio_metric", "quality")
            score = metrics.get(metric)
            numeric = (isinstance(score, (int, float)) and not isinstance(score, bool)
                       if portfolio else type(score) in (int, float))
            if not numeric or not math.isfinite(score):
                raise ValueError(f"Validator did not return finite {metric}")
            result.update(status="completed", correctness=metrics["is_valid"],
                          score=score, metrics=metrics)
        except BaseException as exc:
            result["error"] = type(exc).__name__ + ": " + str(exc)[:500]
        result["code_sha256"] = request["code_sha256"]
        result["validator_sha256"] = request["validator_sha256"]
        encoded = json.dumps(result, allow_nan=False)
        if len(encoded.encode("utf-8")) > 65536:
            encoded = json.dumps({"status": "output_limit", "correctness": None,
                                  "score": None, "code_sha256": request["code_sha256"],
                                  "validator_sha256": request["validator_sha256"]})
        output.write(encoded)
        output.flush()


if __name__ == "__main__":
    main()
