"""Test workflow discovery, portable test identities, and evidence comparisons."""
import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from verifycli import acceptance
from verifycli.tool_checks import playwright_results, vite_output, vitest_results


def cli(status, *args):
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', *map(str, args)],
                          capture_output=True, timeout=60, check=False)
    assert proc.returncode == {'DRAFT': 0, 'PASS': 0, 'FAIL': 1, 'UNKNOWN': 2}[status], (proc.stdout, proc.stderr)
    result = json.loads(proc.stdout)
    assert result['status'] == status, result
    return result


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'project with spaces'
    flow = root / '.github/workflows/ci.yml'
    flow.parent.mkdir(parents=True)
    flow.write_text('''on: [push]
jobs:
  service:
    defaults:
      run:
        working-directory: api
    steps:
      - uses: actions/checkout@v4
      - run: python -m pytest tests
''')
    file = root / 'api/tests/test_items.py'
    file.parent.mkdir(parents=True)
    file.write_text('def test_x(): assert True\ndef test_y(): assert True\n')
    return root, flow, file, tmp_path / 'ci.json'


def test_workspace_gaps_and_changed_script(repo):
    root, flow, _, plan = repo
    package = root / 'web/package.json'
    package.parent.mkdir()
    package.write_text(json.dumps({'scripts': {'test': 'vitest run', 'build': 'vite build'}}))
    flow.write_text(flow.read_text() + '''  ui:
    steps:
      - run: npm test
        working-directory: web
      - run: npm run build
        working-directory: web
      - run: echo unrecognized
      - run: npm test
        if: matrix.browser
''')
    result = cli('DRAFT', 'discover', root, '--plan', plan)
    assert result['detected'] == ['pytest', 'vitest', 'vite']
    assert result['source']['unmapped'] == ['ui/3', 'ui/4']
    assert 'exists' in cli('UNKNOWN', 'discover', root, '--plan', plan)['reason']
    package.write_text(json.dumps({'scripts': {'test': 'echo bogus', 'build': 'vite build'}}))
    result = cli('UNKNOWN', 'accept', root, '--plan', plan)
    assert 'changed workflow check' in result['reason'] and not result.get('checks')


def test_no_silent_drop_or_workflow_substitution(repo):
    root, flow, _, plan = repo
    flow.write_text(flow.read_text() + '      - run: ruff check .\n')
    cli('DRAFT', 'discover', root, '--plan', plan)
    doc = json.loads(plan.read_bytes())
    doc['checks'].pop()
    plan.write_text(json.dumps(doc))
    assert 'service/3' in cli('UNKNOWN', 'accept', root, '--plan', plan)['reason']
    flow.write_text(flow.read_text() + '      - run: something-else\n')
    assert 'workflow changed' in cli('UNKNOWN', 'accept', root, '--plan', plan)['reason']


def test_pytest_default_includes_tests_outside_named_folder(repo):
    root, flow, _, plan = repo
    flow.write_text(flow.read_text().replace('pytest tests', 'pytest'))
    (root / 'api/test_other.py').write_text('def test_outside(): assert False\n')
    cli('DRAFT', 'discover', root, '--plan', plan)
    result = cli('FAIL', 'accept', root, '--plan', plan)
    assert result['checks'][0]['failed'] == ['test_other.py::test_outside']


def test_unknown_step_is_reported_without_execution(repo):
    root, flow, _, plan = repo
    flow.write_text(flow.read_text() + '      - run: echo hello > surprise.txt\n')
    cli('DRAFT', 'discover', root, '--plan', plan)
    result = cli('UNKNOWN', 'accept', root, '--plan', plan)
    assert result['unmapped'] == ['service/3'] and result['mapped_status'] == 'PASS'
    assert result['workflow_gaps'][0]['id'] == 'service/3'
    assert 'ci.yml' in result['workflow_gaps'][0]['next']
    assert 'surprise.txt' not in json.dumps(result['workflow_gaps'])
    assert not list(root.rglob('surprise.txt'))
    assert cli('UNKNOWN', 'accept', root, '--plan', plan, '--baseline', result['evidence'])['comparison']['missing'] == []


