"""Repeat focused HTTP benchmark acceptance with fresh local artifacts."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
FILES = [
    'bench/test_http_completion.py', 'bench/test_bench.py',
    'bench/test_runner_isolation.py', 'bench/test_proof_adapter.py',
    'bench/test_proof_identity_matrix.py',
]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    if args.out and args.out.exists():
        parser.error('Choose a fresh result file')
    private = ROOT / '.dxa/http-bench-followup-20261112'
    private.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix='acceptance-', dir=private))
    paths = FILES + ['bench/run.py', 'bench/mock_target.py', 'bench/targets.json',
                     'tools/dom-xss-analyzer/dxadyn.py',
                     'tools/dom-xss-analyzer/dxa_evidence.py',
                     str(Path(__file__).relative_to(ROOT))]
    hashes = {name: digest(ROOT / name) for name in paths}
    tested = subprocess.run([
        sys.executable, '-m', 'pytest', *FILES, '-q', '-p', 'no:cacheprovider',
        '--tb=short', '--junitxml=' + str(run_dir / 'combined.xml')], cwd=ROOT).returncode
    counts = dict.fromkeys(('tests', 'failures', 'errors', 'skipped'), 0)
    for suite in ET.parse(run_dir / 'combined.xml').getroot().iter('testsuite'):
        for key in counts:
            counts[key] += int(suite.get(key, 0))
    counts['passed'] = counts['tests'] - sum(counts[key] for key in
                                            ('failures', 'errors', 'skipped'))
    environment = os.environ.copy()
    environment['BENCH_STRICT'] = '1'
    smoke_path = run_dir / 'strict-mocks.md'
    smoke_exit = subprocess.run([
        sys.executable, 'bench/run.py', '--targets',
        'mock-reflected-easy,mock-reflected-escaped,mock-stored-guestbook',
        '--out', str(smoke_path), '--no-history'], cwd=ROOT, env=environment).returncode
    smoke = json.loads(smoke_path.with_suffix('.json').read_text(encoding='utf-8'))
    totals = smoke['totals']['dxadyn']
    smoke_ok = (smoke_exit == 0 and totals['selected'] == totals['completed'] == 3
                and totals['tp'] == 2
                and not any(totals[name] for name in (
                    'fp', 'fn', 'error', 'timeout', 'skipped', 'invalid', 'inconclusive')))
    if any(digest(ROOT / name) != value for name, value in hashes.items()):
        raise RuntimeError('Source or tests changed during acceptance')
    accepted = (tested == 0 and smoke_ok
                and not any(counts[key] for key in ('failures', 'errors', 'skipped')))
    result = {
        'date': '2026-11-12', 'base_commit': 'e8db9a6', 'roadmap': 'R4',
        'environment': {'os': platform.system(), 'python': platform.python_version()},
        'source_sha256': hashes, 'files': FILES,
        'pytest_exit': tested, 'tests': counts,
        'strict_mock_exit': smoke_exit, 'strict_mock_totals': totals,
        'accepted': accepted,
        'scope': 'Synthetic reports, subprocess doubles and disposable loopback fixtures',
        'git_action': 'No commit or push',
    }
    output = args.out or run_dir / 'result.json'
    with output.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'tests': counts, 'strict_mock_totals': totals, 'accepted': accepted}))
    return 0 if accepted else 1


if __name__ == '__main__':
    raise SystemExit(main())
