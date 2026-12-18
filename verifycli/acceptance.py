"""Run the checks declared by a project. Never infer coverage from a zero exit alone."""
import ast
import hashlib
import json
import os
import platform
import subprocess
import time
from argparse import Namespace
from pathlib import Path

from .cli import INPUT_ERRORS, check, digest, require, summary, unique_fields
from .discovery import NPM, directory, generate
from .tool_checks import npm_check, python_check


def names(values, label):
    require(isinstance(values, list) and values and all(isinstance(k, str) and k.strip() for k in values)
            and len(set(values)) == len(values), f'need nonempty, unique {label}')
    return values


def capture(opts, item, dest, label, command, *, env=None):
    output, log = dest / (label + '.out'), dest / (label + '.log')
    step = {'command': command, 'cwd': str(opts.project), 'raw': output.name, 'log': log.name, 'exit': None}
    item['runs'].append(step)
    start = time.monotonic()
    try:
        with output.open('xb') as out, log.open('xb') as err:
            proc = subprocess.run(command, cwd=opts.project, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                  timeout=opts.timeout, env=env, check=False)
        step.update(exit=proc.returncode, sha256=digest(output))
    finally:
        step['seconds'] = round(time.monotonic() - start, 3)
    return proc.returncode, output.read_text(encoding='utf8')


def ruff(opts, item, dest, spec):
    binary = [opts.python, '-B', '-m', 'ruff']
    code, version = capture(opts, item, dest, 'version', [*binary, '--version'])
    require(code == 0 and version.startswith('ruff '), 'Ruff unavailable, see version.log')
    item['version'] = version.strip()
    command = [*binary, 'check', '--no-cache', '--no-fix', '--no-fix-only']
    if 'select' in spec:
        selectors = names(spec['select'], 'Ruff selectors')
        require(all(k.isalnum() for k in selectors), 'invalid Ruff selector')
        command.append('--select=' + ','.join(selectors))
    targets = ['--', *spec['paths']]
    code, files = capture(opts, item, dest, 'files', [*command, '--show-files', *targets])
    require(code == 0 and files.strip(), 'Ruff unavailable or no files, see files.log')
    item['files'] = len(files.splitlines())
    code, raw = capture(opts, item, dest, 'ruff', [*command, '--output-format=json', *targets])
    require(code in (0, 1) and raw.strip(), 'Ruff did not finish, see ruff.log')
    rows = json.loads(raw)
    require(isinstance(rows, list) and code == int(bool(rows)), 'inconsistent Ruff report')
    require(all(isinstance(row, dict) and row.get('filename') and row.get('message') and row.get('code') != 'E902'
                for row in rows), 'incomplete Ruff diagnostic or file error')
    item['diagnostics'] = len(rows)
    return 'FAIL' if rows else 'PASS'


def mocha_results(raw, code):
    data = json.loads(raw, object_pairs_hook=unique_fields)
    stats = data['stats']
    groups = {}
    for key in ('tests', 'passes', 'pending', 'failures'):
        rows = data[key]
        require(isinstance(rows, list) and stats[key] == len(rows), 'inconsistent Mocha ' + key)
        groups[key] = [row['fullTitle'] for row in rows]
    titles = names(groups['tests'], 'Mocha test titles')
    require(sorted(titles) == sorted(groups['passes'] + groups['pending'] + groups['failures']),
            'inconsistent Mocha test inventory')
    require(not groups['pending'] and not any(row['currentRetry'] for row in data['tests']),
            'pending or retried Mocha test')
    for failure in data['failures']:
        require(failure['err']['name'] == 'AssertionError', 'non-assertion Mocha error')
    require(code == min(len(groups['failures']), 255), 'inconsistent Mocha exit')
    return titles, groups['failures']


