"""R4: a scanner summary is not proof that its HTTP window completed."""
from pathlib import Path
import json
import socket
import sys
import urllib.request

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run as bench_run
from mock_target import MockServer


def target(path="/echo-land", stored=False):
    return {"url": "http://127.0.0.1:{port}" + path,
            "expect": {"stored": int(stored), "reflected": int(not stored)},
            "params": ["msg"], "csrf_field": ""}


def test_stored_auto_origin_root_seed_is_a_valid_fixture_page():
    with MockServer(port=0) as server:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/", timeout=5) as response:
            assert response.status == 200
            assert response.headers.get_content_type() == "text/html"
            assert b"Local benchmark fixture" in response.read()


def test_real_http_rejection_remains_incomplete():
    with MockServer(port=0) as server:
        case = target("/missing-fixture-page")
        observed = bench_run.run_dxadyn(case, f"http://127.0.0.1:{server.port}", 20)
    assert observed["status"] == "skipped", observed
    assert bench_run.score(case["expect"], observed) == {"tp": 0, "fp": 0, "fn": 0}


@pytest.mark.parametrize("stored", [False, True])
def test_real_connection_refusal_is_error_and_never_false_negative(stored):
    # Reserve the port without listening so no unrelated process can take it.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        base = "http://127.0.0.1:" + str(reserved.getsockname()[1])
        case = target(stored=stored)
        observed = bench_run.run_dxadyn(case, base, 20)
    assert observed["status"] == "error", observed
    assert observed["ok"] is False
    assert bench_run.score(case["expect"], observed) == {"tp": 0, "fp": 0, "fn": 0}
    assert bench_run.strict_failed({"totals": {"dxadyn": {"completed": 0, "error": 1}}})


@pytest.mark.parametrize("path,stored,positive", [
    ("/echo-land", False, True),
    ("/safe-echo-land", False, False),
    ("/guestbook", True, True),
])
def test_real_completed_controls_remain_scoreable(path, stored, positive):
    with MockServer(port=0) as server:
        observed = bench_run.run_dxadyn(target(path, stored),
                                       f"http://127.0.0.1:{server.port}", 30)
    assert observed["status"] == "completed", observed
    assert observed["ok"] is True
    count = observed["stored" if stored else "reflected"]
    assert (count > 0) is positive
    if not positive:
        # A completed miss on a positive label must still be an FN.
        assert bench_run.score({"reflected": 1}, observed)["fn"] == 1


def report():
    return {"schema_version": 1, "mode": "reflected", "findings": [],
            "events": [], "meta": {}, "skipped_submits": 0}


def event(stage, kind="error", reason="transport-error", status=None):
    return {"event_id": "fixture-event", "observed_at": 1.0, "stage": stage,
            "kind": kind, "reason": reason, "url": "http://127.0.0.1:12345/fixture",
            "status": status, "canary_id": None}


def candidate():
    return {"schema_version": 1, "finding_id": "fixture-candidate",
            "attempt_id": None, "canary_id": None, "source": {}, "sink": {},
            "context": "html", "content_type": "text/html", "session_role": "unspecified",
            "evidence_level": "reflection", "triage": "unreviewed", "role_verified": False,
            "evidence_links": [], "observations": []}


def process_report(monkeypatch, document, *, exit_code=0,
                   stdout="crawled 1 page candidates\nsubmit:connection-error: 1\n"):
    def fake_run(command, **kwargs):
        destination = Path(command[command.index("--json-out") + 1])
        destination.write_text(json.dumps(document), encoding="utf-8")
        return bench_run.subprocess.CompletedProcess(command, exit_code, stdout, "")
    monkeypatch.setattr(bench_run.subprocess, "run", fake_run)


