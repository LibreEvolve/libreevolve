# Safety and scope

LibreEvolve is a local engineering preview. Read these boundaries before
initializing a task or authorizing subscription-backed Codex work.

## Scope

The public lane is bounded Python bin-packing optimization through Codex OAuth,
using the validated `gpt-5.6-luna` model with high reasoning. Other providers,
plugins, research features and broader repository optimization are not public
preview capabilities. The category language describes project direction; the
shipping qualifier describes what this checkout supports.

The implementation workforce's model settings do not change the product lane.
The package metadata's Python `>=3.11` declaration is not proof of live parity
on every operating system. The documented reference is Python 3.12 on
Linux/WSL; native Windows Codex execution and external usability remain
unvalidated.

## Code execution

Candidate and validator code runs in timed local subprocesses with host access.
This is not a security sandbox or a hostile-code isolation boundary. Use trusted
tasks and an appropriately isolated development machine. Do not run an
untrusted candidate or task merely because a local check passes.

The report command reevaluates candidate Python before writing its local HTML.
The pure HTML renderer escapes assembled values and has no active content, but
that rendering property does not make candidate execution safe.

The [AlphaEvolve threat model](security/alphaevolve_threat_model.md) maps
untrusted candidate code, model-chosen paths, evaluator-output prompt
injection, the coding agent and the verifier to the controls on `main`, and
lists the open gaps.

`CascadeEvaluator(..., anti_cheat=...)` accepts an optional per-problem
anti-reward-hacking policy (`libreevolve/core/anti_cheat.py`). A static AST
scan rejects forbidden delegation modules (for example `numpy.linalg`),
`exec`/`eval`, `ctypes`, process spawning, `sys.modules` and frame
introspection, monkeypatching of imported modules or evaluator hooks, module
shadowing, and literal references to held-out or evaluator result files.
Runtime checks reject held-out files reachable from the candidate working
directory, evaluator or held-out files changed during a run, and result
envelopes not written by the trusted runner. AST denylisting is defense in
depth, not a sandbox: computed names and other dynamic Python evade static
analysis, and a candidate that passes these checks still runs with host
access. Keep held-out cases outside the editable workspace and prompts.

## Credentials and subscription use

The public lane uses a local Codex CLI with a ChatGPT/OAuth login. API-key
authentication is not the documented lane. Keep credentials, auth homes and
raw provider traces outside the repository and never paste them into a task,
run artifact or issue.

Offline initialization, offline doctor checks and a zero-generation seed run
make no model request. A successful offline check is not model access evidence.
Before a live run, inspect the generated configuration and authorize your own
subscription use. The local limits bound calls, evaluations and runtime; they
are not hard token or dollar caps. Subscription charges, quota and interrupted
in-flight usage may remain unknown.

## Data and sharing

Runs, prompts, source, logs and HTML are local research data by default. Review
and sanitize an artifact before sharing it. Redaction reduces accidental
exposure; it does not guarantee that arbitrary candidate source is safe to
publish. A successful export is not publication approval.

Keep training selection separate from held-out results, and keep held-out
results out of prompts, tuning and stopping decisions. The bundled holdout is a
reporting split, not a secret challenge set. Do not use it to claim general
performance or to build an unapproved leaderboard.

A problem can keep held-out files in `<problem>/held_out/`. Loading fails if
that tree contains links, or if the task description, context files or seed
workspaces copy or embed its text. During search-time evaluation, `held_out/`
is never an implicit validator companion and cannot be declared as evaluator
data. The validator runner and the embedded `evaluate(eval_inputs)` runner
refuse Python `open` calls under it. A candidate workspace that holds a copy
of, or a link to, a held-out file is rejected before any validator runs. These
checks cover paths, links and bytes. They are not a sandbox: code that
bypasses Python's `open` (for example `os.open` or native code) is not stopped.

Before each mutation prompt is sent, `libreevolve.core.prompt_guards` scans
the assembled text for held-out file text (whitespace, line endings and
zero-width characters normalized), `held_out/` paths, the absolute held-out
root and any `prompt_holdout_labels` you configure. A match blocks the prompt
with a typed reason (`holdout_text_leak`, `holdout_path_leak`,
`holdout_label_leak`, or `scan_limit_exceeded` for an oversized prompt). The
prompt is not sent or retained, and the `failure_history.jsonl` row records
only reasons and SHA-256 references. Held-out file text is also matched in its
JSON-escaped form, because prompt sections render file content with
`json.dumps`. While that guard is active, `libreevolve.core.prompt_context_snapshot`
also blocks held-out *scores* (a held-out-labeled field holding a number or
boolean, or text such as `held_out_accuracy=0.91`) found in prompt programs'
metrics, evaluation and proposal metadata or in the rendered parent feedback,
recent-failure and extra-context sections. Typed isolation diagnostics such as
`held_out_isolation_violation` are allowed; program source is not score-scanned.
This check matches text; it cannot catch paraphrased or derived held-out content.

Every built prompt's metadata carries a `prompt_context_snapshot`
(`libreevolve.prompt_context_snapshot.v1`): each template channel's status
(`rendered`, `empty`, `disabled_by_policy`, `omitted_by_packer`,
`not_in_template`), character count and SHA-256, and every candidate program
ID (parent, inspirations, semantic-delta children) with whether it reached the
prompt. If the final prompt cap truncates the assembled text, channel counts,
hashes and statuses describe the sections before that truncation; previously
included program entries have unknown inclusion (`null`). The scope is recorded
in `channel_evidence_scope`. The rendered prompt text itself is unchanged.

## Cancellation and recovery

Ctrl+C attempts to preserve an aborted manifest and best-so-far artifacts. Local
process cleanup does not prove remote cancellation or stopped subscription
usage. Forced termination and persistence failures can leave incomplete state;
inspection and export should fail closed when required evidence is missing.

For the exact artifact names and source-history mismatch rules, see [saved
artifacts](run-artifacts.md) and [reading results](results.md).
