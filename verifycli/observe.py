"""Read-only pytest observer. Load explicitly with -p verifycli.observe."""
import time

import pytest

from . import feedback


def pytest_sessionstart(session):
    config = session.config
    manager = config.pluginmanager
    if (config.option.collectonly or hasattr(config, 'workerinput') or
            manager.hasplugin('verifycli-observer') or manager.hasplugin('_verifycli_observer') or
            any(getattr(type(plugin), 'verifycli_replay', False) for plugin in manager.get_plugins())):
        return
    consent = feedback.start(config.invocation_params.dir.resolve())
    if consent:
        manager.register(Observation(consent))


class Observation:
    def __init__(self, consent):
        self.consent = consent
        self.started = time.monotonic()
        self.outcomes = {}
        self.incomplete = set()

    def pytest_runtest_logreport(self, report):
        name = report.nodeid
        if report.skipped or hasattr(report, 'wasxfail') or (report.when != 'call' and not report.passed):
            self.incomplete.add(name)
        elif report.when == 'call':
            self.outcomes[name] = report.failed or self.outcomes.get(name, False)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        yield
        for name in self.incomplete:
            if not self.outcomes.get(name):
                self.outcomes.pop(name, None)
        failed = any(self.outcomes.values())
        passed = self.outcomes and session.exitstatus == 0
        feedback.record(self.consent, {
            'mode': 'pytest', 'outcomes': self.outcomes, 'seconds': time.monotonic() - self.started,
            'status': 'FAIL' if failed else 'PASS' if passed else 'UNKNOWN',
        })
