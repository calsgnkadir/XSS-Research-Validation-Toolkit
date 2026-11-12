# R4 HTTP benchmark stage review

12 November 2026. Initial inspected source is `e8db9a6`. This specialist owns
this document and reviewed source without executing applications or tests.
The coordinator records actual runtime verification in the acceptance package.

## Existing fix and remaining issue

At the inspected commit, `bench/run.py:242` already requests a fresh
`--json-out` file and `_parse_dxadyn_report` at line 284 consumes it.
The legacy stdout parser cannot grant completion. The historical stdout
misclassification therefore already has a source fix.

The remaining parser checks at `bench/run.py:305` and line 308 treat every
error/skip and every nonzero `skipped_submits` counter as incomplete. R1's
counter is the number of **all** skip events, computed by
`tools/dom-xss-analyzer/dxa_evidence.py:188`. It also includes events outside
the HTTP observation selected by this adapter. Filtering events while still
rejecting the unfiltered counter would preserve this classification error.

## Required observation stages

| Operation | Structured stages | Source at inspected commit |
|---|---|---|
| Reflected crawl page, form/link request and probe | `http`, `scope`, `csrf`, `probe` | `dxadyn.py:883`, `:910`, `:925`, `:929`, `:932`, `:936`, `:811` |
| Stored form token acquisition, submit and read requests | Same HTTP stages | `_submit_form`, `_tracked_submit`, `probe_stored_auto` all call `fetch` |
| Stored discovery scope and bounded seed/link observation | `stored-auto` | `dxadyn.py:1728`, `:1742`, `:1761` |
| Requested session establishment and identity check | `auth-flow`, `login`, `auth-check` and HTTP stages | `dxadyn.py:2020`, `:2868` onward, `:2377`, `:2381`, `:2393` |

The benchmark currently invokes reflected or stored-auto modes with body
payloads. It supplies no browser, callback, blind journal or auth-flow flags.
The final adapter also recognizes `crawl`, `submit`, `read` and `check` as
required HTTP operation aliases when handling structured fixtures or reports.
The current scanner emits their transport failures through `http` and their
refused probes through `probe`, with reasons such as `submit:connection-error`.
`submission` is emitted by the separate `blind-reconcile` producer in
`dxa_attempts.py:192`. In an HTTP envelope it is an unrecognized adverse
stage and produces `inconclusive` unless another required failure takes
precedence. This policy grants it no completed observation credit.

The required-stage decision must use stage/kind/reason values from structured
events. An informational event, including the current `mutation` no-op/repeat
event at `dxadyn.py:620`, contributes diagnostics while permitting completed
HTTP observations. `callback` events arise from optional correlation at
`dxadyn.py:539`. Browser and static stages belong to other producers/modes.
A well-formed optional-stage failure can remain a diagnostic when the selected
HTTP observation has completed. The agreed optional names are `callback`,
`browser`, `browser-navigation`, `browser-instrumentation`, `static-read`,
`static-discovery`, `static-filter`, `static-inline-html` and `mutation`.
An adverse event in an unrecognized stage gives `inconclusive`, so a future
producer stage requires a policy review before contributing completed coverage.

## Outcomes and validation

- A required transport error gives `error`. A required timeout whose structured
  reason identifies a timeout gives `timeout`. Generic `URLError` alone does
  not identify its underlying timeout cause.
- Required HTTP rejection, denied probe or stored discovery omission gives
  `skipped` under existing report statuses. Required scope and CSRF errors
  give `error`. The scoring gate excludes each incomplete outcome and strict
  acceptance reports its coverage failure.
- Required session metadata `session_check=failed` also makes the observation
  incomplete. `passed` and `not-requested` are the current supported values.
  `write_json_report` adds this metadata at `dxadyn.py:2001`. Existing legacy
  report compatibility and malformed metadata handling need explicit tests.
- Missing/malformed report data, inconsistent counter data and unsupported
  process exit outcomes must retain an unsuccessful report classification.
  Current R1 `ReportEvent` requires nonempty stage/reason, a supported kind,
  integer-or-null HTTP status and a finite timestamp at `dxa_evidence.py:105`.
- Completed findings keep their existing candidate counts, including zero.
  Report schema and mode, process completion and required events together
  establish the selected observation gate.

Stored-auto metadata offers `checked_pages`, `candidates` and `canary_runs`
at `dxadyn.py:1803`. `checked_pages` is `len(candidates)` at line 1788 and
counts attempted reads. Positive counts cannot clear transport failures.
Zero pages/canary runs reveal an empty stored observation window even if
findings are empty. Reflected metadata at `dxadyn.py:3143` carries depth and
configuration fields without successful request/probe counters. This bounds
the completion inference available from current R1 reports.

`bench/run.py::score` already returns zero TP/FP/FN for incomplete statuses.
`score_findings` is the separate correlated browser-execution adapter. The
classification repair belongs to the legacy HTTP candidate-count path and
its existing aggregate/strict coverage contract. HTTP reflection, optional
resource callback, browser execution and vulnerability triage retain their
respective evidence meanings.

This document initially records source analysis. It makes no fresh test-pass
claim and includes no external target observations or credentials.

## Final source review

The specialist reviewed the final `bench/run.py` at SHA-256
`c137953a06fb46685b1c3e14ba17cc6485e71cedeccceb0f33a084dabe643d876`.
The implementation validates R1 findings/events through the existing data
models, checks the skip counter against all skip events, then applies the
required/incidental/unknown stage policy. Runtime mode matching requires
`stored-auto` for the adapter's `--auto-check` invocation. Session metadata
and positive, internally consistent stored-auto counters supplement that gate.

The required-stage set also includes `flow` and the report's selected mode.
The current adapter invokes neither optional flow nor blind reconciliation.
Required timeout/error/skipped outcomes take precedence over unknown-stage
diagnostics. Informational events contribute no adverse stage count.
These choices match the documented classification scope. Aggregate stored
counters provide aggregate window evidence and no per-canary success proof.
The selected benchmark invocation currently uses one body canary.

No further source-level classification gap was found in the reviewed patch.
The coordinator's frozen final tests and acceptance remain a separate runtime
deliverable. This specialist performed source review only.