@pytest.mark.parametrize("kind,status", [("error", "error"), ("skip", "skipped")])
@pytest.mark.parametrize("with_finding", [False, True])
def test_partial_report_is_unscored_even_with_a_candidate(kind, status, with_finding):
    document = report()
    document["events"] = [event("probe", kind)]
    document["skipped_submits"] = int(kind == "skip")
    if with_finding:
        document["findings"] = [candidate()]
    observed = bench_run._parse_dxadyn_report(document, 0, stored=False)
    assert observed["status"] == status
    assert bench_run.score({"reflected": 1}, observed) == {"tp": 0, "fp": 0, "fn": 0}


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("mode", "dom"), ("findings", {}),
    ("events", None), ("events", [{"kind": "unknown"}]),
    ("skipped_submits", -1), ("skipped_submits", False),
    ("findings", [{"finding_id": "x"}]),
])
def test_malformed_reports_do_not_grant_completion(field, value):
    document = report()
    document[field] = value
    assert bench_run._parse_dxadyn_report(document, 0, stored=False)["status"] == "invalid"


def test_skipped_submit_count_does_not_grant_completion():
    document = report()
    document["skipped_submits"] = 1
    assert bench_run._parse_dxadyn_report(document, 0, stored=False)["status"] != "completed"


@pytest.mark.parametrize("contents", [None, "not json", "{}"])
def test_successful_process_and_console_summary_cannot_replace_report(monkeypatch, contents):
    def fake_run(command, **kwargs):
        if contents is not None:
            Path(command[command.index("--json-out") + 1]).write_text(contents, encoding="utf-8")
        return bench_run.subprocess.CompletedProcess(command, 0, "No unencoded reflections found.", "")
    monkeypatch.setattr(bench_run.subprocess, "run", fake_run)
    observed = bench_run.run_dxadyn(target(), "http://127.0.0.1:12345", 1)
    assert observed["status"] == "invalid"
    assert bench_run.score({"reflected": 1}, observed)["fn"] == 0


def test_legacy_summary_alone_is_unscored():
    observed = bench_run._parse_dxadyn("No unencoded reflections found.", 0)
    assert observed["ok"] is False and observed["status"] == "error"
    assert bench_run.score({"reflected": 1}, observed)["fn"] == 0


@pytest.mark.parametrize("stage,kind", [
    ("callback", "error"), ("callback", "skip"),
    ("browser", "error"), ("browser", "skip"),
])
@pytest.mark.parametrize("with_finding", [False, True])
def test_incidental_diagnostics_preserve_completed_http_observation(stage, kind, with_finding):
    document = report()
    document["events"] = [event(stage, kind)]
    document["skipped_submits"] = int(kind == "skip")
    if with_finding:
        document["findings"] = [candidate()]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "completed", observed
    assert observed["ok"] is True
    assert observed["reflected"] == int(with_finding)


@pytest.mark.parametrize("stage", ["http", "scope", "csrf", "probe", "auth-check", "auth-flow", "login"])
def test_required_reflected_failures_remain_unscored(stage):
    document = report()
    document["findings"] = [candidate()]
    document["events"] = [event(stage)]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] != "completed", observed
    assert observed["ok"] is False
    assert bench_run.score({"reflected": 1}, observed) == {"tp": 0, "fp": 0, "fn": 0}


@pytest.mark.parametrize("stage", ["submit", "read", "stored-auto"])
def test_required_stored_failures_remain_unscored(stage):
    document = report()
    document.update(mode="stored-auto", meta={"checked_pages": 2, "candidates": 2, "canary_runs": 1})
    document["events"] = [event(stage)]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=True)
    assert observed["status"] != "completed", observed
    assert observed["ok"] is False
    assert bench_run.score({"stored": 1}, observed) == {"tp": 0, "fp": 0, "fn": 0}


@pytest.mark.parametrize("kind", ["error", "skip"])
@pytest.mark.parametrize("reason", ["timeout", "timed out", "TimeoutError", "TimedOut"])
def test_required_request_timeout_has_timeout_outcome(kind, reason):
    document = report()
    document["events"] = [event("http", kind, reason)]
    document["skipped_submits"] = int(kind == "skip")
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "timeout", observed
    assert bench_run.score({"reflected": 1}, observed) == {"tp": 0, "fp": 0, "fn": 0}


