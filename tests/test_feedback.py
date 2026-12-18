"""The opt-in observer must not change a test result or export identifiers."""
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from verifycli import feedback


@pytest.fixture
def project(tmp_path, monkeypatch):
    state = tmp_path / 'private'
    root = tmp_path / 'Business-Project'
    root.mkdir()
    monkeypatch.setenv('VERIFYCLI_STATE_DIR', str(state))
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv('PRIVATE_TEST_INPUT', 'fake-credential-canary')
    (root / 'test_item.py').write_text(
        'import os\n'
        'def test_customer_identity():\n'
        '    assert os.path.exists("fixed"), os.environ["PRIVATE_TEST_INPUT"]\n'
        'def test_other(): pass\n')
    return root


def invoke(*args, code=0, cwd=None, warning=False):
    result = subprocess.run([sys.executable, '-B', '-m', *map(str, args)], cwd=cwd,
                            capture_output=True, timeout=45, check=False)
    assert result.returncode == code, (result.stdout, result.stderr)
    assert (b'feedback unavailable' in result.stderr) == warning, result.stderr
    return result.stdout


def manage(project, action, *args, code=0):
    return json.loads(invoke('verifycli', 'feedback', action, project, *args, code=code))


def native(project, *args, code=0, warning=False):
    return invoke('pytest', '-p', 'verifycli.observe', '-q', *args, cwd=project, code=code, warning=warning)


def test_consent_scoped_to_user_and_project_revoke_and_purge(project, monkeypatch):
    state = project.parent / 'private'
    assert not manage(project, 'status')['enabled']
    assert b'1 failed' in native(project, code=1)
    assert not state.exists()
    assert manage(project, 'enable', '--days', '7')['days'] == 7
    native(project, code=1)
    other = project / 'nested'
    other.mkdir()
    assert not manage(other, 'status')['enabled']
    with monkeypatch.context() as context:
        context.setenv('VERIFYCLI_STATE_DIR', str(project.parent / 'other-user'))
        assert not manage(project, 'status')['enabled']
        native(project, code=1)
    assert not manage(project, 'disable')['enabled']
    native(project, code=1)
    assert manage(project, 'summary')['runs'] == 1
    assert not manage(project, 'purge')['enabled']
    assert manage(project, 'status')['runs'] == 0
    assert (project / 'test_item.py').is_file()


def test_repeat_needs_real_recovery_and_sharing_needs_current_preview(project):
    manage(project, 'enable')
    native(project, code=1)
    native(project, '-k', 'other')
    native(project, code=1)
    (project / 'fixed').touch()
    native(project)
    (project / 'fixed').unlink()
    native(project, code=1)
    summary = manage(project, 'summary')
    assert summary['runs'] == 5 and summary['failures'] == 3
    assert summary['repeat_failures'] == summary['recurrence_candidates'] == summary['recoveries'] == 1
    assert summary['machine_ms'] > 0 and summary['false_blocks'] == 0
    preview = manage(project, 'preview')
    out = project.parent / 'share.json'
    assert not out.exists()
    manage(project, 'mark', '--run', '2', '--as', 'false-block', code=2)
    manage(project, 'mark', '--run', '1', '--as', 'reviewed')
    manage(project, 'export', '--out', out, '--confirm', preview['sha256'], code=2)
    assert not out.exists()
    current = manage(project, 'preview')
    manage(project, 'export', '--out', out, '--confirm', current['sha256'])
    assert hashlib.sha256(out.read_bytes()).hexdigest() == current['sha256']
    assert json.loads(out.read_bytes()) == current['aggregate'] == manage(project, 'summary')
    assert all(type(v) is int for v in current['aggregate'].values())
    manage(project, 'export', '--out', out, '--confirm', current['sha256'], code=2)
    for path in [out, *(project.parent / 'private').rglob('*')]:
        if path.is_file():
            for canary in (b'Business-Project', b'fake-credential-canary', b'test_customer_identity',
                           b'test_item.py', b'AssertionError', b'verifycli.observe'):
                assert canary not in path.read_bytes()


def test_evidence_gap_is_not_a_confirmed_false_block(project):
    manage(project, 'enable')
    (project / 'fixed').touch()
    plan = project.parent / 'plan.json'
    plan.write_text(json.dumps({'checks': [
        {'kind': 'pytest', 'id': 'unit', 'paths': ['test_item.py'], 'required': ['test_item.py::test_old']}
    ]}))
    result = json.loads(invoke('verifycli', 'accept', project, '--plan', plan, code=2))
    assert result['status'] == 'UNKNOWN' and result['checks'][0]['missing'] == ['test_item.py::test_old']
    stats = manage(project, 'summary')
    assert stats['unknown'] == stats['review_candidates'] == 1 and stats['false_blocks'] == 0
    item, = manage(project, 'events')['events']
    manage(project, 'mark', '--run', item['id'], '--as', 'false-block')
    assert manage(project, 'summary')['false_blocks'] == 1
    assert json.loads(Path(result['evidence']).read_bytes())['status'] == 'UNKNOWN'
    manage(project, 'mark', '--run', item['id'], '--as', 'clear')
    assert manage(project, 'summary')['false_blocks'] == 0


