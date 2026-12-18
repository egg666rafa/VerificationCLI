"""Replay a single-parent correction with frozen parent tests and the changed test module."""
import ast
import io
import subprocess
import zipfile
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory


def tests(source):
    found = {}

    def visit(nodes, prefix=''):
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + '::')
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test'):
                found[prefix + node.name] = ast.dump(node)

    visit(ast.parse(source).body)
    return found


def learn_git(opts, report, dest, learn):
    def git(*args):
        proc = subprocess.run(['git', '-C', str(opts.project), '-c', 'core.autocrlf=false', *args],
                              capture_output=True, timeout=opts.timeout, check=False)
        if proc.returncode:
            raise ValueError('git: ' + proc.stderr.decode('utf8', 'replace')[:300])
        return proc.stdout

    def snapshot(head, root):
        with zipfile.ZipFile(io.BytesIO(git('archive', '--format=zip', head))) as archive:
            archive.extractall(root)

    if opts.rule.exists():
        raise ValueError('rule exists, choose a new filename')
    if opts.rule.is_relative_to(opts.project):
        raise ValueError('store rules outside the tested repository')
    fix = git('rev-parse', '--verify', '--end-of-options', opts.revision + '^{commit}').decode().strip()
    parents = git('rev-list', '--parents', '-1', fix).decode().split()[1:]
    if len(parents) != 1:
        raise ValueError('need a single-parent commit with local history')
    parent = parents[0]
    paths = git('diff', '--no-renames', '--name-only', '-z', parent, fix).decode().strip('\0').split('\0')
    changed = [p for p in paths if Path(p).match('test_*.py') or Path(p).match('*_test.py')]
    report['source'] = source = {'kind': 'git-test', 'parent': parent, 'fix': fix, 'test_files': changed}
    report['repository'] = str(opts.project)
    if len(changed) != 1 or any(Path(p).name == 'conftest.py' for p in paths):
        raise ValueError('need one changed pytest module with unchanged conftest.py')
    test = Path(changed[0])
    if test.is_absolute() or '..' in test.parts:
        raise ValueError('invalid test path')
    source['blob'] = git('rev-parse', '--verify', fix + ':' + changed[0]).decode().strip()
    with TemporaryDirectory(dir=dest) as tmp:
        bad, fixed = Path(tmp) / 'parent', Path(tmp) / 'fixed'
        snapshot(parent, bad)
        snapshot(fix, fixed)
        previous, current = bad / test, fixed / test
        content = current.read_bytes()
        if content != git('show', fix + ':' + changed[0]):
            raise ValueError('archived test does not match its Git blob')
        old = previous.read_bytes() if previous.exists() else b''
        before = tests(old)
        names = sorted(k for k, v in tests(content).items() if before.get(k) != v)
        if not names:
            raise ValueError('no added or modified test functions')
        source['changed'] = names
        # Only edit the disposable archive. The working tree, index and branch are untouched.
        if previous.exists():
            current.write_bytes(old)
        else:
            current.unlink()
        cases = dest / ('verify_' + source['blob'][:16] + '.py')
        cases.write_bytes(content)
        expect = opts.expect or git('show', '-s', '--format=%s', fix).decode().strip()
        replay = Namespace(**vars(opts))
        replay.bad, replay.project, replay.cases, replay.expect = bad, fixed, cases, expect
        return learn(replay, report, dest)
