"""Check the reports and artifacts produced by the project's own developer tools."""
import json
import os
import re
import shutil
from pathlib import Path

from .cli import digest, require, unique_fields
from .discovery import NPM, manifest


def outcome(code, failed):
    require(code == int(bool(failed)), 'exit code disagrees with tool results')
    return 'FAIL' if failed else 'PASS'


def vitest_results(data, code, root):
    ids, failed = [], []
    for suite in data['testResults']:
        path = Path(suite['name']).resolve().relative_to(root).as_posix()
        require(suite['assertionResults'], f'empty Vitest suite: {path}')
        before = len(failed)
        for test in suite['assertionResults']:
            key = path + '::' + test['fullName']
            ids.append(key)
            require(test['status'] in ('passed', 'failed'), 'incomplete Vitest test: ' + key)
            if test['status'] == 'failed':
                require(any('AssertionError' in msg or 'expect(' in msg for msg in test['failureMessages']),
                        'Vitest runtime error: ' + key)
                failed.append(key)
        require(suite['status'] == ('failed' if len(failed) > before else 'passed'), 'inconsistent Vitest suite')
    require(data['numTotalTests'] == len(ids) and data['numFailedTests'] == len(failed)
            and data['numPassedTests'] == len(ids) - len(failed) and data['success'] is (not failed)
            and not data['numPendingTests'] and not data['numTodoTests'], 'inconsistent Vitest totals')
    outcome(code, failed)
    return ids, failed


def playwright_results(data, code):
    ids, failed, incomplete = [], [], []
    counts = dict.fromkeys(('expected', 'unexpected', 'skipped', 'flaky'), 0)

    def visit(suite, parents):
        for spec in suite.get('specs', []):
            require(spec['tests'], 'empty Playwright spec')
            for test in spec['tests']:
                key = '::'.join([test['projectName'], spec['file'], *parents, spec['title']])
                ids.append(key)
                counts[test['status']] += 1
                if test['expectedStatus'] != 'passed' or len(test['results']) != 1:
                    incomplete.append(key)
                    continue
                result = test['results'][0]
                state = result['status']
                if state not in ('passed', 'failed') or result['retry'] != 0:
                    incomplete.append(key)
                    continue
                require(test['status'] == ('expected' if state == 'passed' else 'unexpected'),
                        'inconsistent Playwright outcome: ' + key)
                if state == 'failed':
                    message = result['error']['message']
                    if 'expect(' in message or 'AssertionError' in message:
                        failed.append(key)
                    else:
                        incomplete.append(key)
                else:
                    require(not result.get('errors'), 'unexpected Playwright error: ' + key)
        for child in suite.get('suites', []):
            visit(child, [*parents, child['title']])

    require(not data['errors'], 'Playwright setup or runner error')
    for suite in data['suites']:
        visit(suite, [])
    stats = data['stats']
    require(all(stats[k] == n for k, n in counts.items()), 'inconsistent Playwright totals')
    outcome(code, counts['unexpected'])
    return ids, failed, incomplete


def vite_output(root, previous, item):
    dist = (root / 'dist').resolve()
    path = dist / '.vite/manifest.json'
    require(dist.is_relative_to(root) and path.is_file() and path.stat().st_mtime_ns != previous,
            'missing or stale Vite manifest')
    files = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    require(isinstance(files, dict) and any(row.get('isEntry') for row in files.values()), 'no Vite entry')
    outputs = {}
    for row in files.values():
        for name in [row['file'], *row.get('css', []), *row.get('assets', [])]:
            built = (dist / name).resolve()
            require(built.is_relative_to(dist) and built.is_file() and built.stat().st_size,
                    'missing Vite artifact: ' + name)
            outputs[name] = digest(built)
    item.update(artifacts=outputs, manifest_sha256=digest(path))