def mocha(opts, item, dest, spec):
    resolve = ['node', '-p', ("JSON.stringify({binary:require.resolve('mocha/bin/mocha.js'),"
                              "mocha:require('mocha/package.json').version,node:process.version})")]
    code, info = capture(opts, item, dest, 'resolve', resolve)
    require(code == 0 and info.strip(), 'Mocha unavailable, see resolve.log')
    item['version'] = tools = json.loads(info)
    output = dest / 'mocha.json'
    command = ['node', tools['binary'], '--no-config', '--no-package', '--reporter=json', '--forbid-only',
               '--reporter-option', 'output=' + str(output)]
    if 'require' in spec:
        command.extend('--require=' + k for k in names(spec['require'], 'Mocha modules'))
    env = os.environ.copy()
    env.pop('MOCHA_OPTIONS', None)
    code, _ = capture(opts, item, dest, 'mocha', [*command, '--', *spec['paths']], env=env)
    require(output.is_file(), 'Mocha did not produce a report, see mocha.log')
    item.update(report=output.name, sha256=digest(output))
    return mocha_results(output.read_bytes(), code)


def project_pytest(opts, item, dest, paths, original):
    """Run the original project selection once, with an observer in the target interpreter."""
    args = paths if not original else original.split('pytest', 1)[1].split()
    command = [opts.python, '-m', 'pytest', *args]
    gaps = []
    if original and not original.startswith(('python -m ', 'python3 -m ')):
        # pytest console scripts do not add cwd to sys.path like python -m pytest.
        launcher = Path(opts.python).with_name('pytest.exe' if os.name == 'nt' else 'pytest')
        if original.startswith('.venv/'):
            launcher = opts.project / '.venv/bin/pytest'
        if launcher.is_file():
            command = [str(launcher), *args]
        else:
            gaps.append(f'{original}: pytest launcher unavailable, ran target Python -m pytest instead')
    plugin = dest / '_verifycli_observer.py'
    plugin.write_bytes(Path(__file__).with_name('pytest_capture.py').read_bytes())
    env = os.environ.copy()
    for key, prefix, sep in [('PYTHONPATH', str(dest), os.pathsep), ('PYTEST_PLUGINS', plugin.stem, ',')]:
        env[key] = prefix + (sep + env[key] if env.get(key) else '')
    log, output, events = dest / 'pytest.log', dest / 'pytest.json', dest / 'pytest-failures.jsonl'
    step = {'label': 'pytest', 'mode': 'project', 'command': command, 'cwd': str(opts.project),
            'observer_sha256': digest(plugin), 'log': log.name, 'exit': None,
            'env_sha256': {key: hashlib.sha256(os.environ[key].encode()).hexdigest()
                           for key in ('PYTEST_ADDOPTS', 'PYTHONPATH', 'PYTEST_PLUGINS',
                                       'PYTEST_DISABLE_PLUGIN_AUTOLOAD') if key in os.environ}}
    item['runs'].append(step)
    start = time.monotonic()
    try:
        with log.open('xb') as stream:
            proc = subprocess.run(command, cwd=opts.project, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, timeout=opts.timeout, check=False)
        step['exit'] = proc.returncode
    except subprocess.TimeoutExpired:
        gaps.append(f'pytest timed out after {opts.timeout}s')
    finally:
        step['seconds'] = round(time.monotonic() - start, 3)
    item['exit'] = step['exit']
    failures = {}
    if events.is_file():
        step.update(events=events.name, events_sha256=digest(events))
        for line in events.read_bytes().splitlines():
            try:
                event = json.loads(line)
                if event['status'] == 'failed':
                    failures.setdefault(event['test'], event)
            except INPUT_ERRORS:
                gaps.append('incomplete pytest failure record')
                break
    if failures:
        item.update(status='FAIL', failed=list(failures), reason=pytest_reason(next(iter(failures.values()))))
    if not output.is_file():
        gaps.append(f"pytest exit {step['exit']}, no session report")
        item.update(gaps=gaps, tests=list(failures), failed=list(failures))
        item.setdefault('reason', gaps[0])
        return 'FAIL' if failures else 'UNKNOWN'
    raw = json.loads(output.read_bytes(), object_pairs_hook=unique_fields)
    native = raw['native']
    incomplete = raw['incomplete']
    step.update(raw=output.name, sha256=digest(output), native=summary(native))
    step['native']['incomplete'] = incomplete
    item.update(tests=list(native), total=len(native), failed=step['native']['failed'], calls=raw['calls'])
    gaps.extend(raw['errors'])
    if not native:
        gaps.append('pytest collected no tests')
    if raw['args'] != args or Path(raw['cwd']) != opts.project:
        gaps.append('pytest invocation differs from the reviewed arguments or working directory')
    if raw['config'] and digest(Path(raw['config'])) != raw['config_sha256']:
        gaps.append('pytest configuration changed during execution')
    if Path(opts.python).is_absolute() and Path(raw['executable']) != Path(opts.python):
        gaps.append(f"pytest ran with {raw['executable']} instead of {opts.python}")
    if set(failures) != set(item['failed']):
        gaps.append('pytest failure records differ from the session report')
        item['failed'] = list(dict.fromkeys([*failures, *item['failed']]))
    if raw['exit'] != step['exit'] or step['exit'] not in (0, 1) or (
            not incomplete and step['exit'] != int(bool(item['failed']))):
        gaps.append(f"pytest exit {step['exit']} inconsistent with session exit {raw['exit']} or test outcomes")
    if incomplete:
        item['incomplete'] = incomplete
        issue = next((pytest_reason(dict(event, test=name)) for name in incomplete
                      for event in raw['phases'].get(name, [])
                      if event['outcome'] != 'passed' and event.get('status') != 'failed'),
                     'incomplete pytest phases for ' + incomplete[0])
        if item['failed']:
            item['incomplete_reason'] = issue
        else:
            item['reason'] = issue
    if gaps:
        item['gaps'] = gaps
        if not item['failed']:
            item['reason'] = gaps[0]
    return 'FAIL' if item['failed'] else 'UNKNOWN' if incomplete or gaps else 'PASS'


