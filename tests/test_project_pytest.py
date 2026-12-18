"""Exercise project pytest through the installed CLI entry, including rejected runs."""
import json
import subprocess
import sys
from pathlib import Path

import pytest


def invoke(status, root, plan, *args, mode='accept'):
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', mode, str(root), '--plan', str(plan),
                           *map(str, args)], capture_output=True, timeout=45, check=False)
    assert proc.returncode == {'DRAFT': 0, 'PASS': 0, 'FAIL': 1, 'UNKNOWN': 2}[status], (proc.stdout, proc.stderr)
    result = json.loads(proc.stdout)
    path = Path(result['evidence'])
    report = json.loads(path.read_bytes())
    assert result['status'] == report['status'] == status
    if mode == 'discover':
        return json.loads(plan.read_bytes())
    check, = report['checks']
    step, = check['runs']
    folder = path.parent / check['dir']
    assert (folder / step['log']).is_file()
    return result, check, json.loads((folder / step['raw']).read_bytes()) if 'raw' in step else None


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project with spaces'
    (root / 'tests').mkdir(parents=True)
    return root, tmp_path / 'plan.json'


def bind(plan, doc, *ids):
    doc['requirements'] = {'contract': {doc['checks'][0]['id']: list(ids)}}
    plan.write_text(json.dumps(doc))


@pytest.mark.parametrize('full', [False, True])
def test_project_doctest_and_exact_behavior_scope(project, full):
    root, plan = project
    flow = root / '.github/workflows/ci.yml'
    flow.parent.mkdir(parents=True)
    flow.write_text('jobs:\n  unit:\n    steps:\n      - run: python -m pytest\n')
    (root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths=["tests"]\n'
                                        'addopts="--doctest-modules"\n')
    (root / 'tests/test_buckets.py').write_text('from buckets import bucket\ndef test_positive(): assert bucket(19)==1\n')
    (root / 'tests/examples.py').write_text('"""\n>>> from buckets import bucket\n>>> bucket(-1)\n-1\n"""\n')
    code = root / 'buckets.py'
    code.write_text('def bucket(x): return x // 10\n')
    doc = invoke('DRAFT', root, plan, mode='discover')
    positive = 'tests/test_buckets.py::test_positive'
    negative = 'tests/examples.py::examples'
    bind(plan, doc, *([positive, negative] if full else [positive]))
    baseline, item, raw = invoke('PASS', root, plan, '--require-coverage')
    assert set(item['tests']) == {positive, negative}
    assert raw['doctest_modules'] and raw['calls'] == 2
    assert raw['args'] == [] and raw['native'] == {negative: 'passed', positive: 'passed'}
    trusted = ('--baseline', baseline['evidence'], '--require-coverage', '--plan-sha256', baseline['plan_sha256'])
    code.write_text('def bucket(x): return divmod(x, 10)[0]\n')
    invoke('PASS', root, plan, *trusted)
    code.write_text('def bucket(x): return int(x / 10)\n')
    result, item, raw = invoke('FAIL', root, plan, *trusted)
    assert item['failed'] == [negative] and result['mapped_status'] == 'FAIL'
    assert raw['exit'] == item['runs'][0]['exit'] == 1
    assert raw['native'] == {negative: 'failed', positive: 'passed'}
    assert 'Expected:' in raw['phases'][negative][1]['detail']
    assert result['comparison']['new_failures'] == ['unit/1: ' + negative]
    assert result['coverage']['status'] == ('FAIL' if full else 'PASS')
    assert result['coverage']['scope'] == 'declared'
    assert result['coverage']['basis'] == 'bound_tests_only'
    assert result['checks'][0].get('unbound_failures', []) == ([] if full else [negative])