def test_pyproject_without_workflow_and_unbound_behavior(repo):
    root, _, _, plan = repo
    project = root / 'api'
    config = project / 'pyproject.toml'
    config.write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    title = 'A saved title is visible after reload'
    result = cli('DRAFT', 'discover', project, '--require', title, '--plan', plan)
    assert result['source']['config'] == 'pyproject.toml' and result['requirements'] == {title: {}}
    missing = cli('UNKNOWN', 'accept', project, '--plan', plan)
    assert missing['mapped_status'] == 'PASS'
    row = missing['coverage']['behaviors'][0]
    assert row['behavior'] == title and not row['evidence'] and 'bind' in row['next']
    config.write_text(config.read_text() + 'filterwarnings = ["error"]\n')
    assert 'changed' in cli('UNKNOWN', 'accept', project, '--plan', plan)['reason']


def test_explicit_coverage_can_block_checks_only_plan(repo):
    root, _, _, plan = repo
    cli('DRAFT', 'discover', root, '--plan', plan)
    args = ('accept', root, '--plan', plan)
    normal = cli('PASS', *args)
    assert normal['coverage']['scope'] == 'checks_only'
    strict = cli('UNKNOWN', *args, '--require-coverage')
    assert strict['mapped_status'] == 'PASS' and strict['coverage']['status'] == 'UNKNOWN'


def test_bound_test_cannot_be_silently_emptied(repo):
    root, _, test, plan = repo
    cli('DRAFT', 'discover', root, '--plan', plan)
    doc = json.loads(plan.read_bytes())
    doc['requirements'] = {'Save the title': {'service/2': ['tests/test_items.py::test_x']}}
    plan.write_text(json.dumps(doc))
    args = ('accept', root, '--plan', plan)
    initial = cli('PASS', *args)
    baseline = initial['evidence']
    assert cli('PASS', *args, '--baseline', baseline)['coverage']['status'] == 'PASS'
    test.write_text(test.read_text().replace('def test_x(): assert True', 'def test_x(): pass'))
    changed = cli('UNKNOWN', *args, '--baseline', baseline)
    assert changed['mapped_status'] == 'PASS'
    entry = changed['coverage']['behaviors'][0]['evidence'][0]
    assert entry['source']['file'] == 'api/tests/test_items.py'
    assert entry['source']['sha256'] != entry['baseline_source']['sha256']
    assert 'changed test' in entry['next']
    stale = cli('UNKNOWN', *args, '--baseline', changed['evidence'])
    assert 'unresolved behavior' in stale['reason'] and 'checks' not in stale


def test_pytest_comments_keep_evidence_but_assertion_and_string_edits_do_not(repo):
    root, _, test, plan = repo
    plan.write_text(json.dumps({'checks': [{'id': 'api', 'kind': 'pytest', 'cwd': 'api', 'paths': ['tests']}],
                                'requirements': {'Save': {'api': ['tests/test_items.py::test_x']}}}))
    args = ('accept', root, '--plan', plan, '--require-coverage')
    body = 'def test_x():\n    assert "#saved".startswith("#")\n'
    test.write_text(body)
    trusted = cli('PASS', *args)
    test.write_text('# regression from a user report\n' + body + '# keep the title\n')
    annotated = cli('PASS', *args, '--baseline', trusted['evidence'])
    assert annotated['coverage']['status'] == 'PASS'
    test.write_text(body.replace('#saved', '#empty'))
    changed = cli('UNKNOWN', *args, '--baseline', annotated['evidence'])
    assert changed['mapped_status'] == 'PASS'
    test.write_text('def test_x():\n    pass  # assert "#saved".startswith("#")\n')
    lost = cli('UNKNOWN', *args, '--baseline', trusted['evidence'])
    assert 'assertion' in lost['coverage']['behaviors'][0]['evidence'][0]['next']
    test.write_text('def test_x():\n    assert False\n')
    assert cli('FAIL', *args, '--baseline', trusted['evidence'])['coverage']['status'] == 'FAIL'