def pytest_reason(event):
    detail = ' '.join((event.get('message') or event.get('detail', '')).split())
    kind = event.get('exception', event['outcome'])
    if not detail.startswith(kind):
        detail = f'{kind}: {detail}'
    return f"{event['test']} [{event['when']}] {detail[:350]}"


def evaluate(opts, item, dest, spec, original=None):
    kind = spec['kind']
    fields = {'rule': {'rule', 'rule_sha256'}, 'pytest': {'paths', 'required', 'default_paths'}, 'ruff': {'paths', 'select'},
              'mocha': {'paths', 'required', 'require'}, 'ruff-format': set(), 'mypy': {'paths'}}
    for tool in NPM.values():
        fields[tool] = {'script', 'package_sha256'}
    for tool in ('playwright', 'vitest'):
        fields[tool].add('required')
    require(isinstance(kind, str) and kind in fields, f'unsupported check: {kind}')
    require(set(spec) <= fields[kind] | {'id', 'kind', 'cwd'}, 'unexpected field in ' + spec['id'])
    opts = Namespace(**vars(opts))
    opts.project = directory(opts.project, spec.get('cwd', '.'))
    if kind in NPM.values():
        return npm_check(opts, item, dest, spec, capture)
    if kind == 'ruff-format':
        return python_check(opts, item, dest, spec, capture)
    if kind == 'rule':
        target = Namespace(**vars(opts))
        target.rule = (opts.plan.parent / spec['rule']).resolve()
        item['rule'] = str(target.rule)
        status = check(target, item, dest, inventory=True)
        result = item['runs'][-1]
        raw = json.loads((dest / result['raw']).read_bytes())
        item['tests'] = list(raw['native']) + list(raw['cases'])
        names(item['tests'], 'rule test IDs')
        item['failed'] = result['native']['failed'] + result['cases']['failed']
        return status
    if 'default_paths' in spec:
        require(spec['default_paths'] is True and 'paths' not in spec, 'choose default_paths or paths')
        paths = []
    else:
        paths = names(spec['paths'], 'paths')
    for path in paths:
        target = (opts.project / path).resolve()
        require(not path.startswith(('-', '@')) and not Path(path).is_absolute() and
                target.is_relative_to(opts.project) and target.exists(), 'missing or invalid project path: ' + path)
    if kind == 'ruff':
        return ruff(opts, item, dest, spec)
    if kind == 'mypy':
        return python_check(opts, item, dest, spec, capture)
    if kind == 'pytest':
        return project_pytest(opts, item, dest, paths, original)
    titles, failed = mocha(opts, item, dest, spec)
    item.update(tests=titles, total=len(titles), failed=failed)
    return 'FAIL' if failed else 'UNKNOWN' if item.get('incomplete') else 'PASS'