def test_project_warning_policy_with_unchanged_test(project):
    root, plan = project
    (root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths=["tests"]\naddopts="-W error"\n')
    (root / 'tests/test_price.py').write_text('from price import price\ndef test_price(): assert price(125) == 1.25\n')
    code = root / 'price.py'
    code.write_text('def price(cents): return cents / 100\n')
    test = 'tests/test_price.py::test_price'
    bind(plan, invoke('DRAFT', root, plan, mode='discover'), test)
    base, good, _ = invoke('PASS', root, plan, '--require-coverage')
    code.write_text('import warnings\ndef price(cents):\n    warnings.warn("deprecated price API")\n    return cents / 100\n')
    result, item, raw = invoke('FAIL', root, plan, '--require-coverage', '--baseline', base['evidence'])
    assert good['linked_sources'] == item['linked_sources'] and item['failed'] == [test]
    assert raw['exit'] == item['runs'][0]['exit'] == 1
    assert result['mapped_status'] == result['coverage']['status'] == 'FAIL'
    assert 'UserWarning' in item['reason'] and 'deprecated price API' in result['checks'][0]['reason']
    assert 'pytest.log' in result['checks'][0]['next']
    assert raw['phases'][test][1]['exception'] == 'UserWarning'
    assert raw['warnings_as_errors']


@pytest.mark.parametrize('cleanup', [True, False])
def test_call_failure_survives_teardown_or_skip(project, cleanup):
    root, plan = project
    (root.parent / 'pytest.ini').write_text('[pytest]\n')
    test = 'tests/test_price.py::test_price'
    (root / 'tests/test_price.py').write_text('def test_price(): assert 125 // 100 == 1.25\n')
    if cleanup:
        (root / 'tests/conftest.py').write_text('import pytest\n@pytest.fixture(autouse=True)\ndef cleanup():\n'
                                                '    yield\n    raise RuntimeError("close failed")\n')
    else:
        (root / 'tests/test_other.py').write_text('import pytest\ndef test_other(): pytest.skip("optional")\n')
    bind(plan, {'checks': [{'id': 'suite', 'kind': 'pytest', 'paths': ['tests']}]}, test)
    result, item, raw = invoke('FAIL', root, plan, '--require-coverage')
    assert item['failed'] == [test] and result['coverage']['status'] == 'FAIL'
    assert item['incomplete'] == [test if cleanup else 'tests/test_other.py::test_other']
    assert 'call' in result['checks'][0]['reason'] and 'assert' in item['reason'].lower()
    setup, call, teardown = raw['phases'][test]
    assert raw['nodeids'][test] == root.name + '/' + test
    assert setup['outcome'] == 'passed' and call['outcome'] == 'failed'
    if cleanup:
        assert teardown['outcome'] == 'failed' and 'close failed' in teardown['detail']
        assert 'close failed' in result['checks'][0]['incomplete_reason']
    else:
        assert raw['native']['tests/test_other.py::test_other'] == 'skipped'
        assert 'optional' in result['checks'][0]['incomplete_reason']


@pytest.mark.parametrize('source, fixture, expected', [
    ('def test_a(): pass', ('import pytest\n@pytest.fixture(autouse=True)\n'
                            'def resources(): raise RuntimeError("database unavailable")'), 'setup'),
    ('def test_a(): pass', ('import pytest\n@pytest.fixture(autouse=True)\n'
                            'def resources():\n    yield\n    raise RuntimeError("cannot close")'), 'teardown'),
    ('def test_a(): import unavailable_dependency_for_tests', '', 'ModuleNotFoundError'),
    ('import unavailable_dependency_for_tests', '', 'collection'),
    ('', '', 'no tests'),
    ('def test_a(): pass', 'def pytest_sessionfinish(session): session.exitstatus = 1', 'exit'),
], ids=['setup', 'teardown', 'dependency', 'collection', 'empty', 'exit-only'])
def test_no_false_failure_or_success_on_incomplete_project(project, source, fixture, expected):
    root, plan = project
    (root / 'tests/test_a.py').write_text(source + '\n')
    (root / 'tests/conftest.py').write_text(fixture + '\n')
    bind(plan, {'checks': [{'id': 'unit', 'kind': 'pytest', 'paths': ['tests']}]}, 'tests/test_a.py::test_a')
    result, item, _ = invoke('UNKNOWN', root, plan, '--require-coverage')
    assert item['status'] == result['coverage']['status'] == 'UNKNOWN'
    assert expected in item['reason'] and 'pytest.log' in result['checks'][0]['next']
    assert not item['failed'] and item['runs'][0]['exit'] != 0


@pytest.mark.parametrize('explicit', [False, True])
def test_workflow_preserves_argv_plugins_and_env(project, monkeypatch, explicit):
    root, plan = project
    flow = root / '.github/workflows/ci.yml'
    flow.parent.mkdir(parents=True)
    extra = ' tests' if explicit else ''
    flow.write_text('jobs:\n  unit:\n    steps:\n      - run: python -m pytest' + extra + '\n')
    (root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
    (root / 'local_guard.py').write_text('import pytest\n@pytest.fixture\ndef guard(): return 42\n')
    (root / 'tests/test_a.py').write_text(
        'import os, warnings\nfrom pathlib import Path\n'
        'def test_guard(guard, pytestconfig):\n'
        f'    assert pytestconfig.invocation_params.args == {("tests",) if explicit else ()!r}\n'
        '    assert os.environ["PYTEST_PLUGINS"] == "local_guard"\n'
        '    assert guard == 42 and os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") is None\n'
        '    assert not pytestconfig.pluginmanager.is_blocked("cacheprovider")\n'
        '    with Path("visits").open("a") as f: f.write("x")\n'
        '    warnings.warn("policy from the environment")\n')
    invoke('DRAFT', root, plan, mode='discover')
    monkeypatch.setenv('PYTEST_PLUGINS', 'local_guard')
    monkeypatch.delenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', raising=False)
    monkeypatch.setenv('PYTEST_ADDOPTS', '-W error')
    result, item, raw = invoke('FAIL', root, plan)
    assert (root / 'visits').read_text() == 'x'
    assert 'policy from the environment' in item['reason']
    assert raw['args'] == (['tests'] if explicit else [])
    assert Path(raw['executable']) == Path(sys.executable)
    assert Path(raw['rootdir']) == root and Path(raw['config']) == root / 'pyproject.toml'
    assert 'local_guard' in raw['plugins'] and raw['calls'] == 1
    assert result['checks'][0]['exit'] == 1


def test_pytest_plugin_rejection_and_early_stop(project):
    root, plan = project
    (root / 'pytest.ini').write_text('[pytest]\naddopts = -x\n')
    (root / 'tests/test_one.py').write_text('import pytest\ndef test_first(): pytest.fail("guard rejected")\n'
                                            'def test_second(): pass\n')
    plan.write_text('{"checks":[{"id":"test","kind":"pytest","paths":["tests"]}]}')
    result, item, raw = invoke('FAIL', root, plan)
    assert item['failed'] == ['tests/test_one.py::test_first']
    assert item['incomplete'] == ['tests/test_one.py::test_second'] and raw['calls'] == 1
    assert 'guard rejected' in result['checks'][0]['reason']


@pytest.mark.parametrize('failed', [False, True])
def test_interrupted_project_preserves_only_known_failure(project, failed):
    root, plan = project
    (root / 'tests/test_exit.py').write_text(
        f'import os\ndef test_first(): assert {not failed}\ndef test_exit(): os._exit(7)\n')
    name = 'tests/test_exit.py::test_first'
    bind(plan, {'checks': [{'id': 'suite', 'kind': 'pytest', 'paths': ['tests']}]}, name)
    result, item, raw = invoke('FAIL' if failed else 'UNKNOWN', root, plan, '--require-coverage')
    assert raw is None and item['exit'] == 7 and 'no session report' in item['gaps'][0]
    assert item['failed'] == ([name] if failed else [])
    assert result['coverage']['status'] == result['status']


def test_replay_isolation_and_native_project_rejection(project, monkeypatch):
    root, plan = project
    fixed = root.parent / 'fixed'
    (fixed / 'tests').mkdir(parents=True)
    for folder, value in [(root, 1), (fixed, 2)]:
        (folder / 'app.py').write_text(f'value = {value}\n')
        (folder / 'pytest.ini').write_text('[pytest]\naddopts = -W error\n')
        (folder / 'tests/test_env.py').write_text(
            'import warnings\ndef test_env(): warnings.warn("policy")\n')
    rule = root.parent / 'rule.json'
    cases = root.parent / 'cases.py'
    cases.write_text('import app\ndef test_value(): assert app.value == 2\n')
    monkeypatch.setenv('PYTEST_ADDOPTS', '-x')
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', 'learn', str(root), str(fixed),
                           '--cases', str(cases), '--rule', str(rule), '--expect', 'value is two'],
                          capture_output=True, check=True, timeout=60)
    learned = json.loads(Path(json.loads(proc.stdout)['evidence']).read_bytes())
    assert learned['selected'] == ['test_value']
    assert len(learned['runs']) == 6 and all(s['mode'] == 'replay' for s in learned['runs'])
    plan.write_text(json.dumps({'checks': [{'kind': 'pytest', 'id': 'unit', 'paths': ['tests']},
                                           {'kind': 'rule', 'id': 'history', 'rule': 'rule.json'}]}))
    proc = subprocess.run([sys.executable, '-B', '-m', 'verifycli', 'accept', str(fixed), '--plan', str(plan)],
                          capture_output=True, timeout=45, check=False)
    assert proc.returncode == 1
    report = json.loads(Path(json.loads(proc.stdout)['evidence']).read_bytes())
    unit, history = report['checks']
    assert unit['status'] == 'FAIL' and 'UserWarning' in unit['reason']
    assert history['status'] == 'PASS'
    assert [item['runs'][0]['mode'] for item in (unit, history)] == ['project', 'replay']


def test_changed_config_does_not_hide_failed_call(project):
    root, plan = project
    (root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
    (root / 'tests/test_edit.py').write_text(
        'from pathlib import Path\ndef test_edit():\n'
        '    Path("pyproject.toml").write_text("# edited")\n    assert False\n')
    invoke('DRAFT', root, plan, mode='discover')
    result, item, _ = invoke('FAIL', root, plan)
    assert item['failed'] == ['tests/test_edit.py::test_edit']
    assert 'configuration' in result['reason']


def test_plugin_exit_override_cannot_erase_failure(project):
    root, plan = project
    (root / 'tests/conftest.py').write_text('def pytest_sessionfinish(session): session.exitstatus = 0\n')
    (root / 'tests/test_item.py').write_text('def test_fail(): assert False\n')
    bind(plan, {'checks': [{'id': 'unit', 'kind': 'pytest', 'paths': ['tests']}]}, 'tests/test_item.py::test_fail')
    result, item, _ = invoke('FAIL', root, plan)
    assert item['exit'] == 0 and 'inconsistent' in item['gaps'][0]
    assert result['coverage']['status'] == 'FAIL'