def test_informational_required_stage_event_preserves_completed_empty_run():
    document = report()
    document["events"] = [event("probe", "info", "observation-completed", 200)]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "completed", observed
    assert observed["reflected"] == 0


@pytest.mark.parametrize("unrelated_kind", ["error", "skip"])
def test_incidental_diagnostic_cannot_override_required_timeout(unrelated_kind):
    document = report()
    document["events"] = [event("callback", unrelated_kind), event("http", "error", "timed out")]
    document["skipped_submits"] = int(unrelated_kind == "skip")
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "timeout", observed
    assert bench_run.score({"reflected": 1}, observed)["fn"] == 0


@pytest.mark.parametrize("meta", [None, [], "bad metadata"])
def test_malformed_report_metadata_does_not_complete(meta):
    document = report()
    document["meta"] = meta
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "invalid", observed


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("source", []), ("sink", "bad sink"),
    ("context", None), ("content_type", 1), ("role_verified", True),
    ("triage", "confirmed"), ("evidence_links", "not a list"),
    ("observations", ["not an observation object"]),
])
def test_malformed_r1_finding_fields_do_not_complete(field, value):
    document = report()
    row = candidate()
    row[field] = value
    document["findings"] = [row]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "invalid", observed


@pytest.mark.parametrize("value", [None, "", 12, []])
def test_missing_or_malformed_event_stage_does_not_complete(value):
    document = report()
    row = event("probe", "info")
    row["stage"] = value
    document["events"] = [row]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "invalid", observed


def test_failed_recorded_auth_check_does_not_complete():
    document = report()
    document["meta"] = {"session_check": "failed"}
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] != "completed", observed
    assert observed["ok"] is False


def test_unknown_adverse_stage_is_visible_and_inconclusive():
    document = report()
    document["events"] = [event("future-required-stage")]
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=False)
    assert observed["status"] == "inconclusive", observed
    assert observed["ok"] is False


@pytest.mark.parametrize("value", [0, 2])
def test_skip_counter_must_match_report_events(value):
    document = report()
    document["events"] = [event("callback", "skip")]
    document["skipped_submits"] = value
    assert bench_run._parse_dxadyn_report(document, 0.5, stored=False)["status"] == "invalid"


@pytest.mark.parametrize("checked_pages", [None, 0, -1, False, "2"])
def test_stored_auto_requires_performed_read_window(checked_pages):
    document = report()
    document.update(mode="stored-auto", meta={"candidates": 2, "canary_runs": 1})
    if checked_pages is not None:
        document["meta"]["checked_pages"] = checked_pages
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=True)
    assert observed["status"] != "completed", observed
    assert observed["ok"] is False
    assert bench_run.score({"stored": 1}, observed)["fn"] == 0


def test_complete_stored_auto_zero_findings_preserves_negative_control():
    document = report()
    document.update(mode="stored-auto", meta={"checked_pages": 2, "candidates": 2, "canary_runs": 1})
    observed = bench_run._parse_dxadyn_report(document, 0.5, stored=True)
    assert observed["status"] == "completed", observed
    assert observed["ok"] is True and observed["stored"] == 0


@pytest.mark.parametrize("exit_code", [2, 3, -1])
def test_unexpected_process_exit_overrides_valid_completed_report(monkeypatch, exit_code):
    process_report(monkeypatch, report(), exit_code=exit_code)
    observed = bench_run.run_dxadyn(target(), "http://127.0.0.1:12345", 2)
    assert observed["status"] == "error", observed
    assert observed["ok"] is False
    assert bench_run.score({"reflected": 1}, observed)["fn"] == 0