def baseline(path, report, specs, requirements):
    if not path:
        return {}
    content = path.read_bytes()
    previous = json.loads(content, object_pairs_hook=unique_fields)
    require(isinstance(previous, dict) and previous['mode'] == 'accept'
            and previous.get('mapped_status', previous['status']) in ('PASS', 'FAIL')
            and not previous.get('reason') and
            previous['plan_sha256'] == report['plan_sha256'], 'incompatible baseline or changed plan')
    require(isinstance(previous['checks'], list) and [c['spec'] for c in previous['checks']] == specs,
            'baseline checks differ')
    for item in previous['checks']:
        require(item['id'] == item['spec']['id'] and item['status'] in ('PASS', 'FAIL')
                and not item.get('incomplete') and not item.get('missing') and not item.get('gaps'),
                'incomplete baseline: ' + item['id'])
        if item['spec']['kind'] in ('pytest', 'rule', 'mocha', 'vitest', 'playwright'):
            names(item['tests'], 'baseline test IDs')
        if 'linked_sources' in item:
            require(isinstance(item['linked_sources'], dict), 'invalid baseline test sources')
    if requirements:
        # The reviewed plan determines what must be present, even if the report lost its coverage section.
        expected = behavior_coverage(requirements, previous['checks'], {})
        # Previously trusted reports predate the explicit scope label.
        if (isinstance(previous.get('coverage'), dict) and 'basis' not in previous['coverage']
                and not any(step.get('mode') == 'project' for c in previous['checks'] for step in c.get('runs', []))):
            expected.pop('basis')
        require(previous.get('coverage') == expected and all(
            row['evidence'] and all(e['status'] in ('PASS', 'FAIL') and e.get('source') for e in row['evidence'])
            for row in expected['behaviors']), 'baseline has unresolved behavior evidence')
    report.update(baseline=str(path.resolve()), baseline_sha256=hashlib.sha256(content).hexdigest())
    if 'environment' in previous:
        report['environment']['baseline_os'] = previous['environment']['local_os']
    return {item['id']: item for item in previous['checks']}


def compare(items, previous):
    delta = {'new_failures': [], 'existing_failures': [], 'missing': [], 'incomplete': []}
    for item in items:
        label = item['id']
        before = previous[label]
        if item.get('incomplete'):
            delta['incomplete'].extend(f'{label}: {k}' for k in item['incomplete'])
        elif item['status'] == 'UNKNOWN':
            delta['incomplete'].append(label)
        delta['missing'].extend(f'{label}: {k}' for k in item.get('missing', []))
        for name in item.get('failed', []):
            group = 'existing_failures' if name in before.get('failed', []) else 'new_failures'
            delta[group].append(f'{label}: {name}')
        if item['status'] == 'FAIL' and not item.get('failed'):
            group = 'existing_failures' if before['status'] == 'FAIL' else 'new_failures'
            delta[group].append(label)
    return delta


def verdict(states):
    if 'FAIL' in states:
        return 'FAIL'
    return 'PASS' if states == {'PASS'} else 'UNKNOWN'


def test_source(path, root, kind):
    source = {'file': path.relative_to(root).as_posix(), 'sha256': digest(path)}
    if kind == 'pytest' and path.suffix == '.py':
        # Keep the exact file identity. Compare the whole module, including helpers and decorators.
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == source['sha256'], 'test source changed during review')
        try:
            syntax = ast.dump(ast.parse(raw))
        except (SyntaxError, ValueError, RecursionError):
            # Project syntax may be newer than the CLI. Require an exact file match in that case.
            return source
        source['ast_sha256'] = hashlib.sha256(syntax.encode()).hexdigest()
    return source


def same_source(old, current):
    if old == current:
        return True
    if not isinstance(old, dict) or not current or not old.get('file') or old['file'] != current.get('file'):
        return False
    return (old.get('sha256') == current['sha256'] or
            bool(old.get('ast_sha256') and old['ast_sha256'] == current.get('ast_sha256')))