def test_replay_success_counted_without_forcing_a_report(project):
    candidates = project.parent / 'counterexample.py'
    candidates.write_text('from pathlib import Path\ndef test_original(): assert Path("fixed").exists()\n')
    rule = project.parent / 'rule.json'
    rule.write_text(json.dumps({'version': 2, 'scope': 'cases_only', 'file': candidates.name, 'expect': 'private-note',
                                'sha256': hashlib.sha256(candidates.read_bytes()).hexdigest(), 'selected': ['test_original']}))
    manage(project, 'enable')
    command = ('verifycli', 'check', project, '--rule', rule)
    assert json.loads(invoke(*command, code=1))['cases']['failed'] == ['test_original']
    (project / 'fixed').touch()
    assert json.loads(invoke(*command))['evidence'] is None
    (project / 'fixed').unlink()
    invoke(*command, code=1)
    stats = manage(project, 'summary')
    assert stats['runs'] == 3 and stats['recurrence_candidates'] == 1
    rule.write_text(rule.read_text().replace('private-note', 'other-note'))
    invoke(*command, code=1)
    assert manage(project, 'summary')['rule_changes'] == 1
    assert manage(project, 'summary')['repeat_failures'] == 0
    assert 'private-note' not in json.dumps(manage(project, 'events'))


def test_expiry_revocation_and_reenable_during_run(project, monkeypatch):
    manage(project, 'enable', '--days', '0', code=2)
    assert not (project.parent / 'private').exists()
    manage(project, 'enable', '--days', '1')
    session = feedback.start(project)
    event = {'mode': 'pytest', 'status': 'FAIL', 'outcomes': {'test': True}, 'seconds': 1}
    with monkeypatch.context() as past:
        past.setattr(feedback.time, 'time', lambda: 1000)
        feedback.record(session, event)
        feedback.record(session, event)
    assert manage(project, 'summary')['runs'] == 0
    feedback.record(session, event)
    assert manage(project, 'summary')['repeat_failures'] == 0
    manage(project, 'disable')
    manage(project, 'enable')
    feedback.record(session, event)
    assert manage(project, 'summary')['runs'] == 1
    manage(project, 'purge')
    manage(project, 'enable')
    feedback.record(session, event)
    assert manage(project, 'summary')['runs'] == 0


def test_lost_storage_does_not_change_native_result_or_cli_verdict(project):
    manage(project, 'enable')
    with sqlite3.connect(feedback.database(project)) as db:
        db.execute('BEGIN IMMEDIATE')
        assert b'1 failed' in native(project, code=1, warning=True)
        (project / 'fixed').touch()
        assert b'2 passed' in native(project, warning=True)
    assert manage(project, 'summary')['runs'] == 0
    feedback.database(project).write_bytes(b'corrupt')
    plan = project.parent / 'plan.json'
    plan.write_text(json.dumps({'checks': [{'kind': 'pytest', 'id': 'unit', 'paths': ['test_item.py']}]}))
    (project / 'fixed').unlink()
    result = json.loads(invoke('verifycli', 'accept', project, '--plan', plan, code=1, warning=True))
    assert result['status'] == 'FAIL' and result['checks'][0]['failed'] == ['test_item.py::test_customer_identity']
    assert manage(project, 'status', code=2)['status'] == 'UNKNOWN'


def test_nested_pytest_and_learning_count_once(project, monkeypatch):
    other = project.parent / 'bad'
    other.mkdir()
    (project / 'fixed').touch()
    cases = project.parent / 'demo.py'
    cases.write_text('from pathlib import Path\ndef test_original(): assert Path("fixed").exists()\n')
    rule = project.parent / 'rule.json'
    monkeypatch.setenv('PYTEST_PLUGINS', 'verifycli.observe')
    manage(project, 'enable')
    invoke('verifycli', 'learn', other, project, '--standalone', '--cases', cases,
           '--expect', 'fixed marker', '--rule', rule)
    plan = project.parent / 'plan.json'
    plan.write_text(json.dumps({'checks': [
        {'kind': 'pytest', 'id': 'unit', 'paths': ['test_item.py']},
        {'kind': 'rule', 'id': 'history', 'rule': rule.name},
    ]}))
    invoke('verifycli', 'accept', project, '--plan', plan)
    stats = manage(project, 'summary')
    assert stats['runs'] == 2 and stats['screening_runs'] == 1 and stats['failures'] == 0
    assert [e['mode'] for e in manage(project, 'events')['events']] == ['learn', 'accept']


def test_no_consent_by_checking_in_shared_settings(project, monkeypatch):
    monkeypatch.setenv('VERIFYCLI_STATE_DIR', str(project / 'shared'))
    manage(project, 'enable', code=2)
    assert not (project / 'shared').exists()
    monkeypatch.setenv('VERIFYCLI_STATE_DIR', '.')
    manage(project, 'enable', code=2)


def test_skip_and_teardown_error_never_recover_a_failure(project):
    manage(project, 'enable')
    native(project, code=1)
    (project / 'fixed').touch()
    fixture = project / 'conftest.py'
    fixture.write_text('import pytest\n@pytest.fixture(autouse=True)\ndef state():\n    yield\n    assert False\n')
    native(project, code=1)
    fixture.write_text('import pytest\n@pytest.fixture(autouse=True)\ndef state(): pytest.skip()\n')
    native(project)
    native(project, '--collect-only')
    stats = manage(project, 'summary')
    assert stats['runs'] == 3 and stats['unknown'] == 2 and stats['recoveries'] == 0