def test_page_candidates_plus_submit_connection_failure_never_completes(monkeypatch):
    document = report()
    document.update(mode="stored-auto", meta={"checked_pages": 2, "candidates": 2, "canary_runs": 1})
    document["events"] = [event("probe", "skip", "submit:connection-error")]
    document["skipped_submits"] = 1
    process_report(monkeypatch, document)
    observed = bench_run.run_dxadyn(target(stored=True), "http://127.0.0.1:12345", 2)
    assert observed["status"] != "completed", observed
    assert observed["ok"] is False
    assert bench_run.score({"stored": 1}, observed) == {"tp": 0, "fp": 0, "fn": 0}


def test_successful_process_uses_structured_positive_count(monkeypatch):
    document = report()
    second = candidate()
    second["finding_id"] = "fixture-candidate-2"
    document["findings"] = [candidate(), second]
    process_report(monkeypatch, document, exit_code=1, stdout="99 reflected candidate(s)")
    observed = bench_run.run_dxadyn(target(), "http://127.0.0.1:12345", 2)
    assert observed["status"] == "completed" and observed["ok"] is True
    assert observed["reflected"] == 2


def test_successful_process_uses_structured_empty_negative(monkeypatch):
    process_report(monkeypatch, report(), stdout="99 reflected candidate(s)")
    observed = bench_run.run_dxadyn(target(), "http://127.0.0.1:12345", 2)
    assert observed["status"] == "completed" and observed["ok"] is True
    assert observed["reflected"] == 0


def test_console_traceback_literal_cannot_override_valid_completed_report(monkeypatch):
    process_report(monkeypatch, report(), stdout="fixture text: Traceback (most recent call last)")
    observed = bench_run.run_dxadyn(target(), "http://127.0.0.1:12345", 2)
    assert observed["status"] == "completed" and observed["ok"] is True


def test_process_report_mode_must_match_requested_stored_auto(monkeypatch):
    document = report()
    document["mode"] = "stored"
    process_report(monkeypatch, document)
    observed = bench_run.run_dxadyn(target(stored=True), "http://127.0.0.1:12345", 2)
    assert observed["status"] == "invalid", observed


@pytest.mark.parametrize("with_partial_finding", [False, True])
def test_mixed_report_keeps_incomplete_out_of_totals_and_fails_strict_exit(
        monkeypatch, tmp_path, with_partial_finding):
    clean, broken = report(), report()
    broken["events"] = [event("probe", "skip", "submit:connection-error")]
    broken["skipped_submits"] = 1
    if with_partial_finding:
        broken["findings"] = [candidate()]
    cases = [{"id": name, "expect": {"reflected": expected}, "document": document}
             for name, expected, document in [("negative", 0, clean), ("incomplete", 1, broken)]]
    corpus_path = tmp_path / "corpus.json"
    corpus_path.write_text(json.dumps({"corpus_version": "completion-fixture", "targets": cases}), encoding="utf-8")

    def run_one(case, scanners):
        observed = bench_run._parse_dxadyn_report(case["document"], 0, stored=False)
        return {"id": case["id"], "expect": case["expect"], "results": {"dxadyn": {
            "observed": observed, "score": bench_run.score(case["expect"], observed)}}}

    monkeypatch.setattr(bench_run, "run_one", run_one)
    monkeypatch.setenv("BENCH_STRICT", "1")
    out_path = tmp_path / "aggregate.md"
    monkeypatch.setattr(sys, "argv", ["bench/run.py", "--corpus", str(corpus_path),
                                     "--out", str(out_path), "--no-history"])
    assert bench_run.main() == 1
    aggregate = json.loads(out_path.with_suffix(".json").read_text(encoding="utf-8"))
    totals = aggregate["totals"]["dxadyn"]
    assert totals["selected"] == 2 and totals["completed"] == 1
    assert totals["skipped"] + totals["error"] + totals["timeout"] + totals["invalid"] == 1
    assert totals["tp"] == totals["fp"] == totals["fn"] == 0
    rendered = out_path.read_text(encoding="utf-8")
    assert "completed=1" in rendered
    assert "incomplete rows are excluded" in rendered