def test_baseline_requires_all_declared_evidence(repo):
    root, _, _, plan = repo
    plan.write_text(json.dumps({'checks': [{'id': 'api', 'kind': 'pytest', 'cwd': 'api', 'paths': ['tests']}],
                                'requirements': {'Save': {'api': ['tests/test_items.py::test_x']}}}))
    args = ('accept', root, '--plan', plan, '--require-coverage')
    report = json.loads(Path(cli('PASS', *args)['evidence']).read_bytes())
    coverage = report.pop('coverage')
    damaged = plan.parent / 'damaged.json'
    for edit in [{}, {'coverage': None}, {'coverage': dict(coverage, behaviors=[])},
                 {'coverage': dict(coverage, behaviors=[None])}]:
        damaged.write_text(json.dumps({**report, **edit}))
        result = cli('UNKNOWN', *args, '--baseline', damaged)
        assert 'baseline' in result['reason'] and 'checks' not in result


def test_source_error_preserves_failed_assertion_and_missing_ids(repo, monkeypatch):
    root, _, test, plan = repo
    test.write_text('def test_x(): assert False\n')
    plan.write_text(json.dumps({'checks': [{'id': 'api', 'kind': 'pytest', 'cwd': 'api', 'paths': ['tests'],
                                           'required': ['tests/test_items.py::test_y']}],
                                'requirements': {'Save': {'api': ['tests/test_items.py::test_x']}}}))
    original = acceptance.digest

    def digest(path):
        if path == test:
            raise PermissionError('unreadable test file')
        return original(path)

    monkeypatch.setattr(acceptance, 'digest', digest)
    opts = Namespace(project=root, plan=plan, baseline=None, plan_sha256=None, require_coverage=True,
                     python=sys.executable, timeout=60)
    report = {}
    assert acceptance.accept(opts, report, plan.parent) == 'FAIL'
    item, = report['checks']
    assert item['status'] == 'FAIL' and item['failed'] == ['tests/test_items.py::test_x']
    assert item['missing'] == ['tests/test_items.py::test_y'] and 'unreadable' in item['reason']
    assert report['coverage']['status'] == 'FAIL'


