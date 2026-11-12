# R4 HTTP benchmark completion follow-up

Work resumed on 12 November 2026 at `e8db9a6`. The tree was clean and fetch
confirmed 0/0 upstream divergence. The earlier HTTP fix and the current roadmap
were present in this revision. The user requested local changes and progress
records with no commit or push.

The original stdout-trigger defect is already corrected in the current source.
The legacy parser returns `error` / `ok:false` for the page-candidates plus
submit-connection-error example. The subprocess adapter requests a fresh JSON
report and reads findings/events. This behavior will be retained.

Two remaining behaviors were reproduced with in-memory R1 reports before
editing the engine. A valid optional callback skip, included in the report-wide
skip counter, produces a failed HTTP row. A stored-auto report with zero
checked pages and zero canary runs produces a completed row. The former comes
from treating all events as required, the latter from missing completion checks.

Baseline `bench/run.py` SHA-256 is
`5f6077b66a0e7ad0d851222d04533597d3d208fe9467b8e5842ce17f6418077c`.
The exact file is preserved under ignored `.dxa/http-bench-followup-20261112`.
Only synthetic reports and authorized local fixtures are used.

Three native specialist assignments use exclusive ownership. Engine owns
`bench/run.py`, QA owns `bench/test_http_completion.py` and necessary existing
parser-test updates, and security owns `stage-policy.md`. The coordinator owns
progress records, integration and acceptance. Native invocation is distinct
from proof of TOML/runtime-permission inheritance.

## Required-stage policy and implementation

`bench/run.py::_parse_dxadyn_report` now validates findings and events using
the existing `Finding` and `ReportEvent` models, checks metadata and verifies
that the report-wide skip count matches its event rows. The historical counter
name includes all skips. Its value alone cannot identify an incomplete probe.

Required stages cover HTTP requests, probes, crawl, scope, CSRF, submission,
read/check, session setup/check and the selected mode. Required timeout reasons
give `timeout`, required errors give `error` and required skips give `skipped`.
Recorded failed session checks also give `error`. Each outcome is excluded
from completed scoring by the existing scoring gate and fails strict acceptance.

Known callback, browser, static and mutation diagnostics have an explicit
incidental-stage list. Their adverse-event counts remain visible while complete
HTTP observations retain their candidate counts. Unknown adverse stages give
`inconclusive`, requiring a policy decision before completed credit is possible.
Informational events permit completion. The [stage policy](stage-policy.md)
maps these decisions to scanner source locations.

The subprocess path enforces its requested reflected or stored-auto mode.
Missing/malformed JSON and unexpected process exit remain unsuccessful.
Stored-auto additionally requires valid nonnegative integer counters for
checked pages, candidates and canary runs. An absent/malformed counter is
`invalid`, and an empty or partial window is `inconclusive`. Genuine completed
zero-finding runs remain scoreable. Console text supplies no completion verdict.

Legacy Markdown reports now show completed/selected coverage and explain the
exclusion of incomplete rows. Existing browser-proof adapter and scoring
functions were preserved. Runtime edits are confined to `bench/run.py`.

## Fresh regression and integration evidence

The first independent 69-case baseline gave **29 failed / 40 passed**.
QA added meaningful finding-schema and timeout-priority controls before the
final freeze. The final 89-case file's 82 synthetic cases were then run against
the exact saved baseline module, restoring only its repository resource paths.
That baseline gave **47 failed / 35 passed**, with 7 real-fixture cases deselected.
The same frozen synthetic subset passed **82/82** on the final engine. These
overlapping counts describe distinct commands and are not summed.
[Baseline identities and results](baseline.json).

The coordinator ran the final frozen acceptance on Windows / Python 3.10.11.
Five selected files gave **260 passed**, zero failures/errors/skips. They cover
the HTTP adapter, existing benchmark and isolation tests, plus regression
protection for the existing browser-proof adapter/identity matrix. The strict
CLI with three real local mock cases completed **3/3**, TP/FP/FN **2/0/0**, exit 0.
Source/test hashes remained unchanged throughout the combined run.
[Result and source hashes](result.json).

The regression file exercises all requested cases through the current adapter.

1. Page-candidates stdout plus a required submit connection failure is incomplete
   and contributes zero TP/FP/FN, even when partial findings already exist.
2. Real encoded-negative and structured empty reports remain completed.
3. Reflected/stored loopback positives and structured positive counts are retained.
4. Missing/malformed JSON, malformed R1 rows, mode mismatch and unexpected process
   exit remain unsuccessful. Literal traceback text in stdout cannot override
   a valid structured completion report.
5. `main()` writes mixed completed/incomplete JSON and Markdown reports. Its
   regression verifies coverage totals, zero accuracy credit for incomplete rows
   and strict exit 1. A separate strict three-mock CLI run verifies success exit 0.

Repeat the selected acceptance with fresh ignored artifacts using

```powershell
py -3.10 audit/2026-11-12-http-bench-followup/run_validation.py
```

The original combined command supplied `--out
audit/2026-11-12-http-bench-followup/result.json`. Historical result files refuse
overwrite. Raw JUnit, generated reports and the exact base module remain under
ignored `.dxa/http-bench-followup-20261112`. Source review by engine/security and
QA artifact review are recorded separately from coordinator-executed tests.

## Remaining limits

Stored-auto counters describe attempted reads. Required event checks still
determine transport/auth/scope completeness. Reflected reports have no per-request
success counters, so their completion gate relies on the final valid report,
accepted process exit and required-stage events. The scanner uses exit 0/1 for
normal negative/positive results. An unrelated post-report failure reusing one
of those accepted codes cannot be distinguished without producer lifecycle
metadata. This patch retains that exit-code contract.

The event policy requires review when new producer stages are introduced.
Candidate counts continue to measure HTTP observations. Tests used synthetic
reports, process doubles and disposable loopback fixtures. No commit or push
was performed during implementation and local acceptance. All specialist tasks
are complete.

## Git delivery authorization

On 12 November the user subsequently requested commit and push of the verified
patch. Before staging, fetch confirmed 0/0 divergence and all eleven acceptance
file hashes matched the recorded result. That verification reused the recorded
test evidence without rerunning the tests. The historical `git_action` field in
`result.json` describes the acceptance run before this delivery authorization.
The delivery includes the code, regression and progress/evidence records.
