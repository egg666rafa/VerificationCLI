"""Exercise the real terminal entry, pytest processes, data files and exit codes."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from verifycli.acceptance import mocha_results


def invoke(code, *args):
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', *map(str, args)],
                          capture_output=True, timeout=90, check=False)
    assert proc.returncode == code, (proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    report = json.loads(Path(data['evidence']).read_bytes())
    assert data['status'] == report['status'] == ['PASS', 'FAIL', 'UNKNOWN'][code]
    return report


@pytest.fixture(scope='module')
def learned(tmp_path_factory):
    base = tmp_path_factory.mktemp('two projects')
    for name, value in [('wrong', 41), ('fixed', 42)]:
        root = base / name
        (root / 'tests').mkdir(parents=True)
        (root / 'app.py').write_text(f'first = {value}\n')
        (root / 'tests/test_app.py').write_text(
            'import pytest\nimport app\n'
            '@pytest.mark.parametrize("n",[1,2],ids=["one", "two words"])\n'
            'def test_saved(n): assert app.first > n\n')
    cases = base / 'cases.py'
    cases.write_text('import app\n'
                     'def test_first(): assert app.first == 42\n'
                     'def test_wrong(): assert app.first == 40\n'
                     'def test_weak(): assert app.first > 0\n')
    report = invoke(0, 'learn', base / 'wrong', base / 'fixed', '--cases', cases,
                    '--rule', base / 'rule.json', '--expect', 'first note opens 42')
    assert report['selected'] == ['test_first'] and len(report['runs']) == 6
    assert report['excluded'] == {'test_wrong': ['failed', 'failed'], 'test_weak': ['passed', 'passed']}
    return base


@pytest.fixture
def sample(learned, tmp_path):
    shutil.copytree(learned, tmp_path, dirs_exist_ok=True, ignore=shutil.ignore_patterns('.verification'))
    return tmp_path


def check(sample, code, *args):
    return invoke(code, 'check', sample / 'fixed', '--rule', sample / 'rule.json', *args)


def test_repeat_and_portable_rule(sample):
    first = check(sample, 0)
    assert first['runs'][0]['native']['total'] == 2
    assert first['runs'][0]['cases']['total'] == 1
    (sample / 'fixed/app.py').write_text('first = 41\n')
    second = check(sample, 1)
    assert second['runs'][0]['cases']['failed'] == ['test_first']
    assert len(list((sample / '.verification').glob('*/report.json'))) == 2


def test_native_failure_with_space_is_preserved(sample):
    tests = sample / 'fixed/tests/test_app.py'
    tests.write_text(tests.read_text().replace('app.first > n', 'n == 1'))
    assert check(sample, 1)['runs'][0]['native']['failed'] == ['tests/test_app.py::test_saved[two words]']


def test_learned_rule_connects_behavior_and_detects_replacement(sample):
    project = sample / 'fixed'
    config = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    for dirname in ('fixed', 'wrong'):
        (sample / dirname / 'pyproject.toml').write_text(config)
    rule = sample / 'rule.json'
    plan = sample / 'declared.json'
    result = subprocess.run([sys.executable, '-B', '-m', 'verifycli', 'discover', str(project),
                             '--require', 'first note opens 42', '--rule', str(rule), '--plan', str(plan)],
                            capture_output=True, check=True, timeout=30)
    assert json.loads(result.stdout)['requirements'] == {'first note opens 42': {'rule/rule': ['test_first']}}
    good = invoke(0, 'accept', project, '--plan', plan)
    baseline, = (sample / '.verification').glob('accept-*/report.json')
    failed = invoke(1, 'accept', sample / 'wrong', '--plan', plan, '--baseline', baseline)
    assert good['coverage']['status'] == 'PASS'
    assert failed['coverage']['status'] == 'FAIL' and failed['comparison']['new_failures'] == ['rule/rule: test_first']
    rule.write_text(rule.read_text().replace('first note opens 42', 'other expectation'))
    changed = invoke(2, 'accept', project, '--plan', plan)
    assert 'rule changed' in changed['checks'][-1]['reason'] and changed['coverage']['status'] == 'UNKNOWN'
    data = json.loads(plan.read_bytes())
    data['checks'].pop()
    plan.write_text(json.dumps(data))
    gap = invoke(2, 'accept', project, '--plan', plan)
    assert gap['mapped_status'] == 'PASS' and gap['coverage']['status'] == 'UNKNOWN'


def test_rule_failure_survives_incomplete_native_suite(sample):
    tests = sample / 'wrong/tests/test_app.py'
    tests.write_text('import pytest\ndef test_pending(): pytest.skip()\n')
    plan = sample / 'plan.json'
    plan.write_text(json.dumps({'checks': [{'kind': 'rule', 'id': 'regression', 'rule': 'rule.json'}],
                                'requirements': {'Open': {'regression': ['test_first']}}}))
    result = invoke(1, 'accept', sample / 'wrong', '--plan', plan)
    item, = result['checks']
    assert item['failed'] == ['test_first'] and item['incomplete'] == ['tests/test_app.py::test_pending']
    assert len(item['missing']) == 2 and result['coverage']['status'] == 'FAIL'
    incomplete = invoke(2, 'check', sample / 'wrong', '--rule', sample / 'rule.json')
    assert 'skipped' in incomplete['reason']


def test_one_rename_notice_preserves_both_inventories_and_failure(sample):
    project = sample / 'fixed'
    plan = sample / 'plan.json'
    plan.write_text(json.dumps({'checks': [
        {'id': 'unit', 'kind': 'pytest', 'paths': ['tests']},
        {'id': 'history', 'kind': 'rule', 'rule': 'rule.json'},
    ]}))
    args = ['accept', str(project), '--plan', str(plan)]
    invoke(0, *args)
    baseline, = (sample / '.verification').glob('accept-*/report.json')
    test = project / 'tests/test_app.py'
    test.write_text(test.read_text().replace('two words', 'two words again'))
    old = 'tests/test_app.py::test_saved[two words]'
    for code in (2, 1):
        if code == 1:
            (project / 'app.py').write_text('first = 41\n')
        proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', *args, '--baseline', str(baseline)],
                              capture_output=True, timeout=45, check=False)
        assert proc.returncode == code, proc.stdout
        shown = json.loads(proc.stdout)
        evidence = json.loads(Path(shown['evidence']).read_bytes())
        assert [c['missing'] for c in evidence['checks']] == [[old], [old]]
        assert evidence['comparison']['missing'] == ['unit: ' + old, 'history: ' + old]
        notice, = shown['rename_reviews']
        assert notice['checks'] == ['unit', 'history']
        assert notice['possible_renames'] == {old: [old.replace('words', 'words again')]}
        assert 'assertion' in notice['next'] and proc.stdout.count(old.encode()) == 1
        if code == 1:
            assert shown['checks'][1]['failed'] == ['test_first']
            assert shown['comparison']['new_failures'] == ['history: test_first']


def test_parameterized_rename_is_one_review(sample):
    test = sample / 'fixed/tests/test_app.py'
    test.write_text(test.read_text().replace('test_saved', 'test_saved_new'))
    plan = sample / 'plan.json'
    plan.write_text(json.dumps({'checks': [{'id': 'history', 'kind': 'rule', 'rule': 'rule.json'}]}))
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', 'accept', str(sample / 'fixed'),
                           '--plan', str(plan)], capture_output=True, timeout=45, check=False)
    assert proc.returncode == 2
    notice, = json.loads(proc.stdout)['rename_reviews']
    assert notice['possible_renames'] == {
        f'tests/test_app.py::test_saved[{n}]': [f'tests/test_app.py::test_saved_new[{n}]']
        for n in ('one', 'two words')
    }


def test_missing_native_id(sample):
    tests = sample / 'fixed/tests/test_app.py'
    tests.write_text(tests.read_text().replace('two words', 'renamed'))
    assert check(sample, 2)['missing'] == ['tests/test_app.py::test_saved[two words]']


def test_similar_name_only_suggests_review(sample):
    tests = sample / 'fixed/tests/test_app.py'
    tests.write_text(tests.read_text().replace('test_saved', 'test_saved_new'))
    report = check(sample, 2)
    old = 'tests/test_app.py::test_saved[two words]'
    assert old in report['missing']
    assert report['possible_renames'][old][0] == old.replace('test_saved', 'test_saved_new')


@pytest.mark.parametrize('action', ['skip', 'error', 'empty', 'no-python', 'changed', 'bad-json', 'timeout'])
def test_never_accept_incomplete_evidence(sample, action):
    tests = sample / 'fixed/tests/test_app.py'
    args = []
    if action == 'skip':
        tests.write_text(tests.read_text().replace('assert app.first > n', 'pytest.skip()'))
    elif action == 'error':
        tests.write_text(tests.read_text().replace('assert app.first > n', 'raise RuntimeError()'))
    elif action == 'empty':
        tests.write_text('')
    elif action == 'changed':
        (sample / 'cases.py').write_text('raise Exception()')
    elif action == 'bad-json':
        (sample / 'rule.json').write_text('{')
    elif action == 'no-python':
        args = ['--python', str(sample / 'missing-python')]
    elif action == 'timeout':
        tests.write_text('import time\ntime.sleep(10)\n')
        args = ['--timeout', '1']
    assert check(sample, 2, *args)['reason']


def test_no_overwrite_or_empty_rule(sample):
    rule = sample / 'rule.json'
    previous = rule.read_bytes()
    args = ['learn', sample / 'wrong', sample / 'fixed', '--cases', sample / 'cases.py', '--expect', '42']
    assert 'exists' in invoke(2, *args, '--rule', rule)['reason']
    assert rule.read_bytes() == previous
    (sample / 'cases.py').write_text('def test_passes_both(): assert True\n')
    new = sample / 'unused.json'
    assert 'no repeatable' in invoke(2, *args, '--rule', new)['reason']
    assert not new.exists()


def test_combined_plan_keeps_independent_gaps_and_failures(sample):
    plan = sample / 'plan.json'
    plan.write_text(json.dumps({'checks': [
        {'kind': 'pytest', 'id': 'old', 'paths': ['tests'], 'required': ['missing']},
        {'kind': 'rule', 'id': 'regression', 'rule': 'rule.json'},
        {'kind': 'pytest', 'id': 'unit', 'paths': ['tests']},
    ]}))
    clean = invoke(2, 'accept', sample / 'fixed', '--plan', plan)
    assert [item['status'] for item in clean['checks']] == ['UNKNOWN', 'PASS', 'PASS']
    assert clean['checks'][0]['missing'] == ['missing']
    failed = invoke(1, 'accept', sample / 'wrong', '--plan', plan, '--plan-sha256', clean['plan_sha256'])
    assert [item['status'] for item in failed['checks']] == ['UNKNOWN', 'FAIL', 'PASS']
    assert failed['checks'][1]['runs'][0]['cases']['failed'] == ['test_first']
    assert len({item['dir'] for item in failed['checks']}) == 3
    plan.write_text(json.dumps({'checks': [clean['checks'][-1]['spec']]}))
    changed = invoke(2, 'accept', sample / 'wrong', '--plan', plan, '--plan-sha256', clean['plan_sha256'])
    assert 'digest' in changed['reason']


def test_no_history_needed_and_skipped_module_is_not_green(tmp_path):
    project = tmp_path / 'new project'
    tests = project / 'tests'
    tests.mkdir(parents=True)
    (tests / 'test_ok.py').write_text('def test_here(): assert 1\n')
    plan = tmp_path / 'plan.json'
    plan.write_text('{"checks":[{"id":"unit","kind":"pytest","paths":["tests"]}]}')
    assert invoke(0, 'accept', project, '--plan', plan)['checks'][0]['total'] == 1
    (tests / 'test_maybe.py').write_text('import pytest\npytest.skip("unavailable",allow_module_level=True)\n')
    assert 'skipped collection' in invoke(2, 'accept', project, '--plan', plan)['checks'][0]['reason']


@pytest.mark.parametrize('invalid', [
    '{"checks":[]}', '{"checks":[{"id":"a"},{"id":"a"}]}', '{"checks":[],"checks":[]}',
    '{"checks":[{"id":"typo","kind":"pytes","paths":["."]}]}',
    '{"checks":[{"id":"unit","kind":"pytest","paths":["."],"requiredd":["x"]}]}',
    '{"checks":[{"id":"unit","kind":"pytest","paths":[".."]}]}',
    '{"checks":[{"id":"unit","kind":"pytest","paths":[]}]}',
])
def test_invalid_plan(tmp_path, invalid):
    plan = tmp_path / 'invalid.json'
    plan.write_text(invalid)
    report = invoke(2, 'accept', tmp_path, '--plan', plan, '--out', tmp_path / 'runs')
    assert report.get('reason') or report['checks'][0]['reason']


def test_ruff_real_files_empty_and_missing_runner(tmp_path):
    pytest.importorskip('ruff')
    project = tmp_path / 'app'
    project.mkdir()
    plan = tmp_path / 'plan.json'
    plan.write_text('{"checks":[{"id":"lint","kind":"ruff","paths":["."],"select":["F821"]}]}')
    args = ['accept', project, '--plan', plan]
    assert 'no files' in invoke(2, *args)['checks'][0]['reason']
    code = project / 'module.py'
    code.write_text('print(missing)\n')
    assert invoke(1, *args)['checks'][0]['diagnostics'] == 1
    code.write_text('print(42)\n')
    assert invoke(0, *args)['checks'][0]['files'] == 1
    assert invoke(2, *args, '--python', tmp_path / 'absent')['checks'][0]['reason']


@pytest.mark.parametrize('case', ['pass', 'assert', 'empty', 'skip', 'retry', 'error', 'duplicate', 'exit', 'counts'])
def test_mocha_results(case):
    row = {'fullTitle': 'service saves', 'currentRetry': int(case == 'retry'),
           'err': {'name': 'Error' if case == 'error' else 'AssertionError'}}
    tests = [row] * (0 if case == 'empty' else 2 if case == 'duplicate' else 1)
    group = {'assert': 'failures', 'error': 'failures', 'skip': 'pending'}.get(case, 'passes')
    report = {'tests': tests, 'passes': [], 'pending': [], 'failures': []}
    report[group] = tests
    report['stats'] = {key: len(rows) for key, rows in report.items()}
    if case == 'counts':
        report['stats']['passes'] += 1
    code = int(group == 'failures' or case == 'exit')
    if case in ('pass', 'assert'):
        assert mocha_results(json.dumps(report), code) == (['service saves'], ['service saves'] if code else [])
    else:
        with pytest.raises(ValueError):
            mocha_results(json.dumps(report), code)


def test_git_replay_without_touching_working_tree(tmp_path):
    repo = tmp_path / 'source'
    tests = repo / 'tests'
    tests.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), '-c', 'user.name=Example',
                                        '-c', 'user.email=example@example.org', '-c', 'core.autocrlf=false',
                                        '-c', 'commit.gpgSign=false', *args]).decode().strip()

    git('init', '-q')
    base = 'import app\ndef test_native(): assert app.n > 0\n'
    module = tests / 'test_number.py'
    module.write_bytes(base.encode())
    app = repo / 'app.py'
    app.write_bytes(b'n = 1\n')
    git('add', '.')
    git('commit', '-qm', 'Initial')
    parent = git('rev-parse', 'HEAD')
    wrong = shutil.copytree(repo, tmp_path / 'bad', ignore=shutil.ignore_patterns('.git'))
    module.write_bytes((base + 'def test_value(): assert app.n == 2\n').encode())
    app.write_bytes(b'n = 2\n')
    git('commit', '-qam', 'Value should be two')
    fix = git('rev-parse', 'HEAD')
    fixed = shutil.copytree(repo, tmp_path / 'good', ignore=shutil.ignore_patterns('.git'))
    app.write_bytes(b'n = 99\n')
    before = git('status', '--porcelain')
    rule = tmp_path / 'checks/rule.json'
    report = invoke(0, 'learn-git', repo, fix, '--rule', rule)
    assert git('rev-parse', 'HEAD') == fix and before == git('status', '--porcelain')
    assert app.read_bytes() == b'n = 99\n'
    assert report['source']['parent'] == parent and report['source']['changed'] == ['test_value']
    assert report['selected'] == ['test_value'] and report['expect'] == 'Value should be two'
    assert report['runs'][1]['native']['total'] == 1
    assert (rule.parent / json.loads(rule.read_bytes())['file']).read_bytes() == module.read_bytes()
    assert invoke(1, 'check', wrong, '--rule', rule)['runs'][0]['cases']['failed'] == ['test_value']
    assert invoke(0, 'check', fixed, '--rule', rule)['runs'][0]['native']['total'] == 2
    slim = tmp_path / 'history' / 'only.json'
    standalone = invoke(0, 'learn-git', repo, fix, '--standalone', '--rule', slim)
    assert standalone['selected'] == ['test_value'] and standalone['scope'] == 'cases_only'
    assert invoke(1, 'check', wrong, '--rule', slim)['runs'][0]['cases']['failed'] == ['test_value']
    assert invoke(0, 'check', fixed, '--rule', slim, '--out', tmp_path / 'audit')['runs'][0]['calls'] == 1
    assert git('rev-parse', 'HEAD') == fix and before == git('status', '--porcelain')
    other = tmp_path / 'unused.json'
    assert 'single-parent' in invoke(2, 'learn-git', repo, parent, '--rule', other)['reason']
    git('commit', '-qam', 'No tests')
    assert 'one changed' in invoke(2, 'learn-git', repo, 'HEAD', '--rule', other)['reason']
    module.write_bytes(b'def test_bad(:\n')
    git('commit', '-qam', 'Invalid test')
    assert 'syntax' in invoke(2, 'learn-git', repo, 'HEAD', '--rule', other)['reason']
    assert not other.exists()


def test_standalone_replays_only_screened_cases_and_preserves_project_failures(tmp_path):
    # A correction can be learned even when the ordinary suite needs different project options.
    bad, fixed = tmp_path / 'bad', tmp_path / 'fixed'
    for project, value in ((bad, 41), (fixed, 42)):
        (project / 'tests').mkdir(parents=True)
        (project / 'app.py').write_text(f'first = {value}\n')
        (project / 'tests/test_other.py').write_text(
            'def test_original():\n    assert False, "the project rejects this version"\n')
    cases = tmp_path / 'candidate.py'
    cases.write_text('import app\n'
                     'def test_first(): assert app.first == 42\n'
                     'def test_excluded(): assert app.first == 40\n')
    rule = tmp_path / 'history' / 'first.json'
    result = invoke(0, 'learn', bad, fixed, '--standalone', '--cases', cases,
                    '--expect', 'first note opens 42', '--rule', rule)
    assert result['scope'] == 'cases_only'
    assert result['selected'] == ['test_first'] and len(result['runs']) == 4
    assert all(step['native']['total'] == 0 for step in result['runs'])
    archive = rule.parent / json.loads(rule.read_bytes())['file']
    assert archive.parent == rule.parent and archive.read_bytes() == cases.read_bytes()
    cases.unlink()
    good = invoke(0, 'check', fixed, '--rule', rule, '--out', tmp_path / 'audit')
    assert good['scope'] == 'cases_only' and good['runs'][0]['calls'] == 1
    before = set((tmp_path / '.verification').iterdir())
    run = subprocess.run([sys.executable, '-B', '-m', 'verifycli', 'check', str(fixed), '--rule', str(rule)],
                         capture_output=True, timeout=45, check=True)
    quick = json.loads(run.stdout)
    assert quick['status'] == 'PASS' and quick['scope'] == 'cases_only' and quick['evidence'] is None
    assert quick['cases']['total'] == 1 and quick['native']['total'] == 0
    assert set((tmp_path / '.verification').iterdir()) == before
    assert invoke(1, 'check', bad, '--rule', rule)['runs'][0]['cases']['failed'] == ['test_first']
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'checks': [
        {'kind': 'pytest', 'id': 'project', 'paths': ['tests']},
        {'kind': 'rule', 'id': 'first', 'rule': 'history/first.json'},
    ], 'requirements': {'First note': {'first': ['test_first']}}}))
    report = invoke(1, 'accept', fixed, '--plan', plan, '--require-coverage')
    native, history = report['checks']
    assert native['failed'] == ['tests/test_other.py::test_original']
    assert history['scope'] == 'cases_only' and history['tests'] == ['test_first']
    assert report['coverage']['status'] == 'PASS'
    archive.write_text('def test_first(): pass\n')
    assert 'changed' in invoke(2, 'check', bad, '--rule', rule)['reason']


def test_scope_never_discards_existing_requirements(sample):
    rule = sample / 'rule.json'
    original = json.loads(rule.read_bytes())
    rule.write_text(json.dumps(dict(original, version=2, scope='cases_only')))
    assert invoke(2, 'check', sample / 'fixed', '--rule', rule)['runs'] == []
    out = sample / 'separate.json'
    result = invoke(2, 'learn', sample / 'wrong', sample / 'fixed', '--cases', sample / 'cases.py',
                    '--expect', 'first note', '--rule', out, '--standalone', '--native', 'tests')
    assert 'native' in result['reason'] and not out.exists()


def test_standalone_learns_from_the_archived_module(tmp_path):
    for name, n in [('bad', 1), ('fixed', 2)]:
        (tmp_path / name).mkdir()
        (tmp_path / name / 'app.py').write_text(f'n = {n}\n')
    cases = tmp_path / 'cases.py'
    cases.write_text('import app\nfrom pathlib import Path\n'
                     'def test_value():\n    assert app.n == 2 or Path(__file__).name != "cases.py"\n')
    dest = tmp_path / 'rules'
    rule = dest / 'value.json'
    result = invoke(2, 'learn', tmp_path / 'bad', tmp_path / 'fixed', '--standalone',
                    '--cases', cases, '--rule', rule, '--expect', 'value is two')
    assert 'no repeatable' in result['reason']
    assert not rule.exists() and not list(dest.glob('verify_*.py'))


def test_standalone_rejects_a_hidden_dependency_on_an_excluded_test(tmp_path):
    for name, n in [('bad', 1), ('fixed', 2)]:
        (tmp_path / name).mkdir()
        (tmp_path / name / 'app.py').write_text(f'n = {n}\n')
    cases = tmp_path / 'cases.py'
    cases.write_text('import app\n'
                     'def test_seed(): app.ready = True\n'
                     'def test_value(): assert not getattr(app, "ready", False) or app.n == 2\n')
    rule = tmp_path / 'rule.json'
    result = invoke(2, 'learn', tmp_path / 'bad', tmp_path / 'fixed', '--standalone',
                    '--cases', cases, '--rule', rule, '--expect', 'value is two')
    assert 'unstable' in result['reason'] and not rule.exists()
