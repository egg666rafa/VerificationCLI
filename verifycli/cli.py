"""Keep repeatable regressions for pytest. Run your project's tests as usual."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from difflib import get_close_matches
from pathlib import Path
from tempfile import mkdtemp

from . import __version__, feedback
from .history import learn_git

RUNNER = Path(__file__).with_name('runner.py').resolve()
CODES = {'PASS': 0, 'FAIL': 1, 'UNKNOWN': 2, 'DRAFT': 0}
INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, SyntaxError, zipfile.BadZipFile, subprocess.SubprocessError)


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evidence_bytes(path, step):
    """Hash the same bytes that will be parsed as evidence."""
    data = path.read_bytes()
    step['sha256'] = hashlib.sha256(data).hexdigest()
    return data


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON field: ' + key)
        result[key] = value
    return result


def save(path, obj):
    with path.open('x', encoding='utf8') as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def arguments():
    parser = argparse.ArgumentParser(prog='verifycli', description=__doc__)
    parser.add_argument('--version', action='version', version='%(prog)s ' + __version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--out', type=Path, help='keep a report here, including successful standalone replays')
    common.add_argument('--python', default=sys.executable, help='target Python with pytest')
    common.add_argument('--timeout', type=int, default=180, help='seconds per subprocess')
    rule = argparse.ArgumentParser(add_help=False, parents=[common])
    rule.add_argument('--rule', type=Path, required=True, help='rule JSON to create or read')
    sub = parser.add_subparsers(dest='mode', required=True)
    feedback.add_commands(sub)
    learn = sub.add_parser('learn', parents=[rule], help='screen counterexamples on broken and fixed snapshots')
    learn.add_argument('bad', type=Path)
    learn.add_argument('project', metavar='fixed', type=Path)
    learn.add_argument('--cases', required=True, type=Path, help='standalone external pytest file')
    learn.add_argument('--expect', required=True, help='behavior this correction protects')
    history = sub.add_parser('learn-git', parents=[rule], help='reuse tests from a local Git correction')
    history.add_argument('project', metavar='repository', type=Path)
    history.add_argument('revision')
    history.add_argument('--expect', help='expected behavior (default commit subject)')
    for command in (learn, history):
        command.add_argument('--standalone', action='store_true',
                             help='archive only the counterexamples; run project tests separately')
        command.add_argument('--native', action='append', help='relative pytest target, repeatable (default tests)')
        command.add_argument('--ignore', action='append', default=[])
        command.add_argument('--doctest-modules', action='store_true')
    sub.add_parser('check', parents=[rule], help='replay the stored scope').add_argument('project', type=Path)
    discover = sub.add_parser('discover', parents=[common], help='optional: draft a compatibility plan')
    discover.add_argument('project', type=Path)
    discover.add_argument('--workflow', help='relative workflow path, required if more than one exists')
    discover.add_argument('--plan', type=Path, required=True)
    discover.add_argument('--require', action='append', default=[], metavar='BEHAVIOR',
                          help='declare a behavior needing test evidence, repeatable')
    discover.add_argument('--rule', type=Path, action='append', default=[], metavar='RULE',
                          help='attach a learned rule with its expected behavior and selected tests, repeatable')
    accept = sub.add_parser('accept', parents=[common], help='optional: run a reviewed plan and report evidence')
    accept.add_argument('project', type=Path)
    accept.add_argument('--plan', type=Path, required=True)
    accept.add_argument('--plan-sha256', help='require the approved plan digest')
    accept.add_argument('--baseline', type=Path, help='prior accept report for inventory and failure comparison')
    accept.add_argument('--require-coverage', action='store_true',
                        help='block a checks-only plan that does not declare any critical behavior')
    opts = parser.parse_args()
    opts.project = opts.project.resolve()
    if opts.mode == 'feedback':
        return opts
    if opts.mode in ('accept', 'discover'):
        opts.plan = opts.plan.resolve()
    else:
        opts.rule = opts.rule.resolve()
    if Path(opts.python).is_file():
        # Resolving a venv symlink on POSIX would switch to the base interpreter.
        opts.python = str(Path(opts.python).absolute())
    return opts


def summary(results):
    return {'total': len(results), 'failed': [k for k, v in results.items() if v == 'failed'],
            'incomplete': [k for k, v in results.items() if v not in ('passed', 'failed')]}


def run_command(step, env, timeout, stdout, stderr=subprocess.STDOUT):
    """Time the recorded command, keeping replay input separate from project checks."""
    stdin = {'input': json.dumps(step['request']).encode()} if 'request' in step else {'stdin': subprocess.DEVNULL}
    start = time.monotonic()
    try:
        proc = subprocess.run(step['command'], cwd=step['cwd'], env=env, stdout=stdout,
                              stderr=stderr, timeout=timeout, check=False, **stdin)
        step['exit'] = proc.returncode
        return proc.returncode
    finally:
        step['seconds'] = round(time.monotonic() - start, 3)


def run(opts, report, dest, label, root, spec, cases=None, selected=None, *, inventory=False):
    """Controlled screening and replay only. Project checks use native pytest."""
    require(root.is_dir(), f'project directory missing: {root}')
    for p in spec.get('native', []) + spec.get('ignore', []):
        require(isinstance(p, str) and p and not p.startswith(('-', '@')) and not Path(p).is_absolute()
                and (root / p).resolve().is_relative_to(root), 'invalid test path')
    args = [*spec.get('native', []), *('--ignore=' + p for p in spec.get('ignore', []))]
    if spec.get('doctest'):
        args.append('--doctest-modules')
    if cases:
        require(not cases.is_relative_to(root), 'use an external candidate file')
        require(digest(cases) == spec['sha256'], 'candidate source changed')
    output = dest / (label + '.json')
    log = dest / (label + '.log')
    payload = {'args': args, 'cases': str(cases) if cases else None, 'selected': selected, 'output': str(output)}
    if cases and not selected and 'source' in spec:
        payload['changed'] = spec['source']['changed']
    cmd = [opts.python, '-B', '-X', 'utf8', '-X', 'pycache_prefix=' + str(dest / 'cache'), str(RUNNER)]
    step = {'label': label, 'mode': 'replay', 'cwd': str(root), 'command': cmd, 'request': payload,
            'log': log.name, 'exit': None}
    report['runs'].append(step)
    env = dict(os.environ, PYTEST_ADDOPTS='', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONDONTWRITEBYTECODE='1')
    with log.open('xb') as stream:
        code = run_command(step, env, opts.timeout, stream)
    require(output.is_file(), f'{label}: pytest produced no report, see {log.name}')
    raw = json.loads(evidence_bytes(output, step), object_pairs_hook=unique_fields)
    step.update(raw=output.name, calls=raw['calls'], native=summary(raw['native']), cases=summary(raw['cases']))
    for group in ('native', 'cases'):
        # A failed assertion and a teardown error can belong to the same test.
        step[group]['incomplete'] = list(dict.fromkeys(step[group]['incomplete'] + raw['incomplete'][group]))
    if cases:
        require(digest(cases) == spec['sha256'], 'candidate changed during run')
    require(not raw['errors'], f"{label}: {raw['errors']}")
    require(bool(raw['native']) == bool(spec.get('native')) and bool(raw['cases']) == bool(cases),
            label + ': empty or unexpected suite')
    if selected is not None:
        require(set(raw['cases']) == set(selected), label + ': selected tests missing')
    if step['native']['incomplete'] or step['cases']['incomplete']:
        require(inventory, label + ': skipped, errored or unexecuted test')
        require(code == raw['exit'] and code in (0, 1), label + ': incomplete pytest run')
    else:
        failed = bool(step['native']['failed'] or step['cases']['failed'])
        require(code == raw['exit'] == int(failed), label + ': pytest exit inconsistent with results')
    return raw['native'], raw['cases']


def learn(opts, report, dest):
    bad, fixed, cases = opts.bad.resolve(), opts.project, opts.cases.resolve()
    require(not opts.rule.exists(), 'rule exists, choose a new filename')
    require(bad != fixed and opts.expect.strip(), 'need distinct snapshots and an expected behavior')
    sha = digest(cases)
    stored = opts.rule.parent / cases.name if opts.mode == 'learn-git' else cases
    spec = {'expect': opts.expect, 'sha256': sha}
    if opts.standalone:
        require(not (opts.native or opts.ignore or opts.doctest_modules),
                '--standalone cannot discard --native, --ignore or --doctest-modules')
        require(not any(opts.rule.is_relative_to(root) or cases.is_relative_to(root) for root in (bad, fixed)),
                'store standalone rules and candidates outside the snapshots')
        stored = opts.rule.parent / f'verify_{sha[:16]}.py'
        require(stored != opts.rule and (not stored.exists() or digest(stored) == sha),
                'archive path conflicts with the rule or another file')
        # Screen the independent copy under the same module name used for future replays.
        staged = dest / stored.name
        if cases != staged:
            with staged.open('xb') as stream:
                stream.write(cases.read_bytes())
            cases = staged
        spec.update(version=2, scope='cases_only')
    else:
        spec.update(version=1, native=opts.native or ['tests'], ignore=opts.ignore, doctest=opts.doctest_modules)
    spec['file'] = Path(os.path.relpath(stored, opts.rule.parent)).as_posix()
    report['scope'] = spec.get('scope', 'native_and_cases')
    if opts.mode == 'learn-git':
        spec['source'] = report['source']
    report['expect'] = opts.expect
    report['candidate_sha256'] = spec['sha256']
    base, candidates = {}, {}
    roots = {'bad': bad, 'fixed': fixed}
    if not opts.standalone:
        for name, root in roots.items():
            base[name], _ = run(opts, report, dest, name + '-native', root, spec)
        require(base['bad'].keys() == base['fixed'].keys(), 'native inventory differs between snapshots')
        require('failed' not in base['fixed'].values(), 'fixed version fails native tests')
        report['native_already_failing'] = summary(base['bad'])['failed']
        spec['required'] = sorted(base['fixed'])
    selected = None
    for round_id in (1, 2):
        for name, root in roots.items():
            native, extra = run(opts, report, dest, f'{name}-{round_id}', root, spec, cases, selected)
            require(native == base.get(name, {}), 'native results changed with candidates')
            expected = candidates.setdefault(name, extra)
            if selected:
                expected = {key: expected[key] for key in selected}
            require(extra == expected, 'unstable candidate results')
        if opts.standalone and round_id == 1:
            # The second round must work without the excluded tests.
            selected = screen(candidates, report)
    spec['selected'] = selected or screen(candidates, report)
    require(digest(opts.cases) == sha, 'candidate changed during screening')
    opts.rule.parent.mkdir(parents=True, exist_ok=True)
    if cases != stored:
        if not stored.exists():
            with stored.open('xb') as stream:
                stream.write(cases.read_bytes())
        require(digest(stored) == spec['sha256'], 'stored test differs')
    save(opts.rule, spec)
    report['rule_sha256'] = digest(opts.rule)
    return 'PASS'


def screen(candidates, report):
    before, after = candidates['bad'], candidates['fixed']
    require(before.keys() == after.keys(), 'candidate inventory changed')
    selected = sorted(k for k in before if before[k] == 'failed' and after[k] == 'passed')
    report.update(selected=selected, excluded={k: [before[k], after[k]] for k in before if k not in selected})
    require(selected, 'no repeatable failing-to-passing assertion')
    return selected


def read_rule(content):
    rule = json.loads(content, object_pairs_hook=unique_fields)
    require(isinstance(rule, dict) and type(rule.get('version')) is int and rule['version'] in (1, 2),
            'unsupported rule')
    require(isinstance(rule['expect'], str) and rule['expect'].strip(), 'invalid rule expectation')
    fields = ['selected']
    if rule['version'] == 2:
        require(rule.get('scope') == 'cases_only' and
                set(rule) <= {'version', 'scope', 'expect', 'file', 'sha256', 'selected', 'source'},
                'invalid standalone rule: cannot discard required project tests')
    else:
        require('scope' not in rule and isinstance(rule['doctest'], bool), 'invalid native rule')
        fields.extend(['required', 'native', 'ignore'])
    for field in fields:
        seq = rule[field]
        require(isinstance(seq, list) and (seq or field == 'ignore') and all(isinstance(k, str) and k.strip() for k in seq)
                and len(seq) == len(set(seq)), 'invalid rule ' + field)
    return rule


def check(opts, report, dest, *, inventory=False):
    content = opts.rule.read_bytes()
    rule = read_rule(content)
    report['scope'] = rule.get('scope', 'native_and_cases')
    cases = (opts.rule.parent / rule['file']).resolve()
    report.update(expect=rule['expect'], rule_sha256=hashlib.sha256(content).hexdigest(), selected=rule['selected'])
    require(report.get('spec', {}).get('rule_sha256', report['rule_sha256']) == report['rule_sha256'],
            'rule changed since discovery, review its tests and expectation')
    if 'source' in rule:
        report['source'] = rule['source']
    native, extra = run(opts, report, dest, 'check', opts.project, rule, cases, rule['selected'], inventory=inventory)
    missing = sorted(set(rule.get('required', [])) - native.keys())
    report['missing'] = missing
    if missing:
        added = sorted(native.keys() - set(rule['required']))
        hints = report['possible_renames'] = {}
        for old in missing:
            parent, _, title = old.rpartition('::')
            peers = [n.rpartition('::')[2] for n in added if n.rpartition('::')[0] == parent]
            options = get_close_matches(title, peers, n=2, cutoff=0.72)
            if options:
                hints[old] = [parent + '::' + name for name in options]
    if not inventory:
        require(not missing, f'{len(missing)} required native tests missing')
    require(digest(opts.rule) == report['rule_sha256'], 'rule changed while running')
    result = report['runs'][-1]
    if inventory:
        report['tests'] = [*native, *extra]
        report['failed'] = result['native']['failed'] + result['cases']['failed']
    incomplete = result['native']['incomplete'] + result['cases']['incomplete']
    if incomplete:
        report.update(incomplete=incomplete, reason='skipped, errored or unexecuted rule or native test')
    if 'failed' in native.values() or 'failed' in extra.values():
        return 'FAIL'
    return 'UNKNOWN' if missing or incomplete else 'PASS'


def group_rename_reviews(result, checks):
    """Present parameterized variants and overlapping checks together, without changing the report."""
    reviews = {}
    by_id = {}
    for item in checks:
        cwd = item['spec'].get('cwd', '.')
        for old, candidates in item.get('possible_renames', {}).items():
            parent, _, title = old.rpartition('::')
            function, _, parameter = title.partition('[')
            review = reviews.setdefault((cwd, parent, function), {
                'cwd': cwd, 'possible_renames': {}, 'checks': [],
                'next': 'developer: compare assertions, restore the old ID or review the rule and baseline',
            })
            by_id[cwd, old] = review
            matching = [name for name in candidates if parameter and name.endswith('[' + parameter)]
            options = review['possible_renames'].setdefault(old, [])
            options.extend(name for name in matching or candidates if name not in options)
    if not reviews:
        return
    result['rename_reviews'] = list(reviews.values())
    grouped, explained = set(), set()
    for item, shown in zip(checks, result['checks']):
        if shown['kind'] not in ('pytest', 'rule') or not shown.get('missing'):
            continue
        remaining = []
        for old in shown['missing']:
            review = by_id.get((item['spec'].get('cwd', '.'), old))
            if review:
                if item['id'] not in review['checks']:
                    review['checks'].append(item['id'])
                grouped.add(f"{item['id']}: {old}")
            else:
                remaining.append(old)
        shown.pop('possible_renames', None)
        if remaining:
            shown['missing'] = remaining
        else:
            del shown['missing']
            if shown.get('reason') == f"{len(item['missing'])} required tests missing":
                del shown['reason']
                if shown['status'] == 'UNKNOWN' and not item.get('gaps') and not item.get('incomplete'):
                    shown.pop('next', None)
                    explained.add(item['id'])
    if 'comparison' in result:
        delta = result['comparison'].copy()
        delta['missing'] = [entry for entry in delta['missing'] if entry not in grouped]
        delta['incomplete'] = [entry for entry in delta['incomplete'] if entry not in explained]
        result['comparison'] = delta


def main():
    opts = arguments()
    if opts.mode == 'feedback':
        try:
            print(json.dumps(feedback.manage(opts)))
            return 0
        except feedback.ERRORS as exc:
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            print(json.dumps({'status': 'UNKNOWN', 'reason': detail}))
            return 2
    session = feedback.start(opts.project) if opts.mode != 'discover' else None
    report = {'mode': opts.mode, 'at': datetime.now(timezone.utc).isoformat(), 'project': str(opts.project),
              'argv': sys.argv[1:], 'cwd': str(Path.cwd()), 'timeout': opts.timeout,
              'status': 'UNKNOWN', 'runs': [], 'cli': digest(Path(__file__)), 'runner': digest(RUNNER)}
    if opts.mode not in ('accept', 'discover'):
        report['rule'] = str(opts.rule)
    start = time.monotonic()
    dest = None
    try:
        parent = (opts.out or opts.project.parent / '.verification').resolve()
        parent.mkdir(parents=True, exist_ok=True)
        dest = Path(mkdtemp(prefix=opts.mode + '-', dir=parent))
        require(opts.timeout > 0, 'timeout must be positive')
        if opts.mode == 'discover':
            from .discovery import discover
            report['status'] = discover(opts, report, dest)
        elif opts.mode == 'accept':
            from .acceptance import accept
            report['status'] = accept(opts, report, dest)
        elif opts.mode == 'learn-git':
            report['history'] = digest(Path(__file__).with_name('history.py'))
            report['status'] = learn_git(opts, report, dest, learn)
        else:
            report['status'] = (learn if opts.mode == 'learn' else check)(opts, report, dest)
    except INPUT_ERRORS as exc:
        report['reason'] = str(exc)
    report['seconds'] = round(time.monotonic() - start, 3)
    path = dest / 'report.json' if dest else None
    if (dest and opts.mode == 'check' and not opts.out and report['status'] == 'PASS'
            and report.get('scope') == 'cases_only'):
        try:
            # Only our successful, freshly allocated check directory is disposable.
            if dest.resolve().parent != parent or not dest.name.startswith('check-'):
                raise OSError('unexpected evidence path')
            shutil.rmtree(dest)
            path = None
        except OSError as exc:
            report.update(status='UNKNOWN', reason=f'cannot clean temporary evidence: {exc}')
    if path:
        try:
            save(path, report)
        except OSError as exc:
            report.update(status='UNKNOWN', reason=str(exc))
            path = None
    feedback.record(session, report)
    fields = ('status', 'expect', 'selected', 'reason', 'native_already_failing', 'scope', 'possible_renames',
              'plan_sha256', 'comparison', 'unmapped', 'mapped_status', 'workflow_gaps', 'coverage',
              'environment', 'requirements')
    result = {key: report[key] for key in fields if key in report}
    if 'source' in report and opts.mode != 'accept':
        result['source'] = report['source']
    if opts.mode == 'check' and report['runs']:
        result.update({k: report['runs'][-1][k] for k in ('native', 'cases') if k in report['runs'][-1]})
    if opts.mode == 'discover' and 'detected' in report:
        result.update(plan=str(opts.plan), detected=[k['kind'] for k in report['detected']])
    if 'checks' in report:
        fields = ('id', 'scope', 'status', 'reason', 'failed', 'diagnostics', 'missing', 'incomplete', 'possible_renames',
                  'exit', 'next', 'unbound_failures', 'gaps', 'calls', 'incomplete_reason')
        result['checks'] = [dict({k: item[k] for k in fields if k in item and (item[k] or k in ('exit', 'calls'))},
                                 kind=item['spec'].get('kind'))
                            for item in report['checks']]
        group_rename_reviews(result, report['checks'])
    print(json.dumps(dict(result, evidence=str(path) if path else None), ensure_ascii=True))
    return CODES[report['status']]
