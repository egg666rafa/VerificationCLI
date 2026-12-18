"""Read-only observer loaded by the project's pytest. No VerifyCLI install needed."""
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest


def restore_environment():
    """Remove the observer's import path and plugin request before project code runs."""
    folder = Path(__file__).resolve().parent
    for key, separator, prefix in [('PYTEST_PLUGINS', ',', __name__), ('PYTHONPATH', os.pathsep, str(folder))]:
        extra, sep, original = os.environ[key].partition(separator)
        if extra != prefix:
            raise RuntimeError(f'unexpected pytest observer path in {key}')
        if sep:
            os.environ[key] = original
        else:
            del os.environ[key]
    if str(folder) in sys.path:
        sys.path.remove(str(folder))
    return folder


def pytest_configure(config):
    config.pluginmanager.register(ProjectCapture(config), 'verifycli-observer')


class ProjectCapture:
    def __init__(self, config):
        self.exceptions = {}
        self.phases = {}
        self.native = {}
        self.errors = []
        self.files = {}
        self.names = {}
        self.config = config
        self.config_sha256 = hashlib.sha256(config.inipath.read_bytes()).hexdigest() if config.inipath else None

    def pytest_collectreport(self, report):
        if report.failed or report.skipped:
            self.errors.append(f'{report.outcome} collection {report.nodeid}: {report.longreprtext[:500]}')

    def pytest_collection_finish(self, session):
        # Observe the final selection, including deselection by the project's plugins.
        cwd = self.config.invocation_params.dir
        root = self.config.rootpath
        for item in session.items:
            name = item.nodeid
            # A parent pyproject.toml can give nested projects a common root.
            # Keep the original ID, and translate only an exact file prefix.
            path = item.path
            file, sep, rest = name.partition('::')
            if (root != cwd and root in cwd.parents and cwd in path.parents
                    and file == path.relative_to(root).as_posix()):
                name = path.relative_to(cwd).as_posix() + sep + rest
                self.names[item.nodeid] = name
            if not name or name in self.native:
                self.errors.append('ambiguous test ID ' + name)
            self.native[name] = 'not_run'
            self.files[name] = str(item.path.resolve())

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        yield
        if call.excinfo:
            exc = call.excinfo.value
            self.exceptions[item.nodeid, call.when] = (type(exc).__name__, isinstance(exc, (ImportError, OSError)))

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report):
        name, stage = self.names.get(report.nodeid, report.nodeid), report.when
        if name not in self.native:
            self.errors.append('untracked test ' + name)
            self.native[name] = 'not_run'
        phase = {'when': stage, 'outcome': report.outcome}
        self.phases.setdefault(name, []).append(phase)
        exception, environment = self.exceptions.pop((report.nodeid, stage), (None, False))
        if exception:
            phase['exception'] = exception
        if report.longrepr:
            phase['detail'] = report.longreprtext
            crash = getattr(report.longrepr, 'reprcrash', None)
            if crash:
                phase['message'] = crash.message
        if hasattr(report, 'wasxfail'):
            phase['xfail'] = str(report.wasxfail)
        if report.failed:
            # A test call rejected by pytest is evidence even when the exception
            # isn't AssertionError. Setup, cleanup and missing resources are gaps.
            status = 'failed' if stage == 'call' and not environment else 'error'
            phase['status'] = status
            # Keep explicit failures even if a later test hangs or exits abruptly.
            with (DEST / 'pytest-failures.jsonl').open('a', encoding='utf8') as stream:
                print(json.dumps({'test': name, 'nodeid': report.nodeid, **phase}), file=stream)
        elif report.skipped or hasattr(report, 'wasxfail'):
            status = 'skipped'
        elif report.passed and stage == 'call':
            status = 'passed'
        else:
            return
        if self.native[name] != 'failed':
            self.native[name] = status

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        yield
        config = self.config
        incomplete = []
        for name, status in self.native.items():
            phases = self.phases.get(name, [])
            stages = [event['when'] for event in phases]
            if (status not in ('passed', 'failed') or stages != ['setup', 'call', 'teardown'] or
                    any(e['when'] != 'call' and e['outcome'] != 'passed' for e in phases)):
                incomplete.append(name)
        data = {
            'native': self.native, 'phases': self.phases, 'files': self.files, 'errors': self.errors,
            'nodeids': {local: original for original, local in self.names.items()},
            'incomplete': incomplete, 'calls': sum(e['when'] == 'call' for p in self.phases.values() for e in p),
            'exit': int(session.exitstatus), 'args': list(config.invocation_params.args),
            'rootdir': str(config.rootpath), 'config': str(config.inipath) if config.inipath else None,
            'config_sha256': self.config_sha256, 'cwd': str(config.invocation_params.dir),
            'doctest_modules': config.getoption('doctestmodules', default=False),
            'warnings_as_errors': 'error' in (config.getoption('pythonwarnings', default=None) or []),
            'pytest': pytest.__version__, 'python': sys.version.split()[0], 'executable': sys.executable,
            'plugins': sorted(name for name, p in config.pluginmanager.list_name_plugin()
                              if p is not None and not name.isdecimal()),
            'addopts_sha256': hashlib.sha256(json.dumps(config.getini('addopts')).encode()).hexdigest(),
        }
        with (DEST / 'pytest.json').open('x', encoding='utf8') as stream:
            json.dump(data, stream, indent=2)


# Loaded only in the target interpreter via PYTEST_PLUGINS.
if __name__ == '_verifycli_observer':
    DEST = restore_environment()
