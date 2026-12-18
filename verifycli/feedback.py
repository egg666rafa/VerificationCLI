"""Opt-in, user-local observations. The only shareable output is a fixed set of counts."""
import hashlib
import json
import os
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

ERRORS = (ImportError, OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, OverflowError)


def add_commands(sub):
    cmd = sub.add_parser('feedback', help='manage local observations for one project (off by default)')
    actions = cmd.add_subparsers(dest='action', required=True)
    for action, help_text in (
        ('status', 'show consent, retention and number of local events'),
        ('enable', 'allow local recording for this user and project only'),
        ('disable', 'revoke recording, keeping unexpired data'),
        ('purge', 'remove observations and revoke recording'),
        ('events', 'list local runs and review labels'),
        ('mark', 'label a blocked run after review, without changing its verdict'),
        ('summary', 'compute local counts on demand'),
        ('preview', 'preview the exact aggregate and its SHA-256'),
        ('export', 'save the reviewed counts to a new local file, no upload'),
    ):
        child = actions.add_parser(action, help=help_text)
        child.add_argument('project', type=Path)
        if action == 'enable':
            child.add_argument('--days', type=int, help='retention in days (1-365, initially 30)')
        elif action == 'mark':
            child.add_argument('--run', type=int, required=True)
            child.add_argument('--as', dest='label', choices=('reviewed', 'false-block', 'clear'), required=True)
        elif action == 'export':
            child.add_argument('--out', required=True, type=Path)
            child.add_argument('--confirm', required=True, metavar='SHA256', help='digest from feedback preview')


def local(path):
    if str(path).startswith(('\\\\', '//')):
        raise ValueError('use a local path')
    resolved = path.resolve()
    if resolved.as_posix().startswith('//') or path.is_symlink():
        raise ValueError('use a local path without file links')
    return resolved


def database(project):
    base = Path(os.environ.get('VERIFYCLI_STATE_DIR') or os.environ.get('LOCALAPPDATA')
                or Path.home() / '.local' / 'state')
    if not base.is_absolute():
        raise ValueError('use an absolute, private state directory')
    folder = local(base / 'verifycli')
    if folder.is_relative_to(project):
        raise ValueError('choose a private VERIFYCLI_STATE_DIR outside the project')
    key = hashlib.sha256(os.fsencode(os.path.normcase(project))).hexdigest()
    path = folder / (key + '.sqlite3')
    if path.is_symlink():
        raise ValueError('unexpected feedback file link')
    return path


@contextmanager
def connect(path, *, create=False, write=False):
    import sqlite3
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mode=rw cannot recreate a database after consent is removed.
    uri = path.as_uri() + ('?mode=rwc' if create else '?mode=rw')
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('PRAGMA secure_delete=ON')
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('BEGIN IMMEDIATE')
            if create:
                initialize(db)
            yield db
    except sqlite3.Error as exc:
        raise OSError('feedback storage unavailable') from exc


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS prefs (id INTEGER PRIMARY KEY, consent BLOB, salt BLOB, days INTEGER)')
    db.execute('''CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, mode TEXT, status TEXT, ms INTEGER,
        reason TEXT, label TEXT, rules TEXT)''')
    db.execute('''CREATE TABLE IF NOT EXISTS samples (
        run INTEGER REFERENCES events(id) ON DELETE CASCADE, token TEXT, failed INTEGER,
        PRIMARY KEY(run,token))''')
    db.execute('INSERT OR IGNORE INTO prefs VALUES (1,NULL,randomblob(32),30)')


def prune(db):
    db.execute('DELETE FROM events WHERE at <= ? - 86400 * (SELECT days FROM prefs)', (int(time.time()),))


def start(project):
    """Capture consent before tests. Never create storage during an ordinary run."""
    try:
        path = database(project)
        if path.is_file():
            with connect(path) as db:
                row = db.execute('SELECT consent FROM prefs').fetchone()
                if row and row[0]:
                    return path, row[0]
    except ERRORS as exc:
        warn(exc)


def warn(exc):
    # A storage failure must not change the actual exit code or leak project data.
    print(f'verifycli: feedback unavailable ({type(exc).__name__})', file=sys.stderr)


def observations(report):
    """Only actual test outcomes. Screening errors and missing IDs never imply a pass."""
    if report['mode'] == 'pytest':
        for name, failed in report['outcomes'].items():
            yield ('pytest', name), failed
    if report['mode'] not in ('check', 'accept'):
        return
    for item in report.get('checks', [report]):
        if item['status'] not in ('PASS', 'FAIL'):
            continue
        spec = item.get('spec', {})
        if spec.get('kind') == 'pytest':
            for name in item.get('tests', ()):
                if name in item['failed'] or (not item.get('gaps') and name not in item.get('incomplete', ())):
                    yield ('native', spec.get('cwd', '.'), name), name in item['failed']
        elif item.get('rule_sha256') and item['runs']:
            cases = item['runs'][-1].get('cases')
            if cases:
                for name in item['selected']:
                    if name not in cases['incomplete']:
                        yield ('case', spec.get('cwd', '.'), item['rule_sha256'], name), name in cases['failed']


def category(report):
    if report['status'] == 'UNKNOWN':
        changed = any('baseline_source' in e for b in report.get('coverage', {}).get('behaviors', ())
                      for e in b['evidence'])
        if changed or any(item.get('missing') for item in report.get('checks', [report])):
            return 'evidence_review'
        return 'incomplete'
    return 'failed' if report['status'] == 'FAIL' else 'passed'


