"""Draft checks from explicit project configuration without running project code."""
import hashlib
import json
import os
import platform
import re
from pathlib import Path

from .cli import read_rule, require, save, unique_fields

NPM = {
    'vitest run': 'vitest', 'playwright test': 'playwright',
    'vite build': 'vite', 'tsc -b && vite build': 'vite',
    'tsc -b': 'typescript', 'tsc -b --pretty false': 'typescript', 'tsc --noEmit': 'typescript',
    'eslint . --max-warnings 0': 'eslint', 'eslint .': 'eslint',
    'prettier --check src tests': 'prettier', 'prettier --check .': 'prettier',
}


def directory(root, name):
    require(isinstance(name, str) and name and not Path(name).anchor and '${{' not in name,
            'expected a relative working directory')
    target = (root / name).resolve()
    require(target.is_relative_to(root) and target.is_dir(), f'invalid working directory: {name}')
    return target


def manifest(root):
    raw = (root / 'package.json').read_bytes()
    data = json.loads(raw, object_pairs_hook=unique_fields)
    require(isinstance(data, dict) and isinstance(data.get('scripts'), dict), 'package scripts missing')
    return data['scripts'], hashlib.sha256(raw).hexdigest()


def pytest_paths(root):
    config = root / 'pyproject.toml'
    other_configs = ('pytest.toml', '.pytest.toml', 'pytest.ini', '.pytest.ini')
    if config.is_file() and not any((root / p).exists() for p in other_configs):
        try:
            import tomllib
        except ImportError:
            try:
                import tomli as tomllib
            except ImportError as exc:
                raise ValueError('install verifycli-local[workflow] for TOML on Python 3.10') from exc
        data = tomllib.loads(config.read_text(encoding='utf8'))
        tools = data.get('tool', {})
        require(isinstance(tools, dict), 'invalid pyproject tool settings')
        pytest = tools.get('pytest', {})
        if isinstance(pytest, dict) and set(pytest) == {'ini_options'} and isinstance(pytest['ini_options'], dict):
            return pytest['ini_options'].get('testpaths')
    return None


def pytest_target(root):
    # Keep reviewed plan shapes stable. Execution uses the original arguments
    # recorded separately by generate, even if testpaths happens to be ["tests"].
    if pytest_paths(root) == ['tests']:
        return {'kind': 'pytest', 'paths': ['tests']}
    return {'kind': 'pytest', 'default_paths': True}


def translate(root, script):
    command = re.sub(r'^(?:\.venv/bin/|python(?:3)? -m )', '', script)
    if command == 'pytest':
        return pytest_target(root)
    if command == 'pytest tests':
        return {'kind': 'pytest', 'paths': ['tests']}
    if command == 'ruff check .':
        return {'kind': 'ruff', 'paths': ['.']}
    if command == 'ruff format --check .':
        return {'kind': 'ruff-format'}
    match = re.fullmatch(r'mypy ([\w./-]+)', command)
    if match and not match[1].startswith('-'):
        return {'kind': 'mypy', 'paths': [match[1]]}
    match = re.fullmatch(r'npm (?:run ([\w:.-]+)|(test))', script)
    if not match or not (root / 'package.json').is_file():
        return None
    scripts, sha = manifest(root)
    key = match[1] or match[2]
    kind = NPM.get(scripts.get(key))
    if kind:
        return {'kind': kind, 'script': key, 'package_sha256': sha}
    return None


def local_pytest(root):
    config = (root / 'pyproject.toml').resolve()
    require(config.is_relative_to(root), 'pytest configuration outside project')
    paths = pytest_paths(root)
    require(isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() for p in paths),
            'no workflow or explicit pytest testpaths in pyproject.toml, supply a reviewed checks plan')
    for path in paths:
        directory(root, path)
    source = {'config': 'pyproject.toml', 'sha256': hashlib.sha256(config.read_bytes()).hexdigest(),
              'setup': [], 'unmapped': []}
    return {'source': source, 'checks': [{'id': 'pytest', 'kind': 'pytest', 'paths': paths}]}