def linked_sources(item, links, root, dest):
    """Only fingerprint files referenced by critical tests in this run."""
    if not links or 'tests' not in item:
        return
    kind = item['spec']['kind']
    folder = directory(root, item['spec'].get('cwd', '.'))
    sources = item['linked_sources'] = {}
    by_file = {}
    files = None
    if kind == 'pytest' and item['runs'][-1].get('raw'):
        files = json.loads((dest / item['runs'][-1]['raw']).read_bytes())['files']
    elif kind == 'mocha':
        raw = json.loads((dest / item['report']).read_bytes())
        files = {t['fullTitle']: t.get('file') for t in raw['tests']}
    elif kind == 'playwright':
        raw = json.loads((dest / item['report']).read_bytes())
        folder = Path(raw['config']['rootDir']).resolve()
        require(folder.is_relative_to(root), 'browser test directory outside project')
    for test in sorted(links.intersection(item['tests'])):
        if kind == 'rule' and test in item['selected']:
            sources[test] = {'rule_sha256': item['rule_sha256']}
            continue
        if files is not None:
            name = files.get(test)
        elif kind == 'playwright':
            name = test.partition('::')[2].partition('::')[0]
        else:
            name = test.partition('::')[0]
        if name:
            path = (folder / name).resolve()
            if path.is_relative_to(root) and path.is_file():
                if path not in by_file:
                    by_file[path] = test_source(path, root, kind)
                sources[test] = by_file[path]


def behavior_coverage(requirements, items, previous):
    """Evaluate explicit links against individual outcomes, not the suite exit code."""
    if not requirements:
        return {'scope': 'checks_only', 'status': 'UNKNOWN',
                'next': 'declare critical behaviors with discover --require or attach a reviewed --rule'}
    checks = {item['id']: item for item in items}
    rows = []
    for title, links in requirements.items():
        evidence = []
        for label, ids in links.items():
            check = checks.get(label)
            for test in ids:
                entry = {'check': label, 'test': test, 'status': 'UNKNOWN'}
                if not check:
                    entry['next'] = 'restore this check or review its replacement in the plan'
                elif 'tests' not in check or 'failed' not in check:
                    entry['next'] = check.get('reason', 'bind a test ID from a test suite, not a static check')
                elif test not in check['tests']:
                    entry['next'] = 'restore the missing test or review its new ID and assertion'
                elif test not in check['failed'] and check.get('gaps'):
                    entry['next'] = check['gaps'][0]
                elif test not in check['failed'] and test in check.get('incomplete', []):
                    entry['next'] = 'resolve the incomplete test and rerun this check'
                else:
                    source = check.get('linked_sources', {}).get(test)
                    old = previous.get(label, {}).get('linked_sources', {}).get(test)
                    if source:
                        entry['source'] = source
                    changed = previous and not same_source(old, source)
                    if changed:
                        entry['baseline_source'] = old
                    if test in check['failed']:
                        entry.update(status='FAIL', next=check.get('next', 'inspect the failed assertion and reproduce the behavior'))
                    elif not source:
                        entry['next'] = 'verify the source file for this test before relying on it'
                    elif previous and not old:
                        entry['next'] = 'rerun the trusted baseline to capture the test source'
                    elif changed:
                        entry['next'] = ('developer: changed test source, restore or verify the assertion '
                                         'against the original counterexample before accepting a new baseline')
                    else:
                        entry['status'] = 'PASS'
                if check:
                    entry['dir'] = check['dir']
                evidence.append(entry)
        row = {'behavior': title, 'status': verdict({e['status'] for e in evidence}), 'evidence': evidence}
        if not evidence:
            row['next'] = 'bind an exact test ID from the report or add a rule that exercises this behavior'
        rows.append(row)
    return {'scope': 'declared', 'basis': 'bound_tests_only',
            'status': verdict({r['status'] for r in rows}), 'behaviors': rows}