def npm_check(opts, item, dest, spec, capture):
    root, kind = opts.project, spec['kind']
    package, sha = manifest(root)
    key = spec['script']
    require(isinstance(key, str) and re.fullmatch(r'[\w][\w:.-]*', key), 'invalid npm script name')
    script = package.get(key)
    require(sha == spec['package_sha256'] and NPM.get(script) == kind, 'npm script changed or unsupported')
    npm = shutil.which('npm.cmd' if os.name == 'nt' else 'npm')
    require(npm, 'npm unavailable')
    cmd = [npm, 'run', key]
    env = dict(os.environ, CI='true', npm_config_audit='false', npm_config_fund='false')
    output = dest / (kind + '.json')
    item['script'] = script
    if kind == 'vitest':
        cmd.extend(['--', '--reporter=json', '--outputFile=' + str(output)])
    elif kind == 'playwright':
        env['PLAYWRIGHT_JSON_OUTPUT_FILE'] = str(output)
        cmd.extend(['--', '--forbid-only', '--reporter=json', '--output=' + str(dest / 'artifacts')])
    elif kind == 'eslint':
        cmd.extend(['--', '--format=json', '--output-file', str(output)])
    elif kind == 'typescript':
        cmd.extend(['--', '--listFiles'])
        if '-b' in script.split():
            cmd.append('--force')
    elif kind == 'vite':
        path = root / 'dist/.vite/manifest.json'
        previous = path.stat().st_mtime_ns if path.exists() else None
        cmd.extend(['--', '--manifest'])
    code, stdout = capture(opts, item, dest, kind, cmd, env=env)
    require(manifest(root)[1] == sha, 'package.json changed during execution')
    if kind in ('vitest', 'playwright', 'eslint'):
        require(output.is_file(), 'no structured report, see ' + kind + '.log')
        item.update(report=output.name, sha256=digest(output))
        data = json.loads(output.read_bytes(), object_pairs_hook=unique_fields)
        if kind == 'eslint':
            require(isinstance(data, list) and data, 'no ESLint files')
            errors = sum(row['errorCount'] for row in data)
            warnings = sum(row['warningCount'] for row in data)
            item.update(files=len(data), diagnostics=errors, warnings=warnings)
            return outcome(code, errors or ('--max-warnings 0' in script and warnings))
        if kind == 'vitest':
            ids, failed = vitest_results(data, code, root)
        else:
            ids, failed, incomplete = playwright_results(data, code)
            item['incomplete'] = incomplete
        require(ids and len(ids) == len(set(ids)), 'empty or ambiguous test inventory')
        item.update(tests=ids, total=len(ids), failed=failed)
        if item.get('incomplete'):
            item['reason'] = 'some browser tests timed out, retried, skipped or ended without a valid assertion'
            return 'FAIL' if failed else 'UNKNOWN'
        return outcome(code, failed)
    if kind == 'prettier':
        require(code in (0, 1) and 'Checking formatting...' in stdout, 'Prettier failed to run')
        if code == 0:
            require('All matched files use Prettier code style!' in stdout, 'incomplete Prettier report')
        return outcome(code, code)
    if re.search(r'\(\d+,\d+\): error TS\d+:', stdout):
        require(code in (1, 2), 'inconsistent TypeScript diagnostics')
        return 'FAIL'
    if kind == 'typescript':
        require(code == 0, 'typecheck did not finish, see typescript.out')
        sources = [p for p in stdout.splitlines() if p.endswith(('.ts', '.tsx', '.cts', '.mts', '.js', '.jsx'))
                   and 'node_modules' not in Path(p).parts and Path(p).is_absolute()
                   and Path(p).is_relative_to(root) and Path(p).is_file() and not p.endswith('.d.ts')]
        require(sources, 'no project sources type-checked')
        item['files'] = len(sources)
    elif kind == 'vite':
        if code and 'error during build' in (dest / 'vite.log').read_text(encoding='utf8', errors='replace'):
            return 'FAIL'
        require(code == 0, 'build did not finish, see vite.log')
        vite_output(root, previous, item)
    else:
        raise ValueError('unsupported npm task')
    return 'PASS'


def python_check(opts, item, dest, spec, capture):
    kind = spec['kind']
    command = [opts.python, '-B', '-m']
    if kind == 'ruff-format':
        command.extend(['ruff', 'format', '--check', '--no-cache', '.'])
        passed, failed = r'\b[1-9]\d* files? already formatted', r'\b[1-9]\d* files? would be reformatted'
    else:
        command.extend(['mypy', *spec['paths']])
        passed, failed = r'Success: no issues found in [1-9]\d* source files?', r'Found [1-9]\d* errors? in'
    code, text = capture(opts, item, dest, kind, command)
    require(re.search(passed if code == 0 else failed, text), 'incomplete ' + kind + ' report')
    return outcome(code, code)
