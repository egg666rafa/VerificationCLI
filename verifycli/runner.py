"""Controlled candidate screening and replay. Project pytest uses pytest_capture."""
import json
import sys
from pathlib import Path

import pytest


class Capture:
    verifycli_replay = True

    def __init__(self, candidate, selected, changed):
        self.candidate = candidate
        self.selected = selected
        self.changed = changed
        self.items = {}
        self.results = {'native': {}, 'cases': {}}
        self.assertions = set()
        self.phases = {}
        self.incomplete = {'native': [], 'cases': []}
        self.errors = []

    def pytest_collectreport(self, report):
        if report.skipped:
            self.errors.append('skipped collection ' + report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        keep, dropped = [], []
        for item in items:
            external = item.path.resolve() == self.candidate
            group = 'cases' if external else 'native'
            key = item.nodeid.partition('::')[2] if external else item.nodeid
            if external and ((self.selected is not None and key not in self.selected) or
                             (self.changed is not None and key.partition('[')[0] not in self.changed)):
                dropped.append(item)
                continue
            if not key or key in self.results[group] or item.nodeid in self.items:
                self.errors.append('ambiguous test ID ' + item.nodeid)
            self.results[group][key] = 'not_run'
            self.items[item.nodeid] = group, key
            keep.append(item)
        items[:] = keep
        if dropped:
            config.hook.pytest_deselected(items=dropped)

    def pytest_runtest_makereport(self, item, call):
        if call.when == 'call' and call.excinfo and call.excinfo.errisinstance(AssertionError):
            self.assertions.add(item.nodeid)

    def pytest_runtest_logreport(self, report):
        if report.nodeid not in self.items:
            self.errors.append('untracked test ' + report.nodeid)
            return
        group, key = self.items[report.nodeid]
        phase = {'when': report.when, 'outcome': report.outcome}
        if report.failed:
            phase['detail'] = report.longreprtext
        self.phases.setdefault(report.nodeid, []).append(phase)
        if report.skipped or hasattr(report, 'wasxfail'):
            status = 'skipped'
        elif report.failed:
            status = 'failed' if report.when == 'call' and report.nodeid in self.assertions else 'error'
        elif report.when == 'call' and report.passed:
            status = 'passed'
        else:
            return
        if status in ('error', 'skipped') and key not in self.incomplete[group]:
            self.incomplete[group].append(key)
        if self.results[group][key] != 'failed':
            self.results[group][key] = status


def main():
    request = json.load(sys.stdin)
    root = Path.cwd().resolve()
    sys.path[:0] = [str(root / 'src'), str(root)]
    candidate = Path(request['cases']) if request['cases'] else None
    capture = Capture(candidate, request['selected'], request.get('changed'))
    args = ['--rootdir', str(root), '-o', 'addopts=', '-p', 'no:cacheprovider',
            '-q', '--tb=short', '--color=no', *request['args']]
    if candidate:
        args.append(str(candidate))
    code = pytest.main(args, plugins=[capture])
    result = dict(capture.results, errors=capture.errors, phases=capture.phases, incomplete=capture.incomplete,
                  calls=sum(e['when'] == 'call' for p in capture.phases.values() for e in p), pytest=pytest.__version__,
                  python=sys.version.split()[0], args=args, exit=int(code))
    with open(request['output'], 'x', encoding='utf8') as file:
        json.dump(result, file, ensure_ascii=False)
    return code


if __name__ == '__main__':
    sys.exit(main())
