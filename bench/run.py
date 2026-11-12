"""Benchmark runner: dxadyn vs (opt-in) DalFox / XSStrike against a corpus.

Zero third-party dependencies. External scanners are auto-detected on PATH
and skipped cleanly if absent — so CI green-path runs on dxadyn alone.

Usage:
    python bench/run.py                       # full corpus, dxadyn only
    python bench/run.py --with dalfox         # add DalFox if on PATH
    python bench/run.py --with dalfox,xsstrike --out bench/results.md
    python bench/run.py --targets mock-reflected-easy,mock-stored-guestbook

Result: one Markdown report (default: bench/results-YYYY-MM-DD.md) plus a
history line appended to bench/history.jsonl (never lost across runs).
"""
from __future__ import annotations
import argparse
from dataclasses import fields
import datetime as _dt
import json
import hashlib
import math
import platform
import re
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Dict, List

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
DXADYN = REPO / "tools" / "dom-xss-analyzer" / "dxadyn.py"

# ---------- corpus loading ----------

def load_corpus(path: pathlib.Path) -> Dict[str, Any]:
    with path.open() as fh:
        return json.load(fh)


# ---------- target lifecycle ----------

def start_mock(handler: str):
    """Bring up the stdlib mock server. Returns a context-manager wrapper."""
    sys.path.insert(0, str(HERE))
    from mock_target import MockServer  # noqa: E402
    return MockServer(port=0)


# ---------- Phase 7.0: docker target adapter --------------------------------
#
# For real OSS targets (Bludit / DVWA / WebGoat / Prestashop / ...) we spin
# up a docker-compose stack, wait for it to become reachable, run the scan,
# then tear it down. The adapter is opt-in - a runner without docker on
# PATH prints one line and skips the docker rows, so CI still passes.
#
# Contract: a docker target in targets.json looks like:
#   {"id": "bludit-3.16", "kind": "docker",
#    "compose_file": "bench/targets/bludit/docker-compose.yml",
#    "url": "http://127.0.0.1:8080/",
#    "ready_path": "/",
#    "expect": {"reflected": 0, "stored": 1, "dom": 0},
#    "budget_seconds": 120}

def _docker_available() -> bool:
    """Docker targets are opt-in: default runs (CI, dev) skip them and
    the report shows a `_note` so the operator knows nothing hung. Set
    `BENCH_ENABLE_DOCKER=1` in the environment to opt in - the sprint
    workflow does this explicitly on the operator's laptop where the
    daemon is up and image pulls are acceptable.

    Even when opted in, `docker` must be on PATH for the adapter to
    actually try; missing binary is a separate condition from opt-in."""
    if os.environ.get("BENCH_ENABLE_DOCKER", "").strip().lower() not in \
            ("1", "true", "yes", "on"):
        return False
    return shutil.which("docker") is not None