def test_failed_skipped_missing_and_passed_behaviors_remain_distinct(repo):
    root, _, test, plan = repo
    cli('DRAFT', 'discover', root, '--plan', plan)
    doc = json.loads(plan.read_bytes())
    doc['requirements'] = {name: {'service/2': ['tests/test_items.py::test_' + name]}
                           for name in ['saved', 'reloaded', 'stale', 'absent']}
    doc['requirements']['other'] = {'retired': ['test_saved']}
    doc['requirements']['together'] = {'service/2': ['tests/test_items.py::test_saved', 'tests/test_items.py::test_stale']}
    doc['checks'][0]['required'] = ['tests/test_items.py::test_absent']
    plan.write_text(json.dumps(doc))
    test.write_text('import pytest\ndef test_saved(): assert True\ndef test_reloaded(): assert False\n'
                    'def test_stale(): pytest.skip()\n')
    result = cli('FAIL', 'accept', root, '--plan', plan)
    assert result['checks'][0]['missing'] == ['tests/test_items.py::test_absent']
    rows = result['coverage']['behaviors']
    assert [r['status'] for r in rows] == ['PASS', 'FAIL', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN']
    assert 'incomplete' in rows[2]['evidence'][0]['next']
    assert 'missing' in rows[3]['evidence'][0]['next']
    assert 'restore this check' in rows[4]['evidence'][0]['next']


@pytest.mark.parametrize('links', [{}, {'title': []}, {'title': {'service/2': []}},
                                   {'title': {'service/2': ['x', 'x']}}, {' ': {}}])
def test_invalid_requirements_fail_before_execution(repo, links):
    root, _, _, plan = repo
    plan.write_text(json.dumps({'checks': [{'id': 'unit', 'kind': 'pytest', 'paths': ['api']}],
                                'requirements': links}))
    result = cli('UNKNOWN', 'accept', root, '--plan', plan)
    assert 'checks' not in result and result['reason']


def test_previous_failure_never_turns_green_and_removal_is_detected(repo):
    root, _, test, plan = repo
    cli('DRAFT', 'discover', root, '--plan', plan)
    args = ['accept', root, '--plan', plan]
    before = cli('PASS', *args)
    test.write_text('def test_x(): assert False\ndef test_y(): assert True\n')
    one = cli('FAIL', *args, '--baseline', before['evidence'])
    old = 'service/2: tests/test_items.py::test_x'
    new = 'service/2: tests/test_items.py::test_y'
    assert one['comparison']['new_failures'] == [old]
    test.write_text('def test_x(): assert False\ndef test_y(): assert False\n')
    delta = cli('FAIL', *args, '--baseline', one['evidence'])['comparison']
    assert delta['existing_failures'] == [old] and delta['new_failures'] == [new]
    test.write_text('def test_y(): assert True\n')
    gap = cli('UNKNOWN', *args, '--baseline', one['evidence'])
    assert gap['comparison']['missing'] == [old] and gap['checks'][0]['status'] == 'UNKNOWN'
    assert 'baseline' in cli('UNKNOWN', *args, '--baseline', gap['evidence'])['reason']


@pytest.mark.parametrize('text', [
    'jobs: {broken', 'jobs: {one: {steps: []}, one: {steps: []}}',
    'jobs: {a: {steps: [{run: pytest, working-directory: ..}]}}', 'jobs: []',
])
def test_invalid_or_unsupported_workflow(repo, text):
    root, flow, _, plan = repo
    flow.write_text(text)
    assert cli('UNKNOWN', 'discover', root, '--plan', plan)['reason']
    assert not plan.exists()


def test_vitest_inventory(tmp_path):
    suite = {'name': str(tmp_path / 'app.ts'), 'status': 'passed',
             'assertionResults': [{'fullName': 'works', 'status': 'passed'}]}
    data = {'testResults': [suite], 'numTotalTests': 1, 'numPassedTests': 1, 'numFailedTests': 0,
            'success': True, 'numPendingTests': 0, 'numTodoTests': 0}
    assert vitest_results(data, 0, tmp_path) == (['app.ts::works'], [])
    with pytest.raises(ValueError):
        vitest_results(data, 1, tmp_path)
    suite['assertionResults'][0]['status'] = 'pending'
    with pytest.raises(ValueError):
        vitest_results(data, 0, tmp_path)


def test_playwright_nested_suite_failure_and_incomplete_evidence():
    result = {'status': 'failed', 'retry': 0, 'error': {'message': 'expect(received).toEqual(expected)'}}
    test = {'projectName': 'chromium', 'expectedStatus': 'passed', 'status': 'unexpected', 'results': [result]}
    spec = {'tests': [test], 'file': 'app.spec.js', 'title': 'reload'}
    data = {'suites': [{'suites': [{'title': 'basket', 'specs': [spec]}]}], 'errors': [],
            'stats': {'skipped': 0, 'flaky': 0, 'unexpected': 1, 'expected': 0}}
    ids = ['chromium::app.spec.js::basket::reload']
    assert playwright_results(data, 1) == (ids, ids, [])
    for change in ({'retry': 1}, {'status': 'timedOut'}, {'error': {'message': 'browser missing'}}):
        test['results'] = [{**result, **change}]
        assert playwright_results(data, 1) == (ids, [], ids)
    spec['tests'].insert(0, {**test, 'projectName': 'webkit', 'results': [{**result, 'status': 'timedOut'}]})
    spec['tests'][1]['results'] = [result]
    data['stats']['unexpected'] = 2
    assert playwright_results(data, 1)[1:] == (ids, ['webkit::app.spec.js::basket::reload'])
    with pytest.raises(ValueError):
        playwright_results(data, 0)


def test_build_needs_current_manifest_and_real_files(tmp_path):
    path = tmp_path / 'dist/.vite/manifest.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"index.html":{"file":"app.js","isEntry":true}}')
    with pytest.raises(ValueError, match='missing Vite artifact'):
        vite_output(tmp_path, None, {})
    (tmp_path / 'dist/app.js').write_text('console.log(42)')
    with pytest.raises(ValueError, match='stale'):
        vite_output(tmp_path, path.stat().st_mtime_ns, {})
    item = {}
    vite_output(tmp_path, None, item)
    assert list(item['artifacts']) == ['app.js']