def record(session, report):
    if not session:
        return
    path, consent = session
    try:
        with connect(path, write=True) as db:
            row = db.execute('SELECT salt FROM prefs WHERE consent=?', (consent,)).fetchone()
            if not row:
                return  # Revoked or re-enabled during the run.
            prune(db)

            def token(value):
                data = json.dumps(value).encode()
                return hashlib.blake2b(data, key=row['salt'], digest_size=16).hexdigest()

            rules = {token(item['rule']): token(item['rule_sha256'])
                     for item in report.get('checks', [report]) if item.get('rule_sha256') and item.get('rule')}
            run = db.execute('INSERT INTO events (at,mode,status,ms,reason,rules) VALUES (?,?,?,?,?,?)',
                             (int(time.time()), report['mode'], report['status'], round(report['seconds'] * 1000),
                              category(report), json.dumps(rules))).lastrowid
            # Only failures and their actual recoveries need an opaque test identifier.
            pending = {r[0] for r in db.execute('''SELECT token FROM samples WHERE failed=1 AND
                        (token,run) IN (SELECT token,max(run) FROM samples GROUP BY token)''')}
            changes = {}
            for identity, failed in observations(report):
                if failed or pending:
                    key = token(identity)
                    if failed or key in pending:
                        changes[key] = failed or changes.get(key, False)
            db.executemany('INSERT INTO samples VALUES (?,?,?)',
                           ((run, key, int(failed)) for key, failed in changes.items()))
    except ERRORS as exc:
        warn(exc)


def aggregate(events, samples):
    previous, rules = {}, {}
    repeated = recovered = recurred = changed = 0
    for key, failed in samples:
        if key in previous:
            repeated += failed and previous[key]
            recovered += not failed and previous[key]
            recurred += failed and not previous[key]
        previous[key] = failed
    for row in events:
        versions = json.loads(row['rules'])
        changed += sum(k in rules and rules[k] != v for k, v in versions.items())
        rules.update(versions)
    return {
        'runs': len(events), 'machine_ms': sum(int(e['ms']) for e in events),
        'failures': sum(e['status'] == 'FAIL' for e in events),
        'unknown': sum(e['status'] == 'UNKNOWN' for e in events),
        'review_candidates': sum(e['reason'] == 'evidence_review' for e in events),
        'reviews': sum(e['label'] is not None for e in events),
        'false_blocks': sum(e['label'] == 'false-block' for e in events),
        'screening_runs': sum(e['mode'] in ('learn', 'learn-git') for e in events),
        'rule_changes': changed, 'repeat_failures': repeated, 'recoveries': recovered,
        'recurrence_candidates': recurred,
    }


def manage(opts):
    path, action = database(opts.project), opts.action
    create = action == 'enable'
    if create:
        if not opts.project.is_dir():
            raise ValueError('project directory missing')
        if opts.days is not None and not 1 <= opts.days <= 365:
            raise ValueError('retention must be 1 to 365 days')
    if not create and not path.exists():
        if action in ('status', 'purge', 'disable'):
            return {'enabled': False, 'days': None, 'runs': 0}
        if action == 'events':
            return {'events': []}
        if action == 'summary':
            return aggregate([], [])
        raise ValueError('no local observations for this project')
    with connect(path, create=create, write=True) as db:
        prune(db)
        if create:
            db.execute('UPDATE prefs SET consent=randomblob(16), days=coalesce(?,days)', (opts.days,))
            prune(db)
        elif action == 'disable':
            db.execute('UPDATE prefs SET consent=NULL')
        elif action == 'purge':
            db.execute('DELETE FROM events')
            db.execute('DELETE FROM prefs')
        elif action == 'mark':
            value = None if opts.label == 'clear' else opts.label
            changed = db.execute("UPDATE events SET label=? WHERE id=? AND status IN ('FAIL','UNKNOWN')",
                                 (value, opts.run))
            if not changed.rowcount:
                raise ValueError('choose an unexpired blocked run from feedback events')
            return {'run': opts.run, 'label': value}
        if action in ('enable', 'disable', 'purge', 'status'):
            row = db.execute('SELECT consent,days FROM prefs').fetchone()
            return {'enabled': bool(row and row[0]), 'days': row and row[1],
                    'runs': db.execute('SELECT count(*) FROM events').fetchone()[0]}
        events = db.execute('SELECT * FROM events ORDER BY id').fetchall()
        if action == 'events':
            fields = ('id', 'at', 'mode', 'status', 'ms', 'reason', 'label')
            return {'events': [{k: row[k] for k in fields} for row in events]}
        stats = aggregate(events, db.execute('SELECT token,failed FROM samples ORDER BY run'))
        if action == 'summary':
            return stats
        data = (json.dumps(stats, sort_keys=True, indent=2) + '\n').encode()
        digest = hashlib.sha256(data).hexdigest()
        if action == 'preview':
            return {'aggregate': stats, 'sha256': digest}
        if action != 'export' or opts.confirm != digest:
            raise ValueError('review the current feedback preview and confirm its SHA-256')
        with local(opts.out).open('xb') as stream:
            stream.write(data)
        return {'exported': True, 'sha256': digest}