def generate(root, workflow=None, *, report=None):
    gaps = []
    if report is not None:
        report['workflow_gaps'] = gaps
        report['environment'] = {'local_os': platform.system()}

    def gap(label, reason, action):
        source['unmapped'].append(label)
        gaps.append({'id': label, 'reason': reason, 'next': action})

    folder = (root / '.github/workflows').resolve()
    require(folder.is_relative_to(root), 'workflow folder outside project')
    if workflow is None:
        found = [p for p in folder.glob('*') if p.suffix in ('.yml', '.yaml')]
        if not found:
            if report is not None:
                report['pytest_commands'] = {'pytest': 'python -m pytest'}
            return local_pytest(root)
        require(len(found) == 1, 'choose one workflow with --workflow .github/workflows/ci.yml')
        path = found[0].resolve()
    else:
        path = (root / workflow).resolve()
    require(path.parent == folder and path.is_file(), 'expected a local GitHub Actions workflow')
    raw = path.read_bytes()
    try:
        import yaml
    except ImportError as exc:
        raise ValueError('install verifycli-local[workflow] to read GitHub Actions YAML') from exc

    class WorkflowLoader(yaml.BaseLoader):
        def construct_mapping(self, node, deep=False):
            return unique_fields(self.construct_pairs(node, deep=deep))

    try:
        doc = yaml.load(raw, Loader=WorkflowLoader)
    except yaml.YAMLError as exc:
        raise ValueError('invalid workflow YAML') from exc
    require(isinstance(doc, dict) and isinstance(doc.get('jobs'), dict), 'workflow jobs missing')
    source = {'workflow': path.relative_to(root).as_posix(), 'sha256': hashlib.sha256(raw).hexdigest(),
              'setup': [], 'unmapped': []}
    checks = []
    for name, job in doc['jobs'].items():
        require(isinstance(job, dict), 'invalid workflow job')
        runner = job.get('runs-on')
        if report is not None and isinstance(runner, str) and re.fullmatch(r'(ubuntu|macos|windows)-[\w.-]+', runner):
            environment = report['environment']
            environment.setdefault('workflow_runners', {})[name] = runner
            expected_os = {'ubuntu': 'Linux', 'macos': 'Darwin', 'windows': 'Windows'}[runner.partition('-')[0]]
            if expected_os != environment['local_os']:
                environment.setdefault('different_os', []).append(name)
        blocked = [k for k in ('if', 'strategy', 'uses', 'container', 'services', 'env') if k in job]
        if not job.get('steps') or blocked:
            gap(name, 'unsupported job options: ' + ', '.join(blocked) if blocked else 'no steps',
                'check the original CI job and all configured variants')
            continue
        default = '.'
        for level in (doc, job):
            defaults = level.get('defaults', {})
            require(isinstance(defaults, dict) and isinstance(defaults.get('run', {}), dict), 'invalid defaults')
            default = defaults.get('run', {}).get('working-directory', default)
        for index, step in enumerate(job['steps'], 1):
            require(isinstance(step, dict), 'invalid workflow step')
            label = f'{name}/{index}'
            require(isinstance(step.get('uses', ''), str) and isinstance(step.get('run', ''), str), 'invalid step')
            action = step.get('uses', '').partition('@')[0]
            command = step.get('run', '').strip()
            if action and command:
                raise ValueError('workflow step cannot combine uses and run: ' + label)
            if action in ('actions/checkout', 'actions/setup-node', 'actions/setup-python', 'actions/upload-artifact'):
                source['setup'].append(label)
                continue
            if command in ('npm ci', 'npx playwright install --with-deps chromium') or re.fullmatch(
                    r'python -m venv [\w./-]+|[\w./-]+ -m pip install --require-hashes -r [\w./-]+', command):
                source['setup'].append(label)
                continue
            cwd = step.get('working-directory', default)
            require(isinstance(cwd, str), 'invalid working directory')
            if (any(key in step for key in ('if', 'continue-on-error', 'env', 'shell')) or '${{' in cwd
                    or 'env' in doc or not command or '${{' in command or '\n' in command):
                gap(label, 'unsupported action' if action else 'conditional, dynamic or customized step',
                    'verify this step under its original CI conditions')
                continue
            target = directory(root, cwd)
            spec = translate(target, command)
            if spec:
                checks.append({'id': label, 'cwd': target.relative_to(root).as_posix(), **spec})
                if report is not None and spec['kind'] == 'pytest':
                    report.setdefault('pytest_commands', {})[label] = command
            else:
                # Do not reproduce arbitrary workflow commands or inline values in reports.
                reason = 'unsupported command'
                if command.startswith(('npm audit ', '.venv/bin/pip-audit ')):
                    reason = 'dependency audit'
                elif re.match(r'^(?:\.venv/bin/)?python(?:3)? \S+\.py(?: |$)', command):
                    reason = 'project Python script'
                elif command.startswith('npm '):
                    reason = 'unrecognized npm script'
                gap(label, reason, 'review the step in ' + source['workflow'] +
                    ' and verify it separately in ' + target.relative_to(root).as_posix())
    return {'source': source, 'checks': checks}


def discover(opts, report, dest):
    require(not opts.plan.exists(), 'plan exists, choose a new filename')
    plan = generate(opts.project, opts.workflow, report=report)
    report.update(plan=str(opts.plan), source=plan['source'], detected=plan['checks'])
    require(plan['checks'], 'no supported checks found')
    requirements = unique_fields((key.strip(), {}) for key in opts.require)
    require('' not in requirements, 'empty behavior')
    for path in opts.rule:
        raw = path.read_bytes()
        rule = read_rule(raw)
        title, selected = rule['expect'], rule['selected']
        label = 'rule/' + path.stem
        require(not any(s['id'] == label for s in plan['checks']), 'duplicate check ID: ' + label)
        plan['checks'].append({'kind': 'rule', 'id': label,
                               'rule': Path(os.path.relpath(path.resolve(), opts.plan.parent)).as_posix(),
                               'rule_sha256': hashlib.sha256(raw).hexdigest()})
        requirements.setdefault(title.strip(), {})[label] = selected
    if requirements:
        plan['requirements'] = report['requirements'] = requirements
    opts.plan.parent.mkdir(parents=True, exist_ok=True)
    save(opts.plan, plan)
    report['plan_sha256'] = hashlib.sha256(opts.plan.read_bytes()).hexdigest()
    return 'DRAFT'