def _docker_compose_up(compose_file: str, timeout: int = 120, *, project: str) -> tuple[bool, str]:
    """Bring the stack up in detached mode. Returns (ok, msg)."""
    if not pathlib.Path(compose_file).is_file():
        return False, f"compose file not found: {compose_file}"
    try:
        proc = subprocess.run(
            ["docker", "compose", "-p", project, "-f", compose_file, "up", "-d"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "unknown error")[-400:]
    except subprocess.TimeoutExpired:
        return False, f"docker compose up timed out after {timeout}s"
    except Exception as e:                                # noqa: BLE001
        return False, str(e)
    return True, "up"


def _docker_compose_down(compose_file: str, timeout: int = 60, *, project: str) -> bool:
    """Best-effort teardown. A stuck container is the operator's problem;
    the runner never blocks longer than `timeout` on cleanup."""
    try:
        proc = subprocess.run(
            ["docker", "compose", "-p", project, "-f", compose_file, "down"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return proc.returncode == 0
    except Exception:                                    # noqa: BLE001
        return False


def _wait_for_http(url: str, deadline_s: float = 60) -> bool:
    """Poll only the supplied endpoint; never follow redirects or proxies."""
    import urllib.request
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            req = urllib.request.Request(url, method="GET")
            with opener.open(req, timeout=min(3, max(.001, end - time.monotonic()))) as resp:
                if 200 <= resp.status < 300:
                    return True
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return True  # reachability only; redirect destination was not contacted
        except Exception:                                # noqa: BLE001
            pass
        time.sleep(min(2, max(0, end - time.monotonic())))
    return False


class DockerTarget:
    """Own a unique disposable Compose project, never an existing stack.

    Persistent volumes are retained. Shared resources and host mounts are
    refused before startup; Compose files are trusted local lab definitions.
    """

    def __init__(self, compose_file: str, ready_url: str, ready_timeout: int = 90):
        self.compose_file = compose_file
        self.ready_url = ready_url
        self.ready_timeout = ready_timeout
        self.up_ok = False
        self.project = "dxa-bench-" + uuid.uuid4().hex
        self._owns_project = False
        self.cleanup_failed = False

    def _preflight(self):
        from urllib.parse import urlsplit
        endpoint = urlsplit(self.ready_url)
        if (endpoint.scheme not in ("http", "https") or endpoint.hostname not in ("127.0.0.1", "::1")
                or endpoint.username is not None or endpoint.password is not None):
            raise ValueError("readiness endpoint must be explicit loopback")
        ready_port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
        proc = subprocess.run(
            ["docker", "compose", "-p", self.project, "-f", self.compose_file,
             "config", "--format", "json"],
            capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode:
            raise ValueError("compose configuration unavailable")
        config = json.loads(proc.stdout)
        services = config.get("services", {})
        if not services:
            raise ValueError("compose services missing")
        ready_published = False
        for service in services.values():
            image = service.get("image", "")
            if (not re.fullmatch(r"(?:sha256:|[^\s@]+@sha256:)[0-9a-f]{64}", image)
                    or service.get("pull_policy") != "never" or "build" in service):
                raise ValueError("reviewed local immutable image required")
            if any(service.get(key) for key in ("container_name", "external_links", "volumes_from")):
                raise ValueError("shared container resources refused")
            if any(service.get(key) for key in ("network_mode", "pid", "ipc", "privileged", "devices")):
                raise ValueError("shared host resources refused")
            if any(mount.get("type") != "volume" for mount in service.get("volumes", [])):
                raise ValueError("host mounts refused")
            for port in service.get("ports", []):
                if port.get("host_ip") not in ("127.0.0.1", "::1"):
                    raise ValueError("non-loopback published port refused")
                if (port.get("host_ip") == endpoint.hostname
                        and str(port.get("published")) == str(ready_port)
                        and port.get("protocol", "tcp") == "tcp"):
                    ready_published = True
        if not ready_published:
            raise ValueError("readiness endpoint is not published by this project")
        for kind in ("volumes", "networks", "secrets", "configs"):
            for name, resource in config.get(kind, {}).items():
                if resource.get("external") or resource.get("driver_opts"):
                    raise ValueError("shared compose resources refused")
                if resource.get("driver", "local" if kind == "volumes" else "bridge") != (
                        "local" if kind == "volumes" else "bridge"):
                    raise ValueError("nondefault resource driver refused")
                if resource.get("name", self.project + "_" + name) != self.project + "_" + name:
                    raise ValueError("unowned compose resource name")
                if kind in ("secrets", "configs"):
                    raise ValueError("host configuration resources refused")
        for kind, field in (("container", "ID"), ("volume", "Name"), ("network", "ID")):
            inventory = subprocess.run(
                ["docker", kind, "ls"] + (["--all"] if kind == "container" else []) +
                ["--filter", "label=com.docker.compose.project=" + self.project,
                 "--format", "{{." + field + "}}"],
                capture_output=True, text=True, timeout=30, check=False)
            if inventory.returncode or inventory.stdout.strip():
                raise ValueError("project ownership collision or unavailable inventory")

    def __enter__(self):
        try:
            self._preflight()
        except Exception:
            self._up_msg = "compose ownership preflight failed"
            return self
        # Ownership is established before up so a partial startup is cleaned.
        self._owns_project = True
        ok, msg = _docker_compose_up(self.compose_file, project=self.project)
        self.up_ok = ok
        if not ok:
            self._up_msg = msg
            return self
        # Wait for HTTP readiness before handing control to the runner.
        if not _wait_for_http(self.ready_url, deadline_s=self.ready_timeout):
            self._up_msg = "container up but URL never became reachable"
            self.up_ok = False
        else:
            self._up_msg = "HTTP reachable; application setup and scan oracle not verified"
        return self

    def __exit__(self, *exc):
        if self._owns_project:
            self.cleanup_failed = not _docker_compose_down(self.compose_file, project=self.project)


# ---------- scanner adapters ----------
# Each adapter returns a dict:
#   {"reflected": int, "stored": int, "dom": int, "wall": float, "ok": bool,
#    "raw_tail": str}

def run_dxadyn(target: Dict[str, Any], base_url: str, budget: int) -> Dict[str, Any]:
    url = target["url"].format(port=int(base_url.rsplit(":", 1)[1].split("/", 1)[0]))
    started = time.time()
    if target["expect"]["stored"] > 0:
        cmd = [
            sys.executable, str(DXADYN),
            "--stored", "--target", url,
            "--target-field", (target.get("params") or ["msg"])[0],
            "--auto-check",
            "--auto-check-from", url,
            "--auto-check-max", "5",
            "--csrf-field", target.get("csrf_field", "tokenCSRF"),
        ]
    else:
        # reflected mode: url as positional
        cmd = [sys.executable, str(DXADYN), url]
    try:
        # Console summaries also appear after failed HTTP requests. Only the
        # structured report can distinguish a completed scan from that case.
        with tempfile.TemporaryDirectory(prefix="dxa-http-bench-") as directory:
            report_path = pathlib.Path(directory) / "report.json"
            proc = subprocess.run(
                cmd + ["--json-out", str(report_path)], capture_output=True,
                text=True, timeout=budget, check=False,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode not in (0, 1):
                return {"status": "error", "ok": False, "returncode": proc.returncode,
                        "wall": time.time() - started, "raw_tail": out[-400:]}
            try:
                document = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {"status": "invalid", "ok": False,
                        "reason": "missing or invalid HTTP report", "wall": time.time() - started}
            return _parse_dxadyn_report(document, time.time() - started,
                                        stored=target["expect"]["stored"] > 0,
                                        expected_mode="stored-auto" if target["expect"]["stored"] > 0
                                        else "reflected")
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "ok": False, "wall": time.time() - started}
    except OSError as exc:
        return {"status": "error", "ok": False, "reason": str(exc)}


def _parse_dxadyn_report(document, wall, *, stored, expected_mode=None):
    """Validate R1 observations and the HTTP stages used by this adapter.

    Optional callback/browser/static diagnostics do not establish whether the
    reflected or stored HTTP window finished. Unknown adverse stages cannot
    establish completion until the adapter's stage policy recognizes them.
    """
    invalid = {"status": "invalid", "ok": False, "wall": round(wall, 2),
               "reason": "invalid HTTP report contract"}
    if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
            or document.get("mode") not in (("stored", "stored-auto") if stored else ("reflected",))
            or (expected_mode is not None and document.get("mode") != expected_mode)
            or not isinstance(document.get("findings"), list)
            or not isinstance(document.get("events"), list)
            or not isinstance(document.get("meta"), dict)
            or type(document.get("skipped_submits")) is not int
            or document["skipped_submits"] < 0):
        return invalid
    findings, events, meta = document["findings"], document["events"], document["meta"]
    sys.path.insert(0, str(DXADYN.parent))
    import dxa_evidence as evidence
    finding_fields = {field.name for field in fields(evidence.Finding)}
    try:
        for row in findings:
            if not isinstance(row, dict) or type(row.get("schema_version")) is not int:
                return invalid
            evidence.Finding(**{key: value for key, value in row.items() if key in finding_fields})
        for row in events:
            if (not isinstance(row, dict)
                    or any(not isinstance(row.get(key), str) or not row[key].strip()
                           for key in ("stage", "reason"))):
                return invalid
            evidence.ReportEvent(**row)
    except (TypeError, ValueError, OverflowError):
        return invalid

    # R1's historical counter name covers every skip event, not only submits.
    if document["skipped_submits"] != sum(row["kind"] == "skip" for row in events):
        return invalid
    session_check = meta.get("session_check", "not-requested")
    if not isinstance(session_check, str) or session_check not in ("passed", "failed", "not-requested"):
        return invalid

    required_stages = {
        "http", "scope", "csrf", "probe", "crawl", "submit", "read", "check",
        "auth-flow", "flow", "login", "auth-check", document["mode"],
    }
    if stored:
        required_stages.add("stored-auto")
    incidental_stages = {
        "callback", "browser", "browser-navigation", "browser-instrumentation",
        "static-read", "static-discovery", "static-filter", "static-inline-html", "mutation",
    }
    adverse = [row for row in events if row["kind"] != "info"]
    required = [row for row in adverse if row["stage"] in required_stages]
    incidental = [row for row in adverse if row["stage"] in incidental_stages]
    unknown = [row for row in adverse
               if row["stage"] not in required_stages | incidental_stages]
    details = {"wall": round(wall, 2), "ok": False,
               "event_counts": {"required": len(required), "incidental": len(incidental),
                                "unknown": len(unknown)}}
    if session_check == "failed":
        return dict(details, status="error", reason="recorded authentication check failed")
    if any(re.search(r"\b(?:timeout(?:error)?|timed\s*out)\b", row["reason"], re.I)
           for row in required):
        return dict(details, status="timeout", reason="required HTTP stage timed out")
    if any(row["kind"] == "error" for row in required):
        return dict(details, status="error", reason="required HTTP stage failed")
    if required:
        return dict(details, status="skipped", reason="required HTTP observation was skipped")
    if unknown:
        return dict(details, status="inconclusive", reason="unrecognized adverse report stage")

    if document["mode"] == "stored-auto":
        counters = [meta.get(key) for key in ("checked_pages", "candidates", "canary_runs")]
        if any(type(value) is not int or value < 0 for value in counters):
            return invalid
        checked_pages, candidates, canary_runs = counters
        if checked_pages > candidates:
            return invalid
        if not canary_runs or checked_pages < max(candidates, canary_runs) or not checked_pages:
            return dict(details, status="inconclusive", reason="stored HTTP observation window is incomplete")
    return {**details, "status": "completed", "ok": True,
            "reflected": 0 if stored else len(findings),
            "stored": len(findings) if stored else 0, "dom": 0,
            "measurement": "candidate-counts-not-confirmed-xss"}


def _parse_dxadyn(out: str, wall: float) -> Dict[str, Any]:
    """Extract verdict counts from dxadyn stdout.

    dxadyn prints a summary line like:
      '1 reflected candidate(s) - 1 EXECUTABLE ...'
      '1 unique stored candidate(s) - 1 EXECUTABLE ...'
    and per-finding lines with '[EXECUTABLE]' or '[breakout-req]'.
    """
    import re
    reflected = 0
    stored = 0
    m = re.search(r"(\d+)\s+reflected candidate", out)
    if m:
        reflected = int(m.group(1))
    m = re.search(r"(\d+)\s+(?:unique\s+)?stored candidate", out)
    if m:
        stored = int(m.group(1))
    return {
        "reflected": reflected,
        "stored": stored,
        "dom": 0,  # Phase 2
        "wall": round(wall, 2),
        "ok": False,
        "status": "error",  # Legacy display parser cannot establish completion.
        "measurement": "candidate-counts-not-confirmed-xss",
        "raw_tail": out[-400:],
    }


def run_dalfox(target: Dict[str, Any], base_url: str, budget: int) -> Dict[str, Any]:
    if not shutil.which("dalfox"):
        return {"skipped": "dalfox not on PATH"}
    url = target["url"].format(port=int(base_url.rsplit(":", 1)[1].split("/", 1)[0]))
    started = time.time()
    try:
        proc = subprocess.run(
            ["dalfox", "url", url, "--no-color", "--silence"],
            capture_output=True, text=True, timeout=budget, check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "ok": False, "wall": time.time() - started}
    except OSError as exc:
        return {"status": "error", "ok": False, "reason": str(exc)}
    if proc.returncode != 0:
        return {"status": "error", "ok": False, "returncode": proc.returncode}
    lo = out.lower()
    return {
        "reflected": lo.count("[poc]") + lo.count("vuln"),
        "stored": 0,
        "dom": lo.count("dom"),
        "wall": round(time.time() - started, 2),
        "ok": True,
        "raw_tail": out[-400:],
    }


def run_xsstrike(target: Dict[str, Any], base_url: str, budget: int) -> Dict[str, Any]:
    if not shutil.which("xsstrike"):
        return {"skipped": "xsstrike not on PATH"}
    url = target["url"].format(port=int(base_url.rsplit(":", 1)[1].split("/", 1)[0]))
    started = time.time()
    try:
        proc = subprocess.run(
            ["xsstrike", "-u", url, "--skip"],
            capture_output=True, text=True, timeout=budget, check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "ok": False, "wall": time.time() - started}
    except OSError as exc:
        return {"status": "error", "ok": False, "reason": str(exc)}
    if proc.returncode != 0:
        return {"status": "error", "ok": False, "returncode": proc.returncode}
    lo = out.lower()
    return {
        "reflected": lo.count("payload:") + lo.count("vulnerable"),
        "stored": 0,
        "dom": 0,
        "wall": round(time.time() - started, 2),
        "ok": True,
        "raw_tail": out[-400:],
    }


SCANNERS: Dict[str, Callable] = {
    "dxadyn": run_dxadyn,
    "dalfox": run_dalfox,
    "xsstrike": run_xsstrike,
}


def proof_corpus(browser_path=None):
    """Small versioned execution corpus, entirely in disposable loopback labs."""
    targets = []
    cases = (
        ("raw", True, "Raw HTML image onerror assigns the submitted canary.", "/comments", "comment", "/comments", "reader", None),
        ("fixed", False, "HTML encoding leaves the submitted image payload as text.", "/comments", "comment", "/comments", "reader", None),
        ("json", False, "An application/json response does not execute the submitted image markup.", "/comments", "comment", "/comments", "reader", None),
        ("dialog", False, "An ordinary application dialog never assigns the submitted canary.", "/comments", "comment", "/comments", "reader", None),
        ("delayed", True, "After 150 ms the submitted image enters innerHTML within the 400 ms window.", "/comments", "comment", "/comments", "reader", None),
        ("eval", True, "Native direct eval reads a function-local binding before inserting the submitted image.", "/comments", "comment", "/comments", "reader", None),
        ("title", False, "The image payload remains inert title RCDATA without a closing title tag.", "/comments", "comment", "/comments", "reader", None),
        ("textarea", False, "The image payload remains inert textarea RCDATA without a closing textarea tag.", "/comments", "comment", "/comments", "reader", None),
        ("resource-callback", False, "Escaped payload plus a handler-free image requests its CID URL; HTTP callback is not execution.", "/comments", "comment", "/comments", "reader", None),
        ("sanitized-then-raw", True, "The same input is rendered escaped and raw; only raw output executes the canary.", "/comments", "comment", "/comments", "reader", None),
        ("identity-sanitizer", True, "A deliberately identity sanitizer leaves the submitted canary executable.", "/comments", "comment", "/comments", "reader", None),
        ("editor-raw", True, "The editor-role fixture renders the submitted note as raw HTML.", "/notes", "text", "/review", "editor", None),
        ("editor-fixed", False, "The editor-role fixture HTML-encodes the submitted note.", "/notes", "text", "/review", "editor", None),
        ("iframe", True, "The submitted canary executes in the fixture's explicitly expected same-origin /frame.", "/comments", "comment", "/comments", "reader", ["/frame"]),
        ("comment", False, "The submitted image remains inside an HTML comment without a comment terminator.", "/comments", "comment", "/comments", "reader", None),
        ("template", False, "The submitted image remains in inert template content outside the active document.", "/comments", "comment", "/comments", "reader", None),
        ("template-activated", True, "The application imports the submitted image from inert template content into the active document.", "/comments", "comment", "/comments", "reader", None),
    )
    for mode, executes, rationale, source_path, parameter, read_path, role, frame_paths in cases:
        identity = f"proof-v4:{mode}:POST:{source_path}:{parameter}:{read_path}:{role}"
        expected_frame_paths = frame_paths if frame_paths is not None else [read_path]
        targets.append({"id": "proof-" + mode, "kind": "proof-lab", "mode": mode,
                        "case_id": identity, "expected_ids": [identity] if executes else [],
                        "expected_identity": {"method": "POST", "source_path": source_path,
                                              "parameter": parameter, "read_path": read_path, "role": role},
                        "expected_frame_paths": expected_frame_paths,
                        "oracle_rationale": rationale, "observe_ms": 400,
                        "expect": {}, "browser_path": browser_path, "budget_seconds": 30})
    return {"corpus_version": "loopback-proof/4", "targets": targets}


def adapt_proof(target, proof, base_url, fixture_observation=None):
    """Validate producer evidence before assigning the stable fixture identity.

    Negative completion means only no matching canary in this labelled fixture's
    observation window. It is never a safe-target or vulnerability verdict.
    A completed window is scored independently of the expected label; a missed
    positive is FN. Producer inconclusive is retained in the nested proof.
    """
    observed = {"status": "invalid", "ok": False, "findings": [], "proof": proof,
                "measurement": "correlated-browser-execution-not-vulnerability"}
    if not isinstance(proof, dict):
        return observed
    if proof.get("status") == "error":
        observed["status"] = "error"
        return observed
    events, proofs = proof.get("events"), proof.get("proofs")
    if (not isinstance(events, list) or not all(isinstance(e, dict) for e in events)
            or not isinstance(proofs, list) or not all(isinstance(p, dict) for p in proofs)):
        return observed
    no_canary = any(e.get("stage") == "observe" and e.get("reason") == "no-canary-within-window"
                    and e.get("kind") == "info" for e in events)
    identity = target.get("expected_identity", {
        "method": "POST", "source_path": "/comments", "parameter": "comment",
        "read_path": "/comments", "role": "reader"})
    identity_fields = {"method", "source_path", "parameter", "read_path", "role"}
    if (not isinstance(identity, dict) or set(identity) != identity_fields
            or any(not isinstance(identity.get(key), str) or not identity[key]
                   for key in identity_fields)
            or any(not identity[path_key].startswith("/") or identity[path_key].startswith("//")
                   or any(char in identity[path_key] for char in "?#")
                   for path_key in ("source_path", "read_path"))):
        return observed
    expected_source_url = base_url + identity.get("source_path", "/comments")
    expected_url = base_url + identity.get("read_path", "/comments")
    expected_frame_paths = target.get("expected_frame_paths")
    if expected_frame_paths is None:
        expected_frame_paths = [identity.get("read_path", "/comments")]
    if (not isinstance(expected_frame_paths, list) or not expected_frame_paths
            or any(not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                   or any(char in path for char in "?#") for path in expected_frame_paths)):
        return observed
    expected_frame_urls = {base_url + path for path in expected_frame_paths}
    common = (proof.get("schema") == "dxa-browser-proof/1"
              and proof.get("http_session_checked") is True
              and proof.get("browser_session_checked") is True
              and proof.get("session_role") == identity.get("role", "reader")
              and proof.get("source") == {"url": expected_source_url,
                                           "parameter": identity.get("parameter", "comment"),
                                           "method": identity.get("method", "POST")}
              and proof.get("read_url") == expected_url
              and proof.get("read_status") == 200 and proof.get("submit_status") == 201
              and type(proof.get("observe_ms")) is int
              and proof["observe_ms"] == target.get("observe_ms", 400)
              and isinstance(proof.get("canary_id"), str) and bool(proof["canary_id"])
              and all(e.get("kind") == "info" for e in events))
    if not common:
        return observed
    if target.get("mode") == "resource-callback":
        hits = fixture_observation.get("resource_callback_hits", {}) if isinstance(fixture_observation, dict) else {}
        count = hits.get(proof["canary_id"], 0) if isinstance(hits, dict) else 0
        observed["callback_count"] = count if type(count) is int and count >= 0 else 0
        observed["callback_observed"] = observed["callback_count"] > 0
    if proof.get("status") == "execution-observed" and proof.get("execution_observed") is True:
        if no_canary or not proofs or any(p.get("canary_id") != proof["canary_id"]
                             or p.get("frame_url") not in expected_frame_urls
                             or p.get("event") != "matching-browser-canary" for p in proofs):
            return observed
        observed.update(status="completed", ok=True, findings=[{
            "finding_id": target["case_id"], "evidence": "execution-observed",
            "canary_matched": True, "triage": "unreviewed"}])
    elif (proof.get("status") == "inconclusive" and proof.get("execution_observed") is False
          and not proofs and no_canary):
        if target.get("mode") == "resource-callback" and not observed["callback_observed"]:
            observed["reason"] = "resource-callback-not-observed"
            return observed
        observed["status"] = "completed"
        observed["ok"] = True
        observed["negative_window_completed"] = True
    return observed


def _run_dxaprove_local(target):
    sys.path.insert(0, str(DXADYN.parent))
    import dxaprove
    from dxa_proof_lab import lab
    started = time.monotonic()
    with lab(target["mode"]) as (spec, state):
        spec["observe_ms"] = target["observe_ms"]
        proof = dxaprove.run(spec, target.get("browser_path"))
        fixture_observation = {"resource_callback_hits": dict(state["resource_callback_hits"])}
        result = adapt_proof(target, proof, spec["origin"], fixture_observation)
        result["fixture_observation"] = fixture_observation
    result["wall"] = round(time.monotonic() - started, 2)
    return result


def run_dxaprove(target):
    """Run a disposable proof lab under a parent-enforced wall-clock budget."""
    sys.path.insert(0, str(HERE))
    from process_control import OwnedProcess
    budget = float(target.get("budget_seconds", 30))
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("invalid proof budget")
    started = time.monotonic()
    worker = OwnedProcess([sys.executable, str(HERE / "proof_worker.py")])
    try:
        output = worker.communicate(json.dumps(target, allow_nan=False),
                                    max(0.001, budget - (time.monotonic() - started)))
        if worker.proc.returncode:
            raise RuntimeError("proof worker failed")
        result = json.loads(output)
    finally:
        worker.close()
    if isinstance(result, dict):
        result["wall"] = round(time.monotonic() - started, 2)
    return result


def validate_proof_result(observed):
    """Reject malformed adapter output before it reaches scoring or totals."""
    if not isinstance(observed, dict):
        raise ValueError("invalid adapter object")
    status = observed.get("status")
    if status not in ("completed", "error", "timeout", "invalid", "inconclusive", "skipped"):
        raise ValueError("invalid adapter status")
    findings = observed.get("findings")
    if not isinstance(findings, list) or any(not isinstance(f, dict) for f in findings):
        raise ValueError("invalid adapter findings")
    for finding in findings:
        if (not isinstance(finding.get("finding_id"), str) or not finding["finding_id"]
                or finding.get("evidence") != "execution-observed"
                or finding.get("canary_matched") is not True):
            raise ValueError("invalid adapter finding")
    wall = observed.get("wall", 0)
    if type(wall) not in (int, float) or not math.isfinite(wall) or wall < 0:
        raise ValueError("invalid adapter wall time")
    if observed.get("ok") is not (status == "completed"):
        raise ValueError("contradictory adapter completion")
    if status == "completed" and not findings and observed.get("negative_window_completed") is not True:
        raise ValueError("missing completed observation window")
    if findings and observed.get("negative_window_completed"):
        raise ValueError("contradictory positive and negative observation")
    if status != "completed" and findings:
        raise ValueError("incomplete adapter findings")
    json.dumps(observed, allow_nan=False)
    return observed


# ---------- scoring ----------

def score(expected: Dict[str, int], observed: Dict[str, Any]) -> Dict[str, int]:
    if observation_status(observed) != "completed":
        return {"tp": 0, "fp": 0, "fn": 0}
    tp = fp = fn = 0
    for cls in ("reflected", "stored", "dom"):
        want = int(expected.get(cls, 0))
        got = int(observed.get(cls, 0))
        if want > 0 and got > 0:
            tp += min(want, got)
            fn += max(want - got, 0)
            if got > want:
                fp += got - want
        elif want == 0 and got > 0:
            fp += got
        elif want > 0 and got == 0:
            fn += want
    return {"tp": tp, "fp": fp, "fn": fn}


def observation_status(observed: Dict[str, Any]) -> str:
    if "skipped" in observed:
        return "skipped"
    return observed.get("status", "error" if observed.get("ok") is False else "completed")


def score_findings(expected_ids, findings, *, status="completed"):
    """Match stable corpus IDs, only for correlated browser execution evidence.

    IDs identify labelled source/sink/role cases, never random attempt canaries.
    Candidate/reflection/callback observations cannot count as execution TP.
    """
    if status != "completed":
        return {"tp": 0, "fp": 0, "fn": 0, "evaluated": False}
    expected = set(expected_ids)
    observed = {f["finding_id"] for f in findings
                if f.get("evidence") == "execution-observed" and f.get("canary_matched") is True}
    return {"tp": len(expected & observed), "fp": len(observed - expected),
            "fn": len(expected - observed), "evaluated": True}


def strict_failed(report):
    totals = report["totals"].get("dxaprove", report["totals"].get("dxadyn", {}))
    return not totals.get("completed") or any(totals.get(k, 0) for k in
        ("fp", "fn", "error", "timeout", "skipped", "invalid", "inconclusive"))


# ---------- explicit product-control adapter (never vulnerability scoring) --

_BLUDIT_CONTROL_ID = "bludit-3.16.2-admin-controls"
_BLUDIT_CASES = (("raw-admin-content", True), ("escaped-admin-content", False))
_BLUDIT_STAGES = {"preflight", "startup", "ownership", "port", "readiness", "scope", "http",
                  "bootstrap", "login", "submit", "browser", "acceptance",
                  "cleanup", "report", "adapter"}
_BLUDIT_REASONS = {
    "command-timeout", "command-unavailable", "command-failed",
    "project-collision", "invalid-project-name", "fresh-installer-required",
    "installer-timeout", "session-not-verified", "anonymous-login-form-required",
    "unexpected-redirect", "login-form-unavailable", "invalid-proof",
    "invalid-browser-version", "proof-case-mismatch", "invalid-observation",
    "control-mismatch", "browser-dependency-unavailable", "browser-unavailable",
    "reader-unavailable", "fixture-readback-mismatch", "unexpected-error",
    "cleanup-failed", "owned-resources-remain", "observation-write-failed",
    "runner-exception", "invalid-adapter-result", "invalid-browser-path",
    "invalid-compose-path", "ci-execution-refused", "docker-unavailable",
    "invalid-loopback-port", "invalid-origin", "foreign-url", "response-too-large",
    "image-declares-volumes", "single-container-required", "ambiguous-container",
    "port-inspect-mismatch", "ambiguous-network",
    "invalid-config", "unsupported-compose-resource", "two-services-required",
    "invalid-service", "unsupported-service-option", "immutable-image-required",
    "invalid-attachments", "unexpected-network-attachment", "isolated-app-required",
    "reviewed-healthcheck-required", "fixed-proxy-command-required", "single-port-required",
    "ephemeral-loopback-required", "two-networks-required", "invalid-network",
    "owned-network-required", "unknown-service", "invalid-container",
    "invalid-container-config", "foreign-container", "image-or-mount-mismatch",
    "runtime-command-mismatch", "invalid-host-config", "unsafe-runtime",
    "invalid-network-settings", "invalid-runtime-networks", "unexpected-runtime-networks",
    "missing-service-alias", "container-not-running", "unexpected-port-binding",
    "app-port-published", "invalid-network-inspect", "unknown-network",
    "unexpected-network-options", "network-not-owned", "invalid-network-members",
    "unexpected-network-members", "timeout",
}


def _sanitized_bludit_event(event):
    """Keep only bounded adapter codes; never forward exception or HTTP text."""
    if not isinstance(event, dict):
        raise ValueError("invalid product-control event")
    stage, kind, reason = event.get("stage"), event.get("kind"), event.get("reason")
    if stage not in _BLUDIT_STAGES or kind not in ("error", "info") or reason not in _BLUDIT_REASONS:
        raise ValueError("invalid product-control event")
    return {"stage": stage, "kind": kind, "reason": reason}


def validate_bludit_control(result):
    """Validate and reduce standalone Bludit observations to a safe control row.

    These admin-authored controls are product behavior checks. They are never
    scanner findings and are intentionally not passed through score()/totals.
    """
    if not isinstance(result, dict) or result.get("schema") != "dxa-bludit-lab/1":
        raise ValueError("invalid product-control result")
    if (result.get("product") != "Bludit" or result.get("embedded_version") != "3.16.2"
            or result.get("triage") != "by-design"):
        raise ValueError("invalid product-control identity")
    status, cleanup = result.get("status"), result.get("cleanup_status")
    if status not in ("passed", "error") or cleanup not in ("passed", "error", "not-started"):
        raise ValueError("invalid product-control status")
    rows = result.get("cases")
    if not isinstance(rows, list) or len(rows) > len(_BLUDIT_CASES):
        raise ValueError("incomplete product-control cases")
    cases = []
    expected_by_id = dict(_BLUDIT_CASES)
    case_positions = {case_id: index for index, (case_id, _) in enumerate(_BLUDIT_CASES)}
    previous_position = -1
    for row in rows:
        if not isinstance(row, dict) or row.get("case_id") not in expected_by_id:
            raise ValueError("product-control case identity mismatch")
        case_id = row["case_id"]
        expected = expected_by_id[case_id]
        position = case_positions[case_id]
        if position <= previous_position:
            raise ValueError("product-control case order mismatch")
        previous_position = position
        observed, matched = row.get("execution_observed"), row.get("matched")
        if (type(row.get("expected_execution")) is not bool or row["expected_execution"] is not expected
                or type(observed) is not bool or type(matched) is not bool
                or row.get("status") != ("execution-observed" if observed else "no-execution-observed")
                or row.get("observation_ms") != 1000 or matched is not (observed == expected)):
            raise ValueError("invalid product-control observation")
        cases.append({"case_id": case_id, "expected_execution": expected,
                      "execution_observed": observed, "matched": matched,
                      "status": row["status"], "observation_ms": 1000})
    events = result.get("events")
    if not isinstance(events, list):
        raise ValueError("invalid product-control events")
    safe_events = [_sanitized_bludit_event(event) for event in events]
    if status == "passed" and (cleanup != "passed" or len(cases) != len(_BLUDIT_CASES)
                                or not all(case["matched"] for case in cases) or safe_events):
        raise ValueError("contradictory product-control success")
    if status == "error" and not safe_events:
        raise ValueError("product-control error lacks bounded reason")
    return {"id": _BLUDIT_CONTROL_ID, "kind": "product-control", "adapter": "bludit",
            "status": status if cleanup == "passed" or cleanup == "not-started" else "error",
            "triage": "by-design", "cleanup_status": cleanup, "cases": cases,
            "events": safe_events}


def _bludit_failure(reason="invalid-adapter-result", cleanup="not-started", events=None):
    if cleanup not in ("passed", "error", "not-started"):
        cleanup = "not-started"
    safe_events = []
    for event in events if isinstance(events, list) else []:
        try:
            safe_events.append(_sanitized_bludit_event(event))
        except ValueError:
            continue
    if not safe_events:
        safe_events = [{"stage": "adapter", "kind": "error", "reason": reason}]
    return {"id": _BLUDIT_CONTROL_ID, "kind": "product-control", "adapter": "bludit",
            "status": "error", "triage": "by-design", "cleanup_status": cleanup,
            "cases": [], "events": safe_events}


def run_bludit_control(*, compose_file=None, browser=None, adapter_class=None):
    """Run the pinned local product controls only when explicitly requested."""
    if os.environ.get("CI", "").strip().lower() in ("1", "true", "yes", "on"):
        return _bludit_failure("ci-execution-refused", events=[{"stage": "preflight", "kind": "error",
                                                                 "reason": "ci-execution-refused"}])
    if not isinstance(browser, str) or not pathlib.Path(browser).is_file():
        return _bludit_failure("invalid-browser-path", events=[{"stage": "browser", "kind": "error",
                                                                  "reason": "invalid-browser-path"}])
    compose = pathlib.Path(compose_file) if compose_file else HERE / "targets" / "bludit" / "local-inspected.yml"
    if not compose.is_file():
        return _bludit_failure("invalid-compose-path", events=[{"stage": "preflight", "kind": "error",
                                                                  "reason": "invalid-compose-path"}])
    try:
        if adapter_class is None:
            sys.path.insert(0, str(HERE))
            from bludit_adapter import BluditAdapter
            adapter_class = BluditAdapter
        with tempfile.TemporaryDirectory(prefix="dxa-bludit-control-") as temp_dir:
            adapter = adapter_class(compose_file=str(compose.resolve()))
            result = adapter.run(str(pathlib.Path(temp_dir) / "result"), browser)
        try:
            return validate_bludit_control(result)
        except ValueError:
            cleanup = result.get("cleanup_status", "not-started") if isinstance(result, dict) else "not-started"
            events = result.get("events") if isinstance(result, dict) else None
            return _bludit_failure("invalid-adapter-result", cleanup, events)
    except Exception:
        return _bludit_failure("runner-exception")


# ---------- runner ----------

def run_one(target: Dict[str, Any], scanners: List[str]) -> Dict[str, Any]:
    row: Dict[str, Any] = {"id": target["id"], "expect": target["expect"], "results": {}}

    if target["kind"] == "proof-lab":
        if scanners != ["dxaprove"]:
            raise ValueError("cannot mix execution and candidate measurements")
        row["expected_ids"] = target["expected_ids"]
        row["expected_identity"] = target["expected_identity"]
        row["expected_frame_paths"] = target.get("expected_frame_paths", [target["expected_identity"]["read_path"]])
        row["oracle_rationale"] = target["oracle_rationale"]
        row["observe_ms"] = target["observe_ms"]
        if "mode" not in target:
            raise KeyError("mode")
        started = time.monotonic()
        try:
            observed = validate_proof_result(run_dxaprove(target))
        except Exception as exc:
            # Preserve case coverage without exporting exception contents.
            status = "timeout" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else "error"
            observed = {"status": status, "ok": False, "findings": [],
                        "reason": "proof-runner-" + status,
                        "wall": round(time.monotonic() - started, 2)}
        row["results"]["dxaprove"] = {"observed": observed, "score": score_findings(
            target["expected_ids"], observed["findings"], status=observed["status"])}
        return row

    budget = int(target.get("budget_seconds", 60))
    if target["kind"] == "mock":
        with start_mock(target["handler"]) as srv:
            base_url = f"http://127.0.0.1:{srv.port}"
            for name in scanners:
                fn = SCANNERS[name]
                observed = fn(target, base_url, budget)
                row["results"][name] = {
                    "observed": observed,
                    "score": score(target["expect"], observed),
                }
        return row

    if target["kind"] == "docker":
        # Phase 7.0: real docker-composed target.
        if not _docker_available():
            row["results"]["_note"] = (
                "docker target skipped - set BENCH_ENABLE_DOCKER=1 and "
                "ensure docker is on PATH to opt in on your operator "
                "laptop; CI leaves these off by design")
            return row
        compose_file = target.get("compose_file")
        ready_url = target.get("url") or ""
        with DockerTarget(compose_file, ready_url,
                          ready_timeout=target.get("ready_timeout", 90)) as dt:
            row["docker_project"] = dt.project
            if not dt.up_ok:
                row["results"]["_note"] = f"docker setup: {dt._up_msg}"
                for name in scanners:
                    row["results"][name] = {"observed": {"status": "error", "ok": False},
                                            "score": {"tp": 0, "fp": 0, "fn": 0}}
            else:
                base_url = ready_url.rstrip("/")
                for name in scanners:
                    fn = SCANNERS[name]
                    observed = fn(target, base_url, budget)
                    row["results"][name] = {
                        "observed": observed,
                        "score": score(target["expect"], observed),
                    }
        if dt.cleanup_failed:
            row["results"]["_note"] = "docker cleanup failed; owned project retained for operator retry"
            for name in scanners:
                row["results"][name] = {
                    "observed": {"status": "error", "ok": False, "reason": "docker-cleanup-failed"},
                    "score": {"tp": 0, "fp": 0, "fn": 0}}
        return row

    row["results"]["_note"] = f"kind={target['kind']} not runnable in this session"
    return row


def run_all(corpus: Dict[str, Any], scanners: List[str], only: List[str] | None) -> Dict[str, Any]:
    proof_mode = "dxaprove" in scanners
    if proof_mode and (scanners != ["dxaprove"] or any(t.get("kind") != "proof-lab" for t in corpus["targets"])):
        raise ValueError("cannot mix execution and candidate measurements")
    unknown = set(only or []) - {t['id'] for t in corpus['targets']}
    if unknown:
        raise ValueError(f"Unknown target IDs: {sorted(unknown)}")
    rows = []
    for tgt in corpus["targets"]:
        if only and tgt["id"] not in only:
            continue
        rows.append(run_one(tgt, scanners))
    totals = {s: dict(tp=0, fp=0, fn=0, wall=0.0, selected=len(rows),
                      completed=0, skipped=0, error=0, timeout=0, invalid=0, inconclusive=0) for s in scanners}
    for row in rows:
        for s in scanners:
            r = row["results"].get(s)
            if not r:
                totals[s]["skipped"] += 1
                continue
            status = observation_status(r["observed"])
            totals[s][status if status in ("completed", "skipped", "timeout", "invalid", "inconclusive") else "error"] += 1
            for k in ("tp", "fp", "fn"):
                totals[s][k] += r["score"][k]
            totals[s]["wall"] += float(r["observed"].get("wall", 0))
    return {
        "run_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "measurement": ("correlated-browser-execution; not confirmed vulnerability accuracy" if proof_mode
                        else "legacy-candidate-counts; not confirmed XSS accuracy"),
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "runner_sha256": hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
                        "scanner_sha256": hashlib.sha256((DXADYN.with_name("dxaprove.py") if proof_mode else DXADYN).read_bytes()).hexdigest(),
                        "fixture_sha256": hashlib.sha256((DXADYN.with_name("dxa_proof_lab.py") if proof_mode else HERE / "mock_target.py").read_bytes()).hexdigest(),
                        "corpus_sha256": hashlib.sha256(json.dumps(corpus, sort_keys=True).encode()).hexdigest()},
        "corpus_version": corpus.get("corpus_version", "?"),
        "scanners": scanners,
        "rows": rows,
        "totals": totals,
    }


# ---------- reporting ----------

def render_md(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"# Benchmark run — {report['run_at']}")
    lines.append("")
    lines.append(f"- corpus: `{report['corpus_version']}`")
    lines.append(f"- scanners: {', '.join(report['scanners'])}")
    lines.append(f"- measurement: {report.get('measurement', 'unspecified')}")
    for name, total in report['totals'].items():
        lines.append(f"- {name} coverage: " + ', '.join(f"{key}={total.get(key, 0)}" for key in
                     ('selected', 'completed', 'skipped', 'error', 'timeout', 'invalid', 'inconclusive')))
        if report.get("measurement", "").startswith("correlated-browser-execution"):
            selected = total.get("selected", 0)
            ratio = f"{total.get('completed', 0)}/{selected}" if selected else "n/a"
            lines.append(f"- {name} completed/selected coverage ratio: {ratio}")
            lines.append(f"- {name} accuracy denominator: completed rows only; incomplete rows are excluded and fail strict acceptance; selected=0 is n/a, not a safe or true-negative result")
        else:
            selected = total.get("selected", 0)
            ratio = f"{total.get('completed', 0)}/{selected}" if selected else "n/a"
            lines.append(f"- For {name}, completed/selected coverage is {ratio}.")
            lines.append(f"- For {name}, incomplete rows are excluded from candidate-count totals and fail strict acceptance.")
    lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.append("| scanner | TP | FP | FN | wall (s) |")
    lines.append("|---|---:|---:|---:|---:|")
    for s, t in report["totals"].items():
        lines.append(f"| {s} | {t['tp']} | {t['fp']} | {t['fn']} | {round(t['wall'], 2)} |")
    lines.append("")
    controls = report.get("product_controls", [])
    if controls:
        lines.append("## Product controls (by-design; excluded from vulnerability scoring)")
        lines.append("")
        for control in controls:
            lines.append(f"### {control['id']}")
            lines.append(f"- status: {control['status']}; cleanup: {control['cleanup_status']}; triage: {control['triage']}")
            lines.append("- case | expected execution | observed execution | matched")
            for case in control["cases"]:
                lines.append(f"- {case['case_id']} | {str(case['expected_execution']).lower()} | "
                             f"{str(case['execution_observed']).lower()} | {str(case['matched']).lower()}")
            for event in control["events"]:
                lines.append(f"- adapter event: {event['stage']}/{event['reason']}")
        lines.append("")
    for control in report.get("operational_controls", []):
        lines.append("## Auth/CSRF operational controls (excluded from XSS accuracy)")
        lines.append("")
        lines.append(f"- expected failure controls passed/selected: {control['passed']}/{control['selected']}")
        lines.append("- Acceptance checks intended error stages; no TP/FP/FN or completed-negative credit.")
        lines.append(f"- source SHA-256: {control.get('source_sha256', 'unavailable')}")
        for case in control["rows"]:
            lines.append(f"- {case['case_id']}: matched={case['control_passed']}; "
                         f"scanner={case['scanner_status']}; expected stage={case.get('expected_stage', 'unavailable')}; "
                         f"cleanup={case.get('cleanup_status', 'unavailable')}")
        lines.append("")
    lines.append("## Per-target")
    lines.append("")
    for row in report["rows"]:
        lines.append(f"### {row['id']}")
        if "docker_project" in row:
            lines.append(f"- owned Docker project: `{row['docker_project']}` (volumes retained)")
        exp = row["expect"]
        if "expected_ids" in row:
            lines.append(f"- expected execution case IDs: {row['expected_ids']}")
            lines.append(f"- expected identity: {json.dumps(row['expected_identity'], sort_keys=True)}")
            lines.append(f"- expected proof frame paths: {json.dumps(row.get('expected_frame_paths', []), sort_keys=True)}")
            lines.append(f"- oracle: {row['oracle_rationale']}")
            lines.append(f"- observation window: {row['observe_ms']} ms")
        else:
            lines.append(f"- expected: reflected={exp.get('reflected', 0)} stored={exp.get('stored', 0)} dom={exp.get('dom', 0)}")
        for s, r in row["results"].items():
            if s.startswith("_"):
                lines.append(f"- {s}: {r}")
                continue
            obs = r.get("observed", {})
            sc = r.get("score", {})
            if "callback_count" in obs:
                lines.append(f"- matching resource callback count: {obs['callback_count']} (not JavaScript proof)")
            if observation_status(obs) != "completed":
                lines.append(f"- **{s}**: {observation_status(obs)} (not evaluated)")
            elif "findings" in obs:
                lines.append(f"- **{s}**: execution TP={sc['tp']} FP={sc['fp']} FN={sc['fn']}; "
                             f"negative window completed={obs.get('negative_window_completed', False)} ({obs.get('wall', 0)}s)")
            else:
                lines.append(
                    f"- **{s}**: reflected={obs.get('reflected', 0)} "
                    f"stored={obs.get('stored', 0)} dom={obs.get('dom', 0)} "
                    f"— TP={sc.get('tp', 0)} FP={sc.get('fp', 0)} FN={sc.get('fn', 0)} "
                    f"({obs.get('wall', 0)}s)"
                )
        lines.append("")
    return "\n".join(lines) + "\n"


def append_history(report: Dict[str, Any], history_path: pathlib.Path) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a") as fh:
        fh.write(json.dumps({
            "run_at": report["run_at"],
            "corpus_version": report["corpus_version"],
            "totals": report["totals"],
        }) + "\n")


# ---------- cli ----------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=str(HERE / "targets.json"))
    ap.add_argument("--with", dest="with_", default="", help="extra scanners, comma-separated: dalfox,xsstrike")
    ap.add_argument("--targets", default="", help="comma-separated target ids; empty = all")
    ap.add_argument("--out", default="")
    ap.add_argument("--proof-suite", action="store_true", help="isolated loopback execution corpus; no legacy candidate totals")
    ap.add_argument("--browser", help="Chrome/Chromium executable for proof suite or auth failure controls")
    ap.add_argument("--auth-failure-controls", action="store_true",
                    help="run six isolated auth/CSRF expected-failure controls; excluded from XSS accuracy")
    ap.add_argument("--bludit-control", action="store_true",
                    help="explicitly run the disposable Bludit product controls (never vulnerability-scored)")
    ap.add_argument("--bludit-compose", default="",
                    help="reviewed local Bludit compose file for --bludit-control")
    ap.add_argument("--bludit-browser", default="",
                    help="explicit Chrome/Chromium executable required by --bludit-control")
    ap.add_argument("--no-history", action="store_true", help="do not append shared benchmark history")
    args = ap.parse_args()

    if args.browser and not (args.proof_suite or args.auth_failure_controls):
        ap.error("--browser requires --proof-suite or --auth-failure-controls")
    if args.bludit_control:
        if args.proof_suite:
            ap.error("--bludit-control cannot be combined with --proof-suite")
        if not args.bludit_browser or not pathlib.Path(args.bludit_browser).is_file():
            ap.error("--bludit-control requires an existing --bludit-browser executable path")
        if args.bludit_compose and not pathlib.Path(args.bludit_compose).is_file():
            ap.error("--bludit-compose must point to an existing reviewed local compose file")
    elif args.bludit_compose or args.bludit_browser:
        ap.error("--bludit-compose and --bludit-browser require --bludit-control")

    scanners = ["dxadyn"] + [s.strip() for s in args.with_.split(",") if s.strip()]
    only = [t.strip() for t in args.targets.split(",") if t.strip()] or None

    if args.proof_suite and args.with_:
        ap.error("--proof-suite cannot mix extra candidate scanners")
    if args.proof_suite:
        scanners = ["dxaprove"]
    corpus = proof_corpus(args.browser) if args.proof_suite else load_corpus(pathlib.Path(args.corpus))
    report = run_all(corpus, scanners, only)
    if args.bludit_control:
        report["product_controls"] = [run_bludit_control(
            compose_file=args.bludit_compose or None, browser=args.bludit_browser)]
    if args.auth_failure_controls:
        from auth_failure_corpus import run_suite
        report["operational_controls"] = [run_suite(args.browser)]
    report["command"] = sys.argv

    out_path = pathlib.Path(args.out) if args.out else (HERE / f"results-{_dt.date.today().isoformat()}.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_md(report), encoding="utf-8")
    out_path.with_suffix(".json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if not args.no_history:
        append_history(report, HERE / "history.jsonl")

    totals = report["totals"]
    print(f"[bench] wrote {out_path}")
    for s, t in totals.items():
        print(f"  {s}: TP={t['tp']} FP={t['fp']} FN={t['fn']} wall={round(t['wall'], 2)}s")

    if args.auth_failure_controls:
        control = report["operational_controls"][0]
        if control["selected"] != 6 or control["passed"] != 6:
            return 2
    # regression gate: fail if dxadyn has any FN on the mock corpus
    if args.bludit_control and report["product_controls"][0]["status"] != "passed":
        return 2
    return 1 if strict_failed(report) and os.environ.get("BENCH_STRICT") == "1" else 0


if __name__ == "__main__":
    raise SystemExit(main())