def accept(opts, report, dest):
    report['environment'] = {'local_os': platform.system()}
    contents = opts.plan.read_bytes()
    report.update(plan=str(opts.plan), plan_sha256=hashlib.sha256(contents).hexdigest(), adapter=digest(Path(__file__)),
                  tool_checks=digest(Path(__file__).with_name('tool_checks.py')),
                  discovery=digest(Path(__file__).with_name('discovery.py')))
    require(opts.plan_sha256 is None or opts.plan_sha256 == report['plan_sha256'], 'unexpected plan digest')
    plan = json.loads(contents, object_pairs_hook=unique_fields)
    require(isinstance(plan, dict) and 'checks' in plan and set(plan) <= {'checks', 'source', 'requirements'},
            'expected checks and optional source and requirements')
    requirements = plan.get('requirements', {})
    if 'requirements' in plan:
        require(isinstance(requirements, dict) and requirements, 'expected nonempty requirements')
        for title, links in requirements.items():
            require(title.strip() and isinstance(links, dict), 'expected a behavior and its check mapping')
            for label, ids in links.items():
                require(label.strip(), 'empty evidence check ID')
                names(ids, 'evidence test IDs')
    specs = plan['checks']
    require(isinstance(specs, list) and all(isinstance(s, dict) for s in specs), 'invalid checks array')
    names([s.get('id') for s in specs], 'check IDs')
    if 'source' in plan:
        require(isinstance(plan['source'], dict), 'invalid source')
        workflow = plan['source'].get('workflow')
        expected = generate(opts.project, workflow, report=report)
        require(expected['source']['sha256'] == plan['source']['sha256'],
                ('workflow' if workflow else 'pytest configuration') + ' changed, review a new draft')
        report.update(source=plan['source'], unmapped=plan['source']['unmapped'])
        position = 0
        for original in expected['checks']:
            while position < len(specs) and specs[position]['id'] != original['id']:
                position += 1
            require(position < len(specs) and original.items() <= specs[position].items(),
                    'missing or changed workflow check: ' + original['id'])
            position += 1
        require(expected['source'] == plan['source'], 'changed workflow check coverage, review a new draft')
    previous = baseline(opts.baseline, report, specs, requirements)
    report['checks'] = []
    for index, spec in enumerate(specs, 1):
        folder = dest / f'{index:02d}'
        item = {'id': spec['id'], 'spec': spec, 'dir': folder.name, 'status': 'UNKNOWN', 'runs': []}
        report['checks'].append(item)
        try:
            folder.mkdir()
            original = report.get('pytest_commands', {}).get(spec['id'])
            item['status'] = evaluate(opts, item, folder, spec, original)
            required = set(previous.get(item['id'], {}).get('tests', []))
            required.update(item.get('missing', []))
            if 'required' in spec:
                required.update(names(spec['required'], 'required test IDs'))
            if required:
                item['missing'] = sorted(required - set(item['tests']))
                if item['missing']:
                    item.setdefault('reason', f"{len(item['missing'])} required tests missing")
                    if item['status'] != 'FAIL':
                        item['status'] = 'UNKNOWN'
            links = {k for row in requirements.values() for k in row.get(spec['id'], [])}
            if requirements and item.get('failed'):
                item['unbound_failures'] = [k for k in item['failed'] if k not in links]
            linked_sources(item, links, opts.project, folder)
        except INPUT_ERRORS as exc:
            if item['status'] != 'FAIL':
                item['status'] = 'UNKNOWN'
            detail = f'missing field: {exc}' if isinstance(exc, KeyError) else str(exc)
            item['reason'] = (item['reason'] + ' / ' if item.get('reason') else '') + detail
        if spec.get('kind') == 'pytest' and item['status'] != 'PASS':
            action = ('developer: reproduce and fix the failed check' if item['status'] == 'FAIL'
                      else 'developer: restore missing evidence and rerun in the project environment')
            if item['runs']:
                action += f", see {folder.name}/pytest.log"
            item['next'] = action
    if previous:
        report['comparison'] = compare(report['checks'], previous)
    results = {item['status'] for item in report['checks']}
    try:
        require(digest(opts.plan) == report['plan_sha256'], 'plan changed while running')
        if 'source' in plan:
            require(generate(opts.project, workflow) == expected, 'project configuration changed while running')
    except INPUT_ERRORS as exc:
        # Failure evidence already observed is still valid for this run.
        report['reason'] = f'cannot revalidate plan or project configuration: {exc}'
        results.add('UNKNOWN')
    report['coverage'] = behavior_coverage(requirements, report['checks'], previous)
    if report.get('unmapped') or requirements or opts.require_coverage:
        report['mapped_status'] = verdict(results)
    if requirements or opts.require_coverage:
        results.add(report['coverage']['status'])
    if report.get('unmapped'):
        results.add('UNKNOWN')
    return verdict(results)
