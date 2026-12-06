"""Controller-owned, verified snapshots of paused or failed single-worker runs.

Restores use the same install path and pinned harness on a fresh VM. They keep
the SQLite tool ledger, Git history, dirty outputs and session counters intact.
"""
from __future__ import annotations

import base64
import copy
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tarfile
import tempfile

from .runtime import dump


MAX_COMPRESSED = 256 * 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024 * 1024
ID = re.compile(r"^[a-f0-9]{12}$")
INPUTS = {'source.tar.gz', 'source-manifest.json', 'request.json', 'worker-config.toml',
          'adapter.json', 'workload.json', 'target-workload.json'}
FAILED_SNAPSHOT_STATES = frozenset({'failed', 'blocked', 'interrupted', 'checks_failed', 'writer_failed',
    'acceptance_stale', 'implementation_review_incomplete', 'implementation_review_rejected',
    'performance_failed', 'final_performance_confirmation_failed', 'cumulative_repair_limit',
    'cumulative_repair_stalled', 'search_exhausted', 'ranked_search_exhausted'})
SNAPSHOT_STATES = FAILED_SNAPSHOT_STATES | {'paused'}


def _digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for part in iter(lambda: f.read(1024 * 1024), b''):
            h.update(part)
    return h.hexdigest()


def reconstruct_ledger(database, transcript, run_id, *, transcript_sha256, stopped_state):
    """Extend a canonical backup from its complete, independently hashed mirror.

    This is controller recovery, never permission to replay an uncertain tool.
    Every existing event and completed call must agree before committing.
    """
    if stopped_state not in SNAPSHOT_STATES or _digest(transcript) != transcript_sha256:
        raise ValueError('reconstruction requires a verified stopped-run transcript')
    with closing(sqlite3.connect(database)) as db, db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('canonical ledger backup failed integrity check')
        if db.execute("SELECT 1 FROM calls WHERE run_id=? AND state='pending'", (run_id,)).fetchone():
            raise ValueError('canonical backup has pending tool mutations')
        existing = {seq: (kind, json.loads(payload), at) for seq, kind, payload, at in db.execute(
            'SELECT seq,kind,payload,at FROM events WHERE run_id=?', (run_id,))}
        if not existing:
            raise ValueError('canonical run backup is missing')
        seen, calls, results = set(), {}, {}
        latest, last_state, added = -1, None, 0
        with Path(transcript).open() as source:
            for line in source:
                event = json.loads(line)
                seq, kind, payload, at = (event[key] for key in ('seq', 'kind', 'payload', 'at'))
                if type(seq) is not int or seq <= latest:
                    raise ValueError('transcript events are missing or reordered')
                latest = seq
                if seq in existing:
                    if existing[seq] != (kind, payload, at):
                        raise ValueError('transcript contradicts the canonical backup')
                    seen.add(seq)
                else:
                    if seq <= max(existing):
                        raise ValueError('transcript rewrites canonical history')
                    db.execute('INSERT INTO events(seq,run_id,kind,payload,at) VALUES(?,?,?,?,?)',
                        (seq, run_id, kind, json.dumps(payload, sort_keys=True), at))
                    added += 1
                if kind == 'state':
                    last_state = payload['state']
                if kind == 'message' and payload.get('message', {}).get('role') == 'assistant':
                    for block in payload['message'].get('content', []):
                        if isinstance(block, dict) and block.get('type') == 'tool_use':
                            key = (payload['session'], block['id'])
                            call = (block['name'], block.get('input'))
                            if key in calls and calls[key] != call:
                                raise ValueError('transcript reuses a tool ID with changed inputs')
                            calls[key] = call
                if kind == 'tool_result':
                    key = (payload['session'], payload['id'])
                    value = (payload['name'], payload['receipt'])
                    if key in results and results[key] != value:
                        raise ValueError('transcript changes a completed tool receipt')
                    results[key] = value
        if seen != existing.keys() or last_state != stopped_state or calls.keys() != results.keys():
            raise ValueError('transcript is incomplete or has pending tool mutations')
        restored = 0
        for (session, tool_id), (name, arguments) in calls.items():
            if results[session, tool_id][0] != name:
                raise ValueError('tool receipt does not match its invocation')
            encoded, receipt = json.dumps(arguments, sort_keys=True), json.dumps(results[session, tool_id][1], sort_keys=True)
            prior = db.execute('SELECT name,input,state,result FROM calls WHERE run_id=? AND session=? AND tool_id=?',
                               (run_id, session, tool_id)).fetchone()
            if prior and prior != (name, encoded, 'done', receipt):
                raise ValueError('transcript contradicts a canonical tool receipt')
            if not prior:
                db.execute('INSERT INTO calls VALUES(?,?,?,?,?,?,?)',
                    (run_id, session, tool_id, name, encoded, 'done', receipt))
                restored += 1
        db.execute('UPDATE runs SET state=? WHERE id=?', (stopped_state, run_id))
    return {'transcript_sha256': transcript_sha256, 'events_added': added,
            'calls_restored': restored, 'last_sequence': latest, 'state': stopped_state}


def _allowed(name, record):
    path = PurePosixPath(name)
    return (not path.is_absolute() and '..' not in path.parts and
            (name in {'inputs/' + n for n in INPUTS} or name == 'runs/state.sqlite3' or
             name.startswith('runs/projects/' + record['project_id'] + '/') or
             name.startswith('runs/' + record['run_id'] + '/')))


def _safe_link(name, target, record):
    root = Path(record['root'])
    destination = Path(os.path.normpath(str(root / name.parent / target)))
    project = root / 'runs/projects' / record['project_id']
    return (destination.is_relative_to(project) or
            destination.is_relative_to(root / '.venv') or
            destination.is_relative_to(root / '.toolchain') or
            (destination.parent == Path('/usr/bin') and destination.name in {'python3', 'python3.12'}))


def capture(job, *, root):
    """Retain a durably stopped cumulative workspace without reopening its outcome."""
    job, root = Path(job), Path(root).resolve()
    if any(p.is_symlink() for p in (root / 'runs', root / 'runs/projects', root / 'runs/state.sqlite3')):
        raise ValueError('recovery workspace cannot use symlinked execution roots')
    if not (root / 'runs/state.sqlite3').is_file():
        raise ValueError('recovery ledger is missing')
    prepared = json.loads((job / 'remote-job.json').read_text())
    project_id, run_id = prepared['project_id'], prepared['run_id']
    if not ID.fullmatch(run_id) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', project_id):
        raise ValueError('invalid recovery identity')
    snapshot_state = prepared.get('state')
    if prepared.get('workflow') != 'cumulative-v1' or snapshot_state not in SNAPSHOT_STATES:
        raise ValueError('only paused or failed cumulative runs can be snapshotted')
    source = json.loads((job / 'source-manifest.json').read_text())
    record = {'schema_version': 1, 'origin_job_id': job.name, 'run_id': run_id,
              'project_id': project_id, 'root': str(root), 'prepared': prepared,
              'source_bundle_sha256': source['bundle_sha256'], 'files': {}}
    if snapshot_state != 'paused':
        record.update(schema_version=2, snapshot_state=snapshot_state)
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        database = directory / 'state.sqlite3'
        with closing(sqlite3.connect(root / 'runs/state.sqlite3')) as src, closing(sqlite3.connect(database)) as dst:
            state = src.execute('SELECT state FROM runs WHERE id=?', (run_id,)).fetchone()
            if not state or state[0] != snapshot_state:
                raise ValueError('recovery requires matching stopped SQLite and controller states')
            if src.execute("SELECT 1 FROM calls WHERE run_id=? AND state='pending'", (run_id,)).fetchone():
                raise ValueError('pending tool mutations require inspection before recovery')
            src.backup(dst)
        archive = directory / 'workspace.tar.gz'
        total = 0
        with tarfile.open(archive, 'w:gz', dereference=False) as tar:
            paths = [(database, 'runs/state.sqlite3')]
            paths.extend((job / name, 'inputs/' + name) for name in sorted(INPUTS)
                         if (job / name).is_file() and not (job / name).is_symlink())
            for subtree in (root / 'runs/projects' / project_id, root / 'runs' / run_id):
                if subtree.is_symlink() or not subtree.is_dir():
                    raise ValueError('recovery workspace is missing or unsafe')
                for current, dirs, files in os.walk(subtree, followlinks=False):
                    current = Path(current)
                    # Cargo build outputs and bytecode can be rebuilt offline.
                    relative = current.relative_to(subtree).parts
                    owned_runs = (relative[:1] == ('runs',) or
                                  relative[:1] == ('.tasks',) and len(relative) > 2 and relative[2] == 'runs')
                    dirs[:] = [d for d in dirs if d != '__pycache__' and not
                        (owned_runs and not (current / d).is_symlink() and
                         (current / d / '.rustc_info.json').is_file())]
                    for name in [*files, *[d for d in dirs if (current / d).is_symlink()]]:
                        path = current / name
                        paths.append((path, path.relative_to(root).as_posix()))
            for path, name in sorted(paths, key=lambda item: item[1]):
                info = tar.gettarinfo(str(path), arcname=name)
                if info.islnk():
                    # uv may hard-link wheel files between installed sites.
                    # Store each as an ordinary file; never restore hard links.
                    info.type, info.linkname, info.size = tarfile.REGTYPE, '', path.stat().st_size
                if info.issym():
                    if not _safe_link(PurePosixPath(name), info.linkname, record):
                        raise ValueError('recovery symlink escapes the runtime')
                    record['files'][name] = {'link': info.linkname}
                    tar.addfile(info)
                elif info.isfile():
                    total += info.size
                    if total > MAX_EXPANDED:
                        raise ValueError('recovery snapshot exceeds the expanded size limit')
                    record['files'][name] = {'bytes': info.size, 'sha256': _digest(path), 'mode': info.mode & 0o777}
                    with path.open('rb') as f:
                        tar.addfile(info, f)
                else:
                    raise ValueError('recovery snapshot contains a special file')
        if archive.stat().st_size > MAX_COMPRESSED:
            raise ValueError('recovery snapshot exceeds the compressed size limit')
        record['payload_sha256'] = _digest(archive)
        record['payload_base64'] = base64.b64encode(archive.read_bytes()).decode('ascii')
    dump(job / 'recovery.json', record)
    return job / 'recovery.json'


def validate(path, *, source_digest=None):
    try:
        return _validate(path, source_digest=source_digest)
    except (KeyError, TypeError, tarfile.TarError, EOFError) as error:
        raise ValueError('invalid recovery archive: ' + type(error).__name__) from None


def _validate(path, *, source_digest=None):
    """Verify every member before provisioning or writing any recovered files."""
    path = Path(path)
    if path.is_symlink() or path.stat().st_size > MAX_COMPRESSED * 4 // 3 + 32 * 1024 * 1024:
        raise ValueError('unsafe or oversized recovery snapshot')
    record = json.loads(path.read_text())
    if (record.get('schema_version') not in {1, 2} or not ID.fullmatch(record.get('run_id', '')) or
            not ID.fullmatch(record.get('origin_job_id', '')) or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', record.get('project_id', '')) or
            not Path(record.get('root', '')).is_absolute()):
        raise ValueError('invalid recovery manifest')
    if source_digest is not None and record['source_bundle_sha256'] != source_digest:
        raise ValueError('recovery snapshot belongs to a different harness bundle')
    prepared = record['prepared']
    snapshot_state = 'paused' if record['schema_version'] == 1 else record.get('snapshot_state')
    if (prepared.get('run_id') != record['run_id'] or prepared.get('project_id') != record['project_id'] or
            snapshot_state not in SNAPSHOT_STATES or prepared.get('state') != snapshot_state or
            prepared.get('workflow') != 'cumulative-v1'):
        raise ValueError('recovery manifest does not describe a stopped run')
    payload = base64.b64decode(record['payload_base64'], validate=True)
    if len(payload) > MAX_COMPRESSED or hashlib.sha256(payload).hexdigest() != record['payload_sha256']:
        raise ValueError('recovery payload integrity check failed')
    with tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz') as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        required = {'runs/state.sqlite3', 'inputs/source.tar.gz', 'inputs/source-manifest.json',
                    'inputs/request.json', 'runs/projects/' + record['project_id'] + '/project.json'}
        if (len(names) > 200000 or len(names) != len(set(names)) or set(names) != set(record['files']) or
                not required.issubset(names)):
            raise ValueError('recovery members do not match their manifest')
        links = {m.name for m in members if m.issym()}
        if sum(m.size for m in members) > MAX_EXPANDED:
            raise ValueError('recovery expanded size limit exceeded')
        for member in members:
            if (not _allowed(member.name, record) or any(str(p) in links for p in PurePosixPath(member.name).parents)):
                raise ValueError('unsafe recovery member path')
            expected = record['files'][member.name]
            if member.issym():
                if expected != {'link': member.linkname} or not _safe_link(PurePosixPath(member.name), member.linkname, record):
                    raise ValueError('unsafe recovery symlink')
            elif member.isfile():
                if member.size != expected.get('bytes'):
                    raise ValueError('recovery member length mismatch')
                if 'mode' in expected and member.mode & 0o777 != expected['mode']:
                    raise ValueError('recovery member permissions mismatch')
                h = hashlib.sha256()
                with tar.extractfile(member) as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b''):
                        h.update(chunk)
                if h.hexdigest() != expected.get('sha256'):
                    raise ValueError('recovery member hash mismatch')
            else:
                raise ValueError('unsafe recovery member type')
    return record


def stage_inputs(record, job):
    """Stage only pinned controller inputs, never a worker workspace locally."""
    job = Path(job)
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(record['payload_base64'])), mode='r:gz') as tar:
        for name in sorted(INPUTS):
            member_name = 'inputs/' + name
            if member_name in record['files']:
                member = tar.getmember(member_name)
                if not member.isfile():
                    raise ValueError('recovery controller inputs must be regular files')
                with (job / name).open('xb') as f:
                    shutil.copyfileobj(tar.extractfile(member), f)
                (job / name).chmod(0o600)
    source = job / 'source.tar.gz'
    if not source.is_file() or _digest(source) != record['source_bundle_sha256']:
        raise ValueError('recovery requires the exact pinned harness source bundle')
    manifest = json.loads((job / 'source-manifest.json').read_text())
    if manifest['bundle_sha256'] != record['source_bundle_sha256']:
        raise ValueError('recovery source manifest mismatch')


def _archived_runtime(record):
    prefix = 'runs/projects/' + record['project_id'] + '/.tasks/project-worker-' + record['run_id']
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(record['payload_base64'])), mode='r:gz') as tar:
        identity = json.load(tar.extractfile(prefix + '/runs/bundle/run-provenance.json'))
        binding = json.load(tar.extractfile(prefix + '/runs/controller/cumulative-state.json'))['binding']
    return identity, binding


def _extended_configuration(identity, attempts):
    previous = identity['effective_config']['cumulative']['repair_attempts']
    if type(attempts) is not int or not previous < attempts <= previous + 3:
        raise ValueError('explicit continuation may add only one to three non-review repair attempts')
    config = copy.deepcopy(identity['effective_config'])
    config['cumulative']['repair_attempts'] = attempts
    return config


def repair_configuration(record, text, attempts=None):
    """Pin a bounded per-run extension without changing defaults or other policy."""
    if record['prepared'].get('worker_config_hash'):
        raise ValueError('repair extension requires the default pinned worker configuration')
    identity, _ = _archived_runtime(record)
    expected = identity['effective_config'] if attempts is None else _extended_configuration(identity, attempts)
    section = re.search(r'(?ms)^\[cumulative\]\s*\n(.*?)(?=^\[|\Z)', text)
    if not section:
        raise ValueError('pinned source requires a cumulative configuration section')
    updated, count = re.subn(r'(?m)^repair_attempts\s*=\s*\d+\s*$',
                            'repair_attempts = ' + str(expected['cumulative']['repair_attempts']), section.group(0))
    if count != 1:
        raise ValueError('pinned source requires one cumulative repair_attempts setting')
    text = text[:section.start()] + updated + text[section.end():]
    from .config import load_config
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'config.toml'
        path.write_text(text)
        actual = load_config(path)
    if actual != expected:
        raise ValueError('repair extension cannot change models, session caps, timing, review limits or other frozen policy')
    return text


def _continuation_contract(record, source, continuation):
    """Bind an explicit harness upgrade to the old frozen runtime and new code."""
    if (not isinstance(continuation, dict) or not isinstance(continuation.get('reason'), str) or
            not continuation['reason'].strip() or len(continuation['reason']) > 2000 or
            continuation.get('parent_bundle_sha256') != record['source_bundle_sha256'] or
            continuation.get('bundle_sha256') != source['bundle_sha256']):
        raise ValueError('invalid diagnosed controller continuation')
    identity, binding = _archived_runtime(record)
    digest = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    if digest(identity) != binding['runtime_identity']:
        raise ValueError('previous runtime provenance does not match frozen identity')
    files = {p.name: _digest(p) for p in sorted(Path(__file__).parent.glob('*.py'))}
    if any(source['files'].get('harness/' + name) != value for name, value in files.items()):
        raise ValueError('installed continuation harness differs from the pinned bundle')
    from .project_checks import _benchmark_runner_hash
    upgraded = {**identity, 'harness_files': files}
    attempts = continuation.get('repair_attempts')
    if attempts is not None:
        upgraded['effective_config'] = _extended_configuration(identity, attempts)
    checkpoint = continuation.get('candidate_checkpoint')
    if checkpoint is not None and not re.fullmatch(r'[a-f0-9]{40}', checkpoint):
        raise ValueError('continuation checkpoint must be a full commit ID')
    edits = continuation.get('candidate_edits')
    if edits is not None:
        if checkpoint:
            raise ValueError('choose a saved checkpoint or explicit candidate edits, not both')
        edits = validate_candidate_edits(record, edits)
    return {'reason': continuation['reason'], 'parent_bundle_sha256': record['source_bundle_sha256'],
        'bundle_sha256': source['bundle_sha256'], 'previous_runtime_identity': binding['runtime_identity'],
        'runtime_identity': digest(upgraded), 'previous_benchmark_runner_hash': binding['benchmark_runner_hash'],
        'benchmark_runner_hash': _benchmark_runner_hash(),
        **({'repair_budget_update': {'previous': identity['effective_config']['cumulative']['repair_attempts'],
                                    'effective': attempts, 'spent_attempts_preserved': True}}
           if attempts is not None else {}),
        **({'candidate_checkpoint': checkpoint} if checkpoint else {}),
        **({'candidate_edits': edits} if edits is not None else {})}


def _restore_selected_checkpoint(task_root, checkpoint):
    """Reapply only granted saved outputs; all acceptance evidence stays invalid."""
    from .git import Git
    from .project_writer import _restore_candidate_outputs
    state_path = Path(task_root) / 'runs/controller/cumulative-state.json'
    state = json.loads(state_path.read_text())
    git = Git(Path(task_root))
    if state.get('inflight') or not git.clean() or git.head() != state['applied_head']:
        raise ValueError('checkpoint continuation requires a clean stopped controller checkpoint')
    git._run('merge-base', '--is-ancestor', checkpoint, 'HEAD')
    outputs = sorted({path for packet in state['packets'] for path in packet['outputs']})
    changed = set(git._run('diff', '--name-only', 'HEAD', checkpoint).splitlines())
    if changed - set(outputs):
        raise ValueError('saved checkpoint changes files outside the granted candidate outputs')
    previous = git.head()
    _restore_candidate_outputs(git, checkpoint, outputs,
                              message='Restore saved candidate for diagnosed continuation')
    receipt = {'source_checkpoint': checkpoint, 'previous_checkpoint': previous,
               'checkpoint': git.head(), 'restored_paths': sorted(changed)}
    state.setdefault('controller_checkpoint_restores', []).append(receipt)
    state['applied_head'] = git.head()
    for key in ('diagnostic', 'verification', 'approved', 'counts'):
        state.pop(key, None)
    dump(state_path, state)
    return receipt


def validate_candidate_edits(record, edits):
    """Attest explicit controller repairs against the archived edit grants."""
    if (not isinstance(edits, dict) or set(edits) != {'schema_version', 'files', 'regression_witnesses'}
            or edits['schema_version'] != 1 or not isinstance(edits['files'], list) or not edits['files']
            or not isinstance(edits['regression_witnesses'], list) or len(edits['regression_witnesses']) > 32):
        raise ValueError('invalid controller candidate edits schema')
    identity, _ = _archived_runtime(record)
    prefix = 'runs/projects/' + record['project_id'] + '/.tasks/project-worker-' + record['run_id']
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(record['payload_base64'])), mode='r:gz') as tar:
        state = json.load(tar.extractfile(prefix + '/runs/controller/cumulative-state.json'))
        allowed = {path for packet in state['packets'] for path in packet['outputs']}
        seen = set()
        for row in edits['files']:
            if not isinstance(row, dict) or set(row) != {'path', 'before_sha256', 'content'}:
                raise ValueError('candidate edit requires path, before_sha256 and content')
            path = row['path']
            if (not isinstance(path, str) or path not in allowed or path in seen or not path.startswith('candidate/')
                    or PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts):
                raise ValueError('candidate edit is outside archived grants or duplicates a path')
            seen.add(path)
            member = tar.getmember(prefix + '/' + path)
            if not member.isfile() or hashlib.sha256(tar.extractfile(member).read()).hexdigest() != row['before_sha256']:
                raise ValueError('candidate edit does not match the archived source')
            content = row['content']
            if not isinstance(content, str) or len(content.encode('utf-8')) > identity['effective_config']['limits']['file_bytes']:
                raise ValueError('candidate edit exceeds the archived file limit')
            if hashlib.sha256(content.encode()).hexdigest() == row['before_sha256']:
                raise ValueError('candidate edit must change its granted source')
    from .review_witness_runner import _validate
    for source in edits['regression_witnesses']:
        if not isinstance(source, str) or len(source.encode()) > 16000:
            raise ValueError('invalid controller regression witness')
        _validate(source)
    return copy.deepcopy(edits)


def _restore_candidate_edits(task_root, edits):
    from .git import Git
    task_root = Path(task_root)
    state_path = task_root / 'runs/controller/cumulative-state.json'
    state = json.loads(state_path.read_text())
    git = Git(task_root)
    if state.get('inflight') or not git.clean() or git.head() != state['applied_head']:
        raise ValueError('controller candidate edits require a clean stopped checkpoint')
    # Check every input before writing any output.
    for row in edits['files']:
        path = task_root / row['path']
        if path.is_symlink() or not path.resolve().is_relative_to(task_root.resolve()) or _digest(path) != row['before_sha256']:
            raise ValueError('controller candidate edit input changed')
    previous = git.head()
    for row in edits['files']:
        (task_root / row['path']).write_text(row['content'])
        git.checkpoint(row['path'], 'Apply explicit diagnosed controller repair')
    receipt = {'previous_checkpoint': previous, 'checkpoint': git.head(),
        'paths': [row['path'] for row in edits['files']],
        'edits_sha256': hashlib.sha256(json.dumps(edits, sort_keys=True).encode()).hexdigest()}
    state.setdefault('controller_candidate_repairs', []).append(receipt)
    state['applied_head'] = git.head()
    state['controller_regression_witnesses'] = sorted(set(state.get('controller_regression_witnesses', [])) |
                                                    set(edits['regression_witnesses']))
    for key in ('diagnostic', 'verification', 'approved', 'counts', 'active_review',
                'last_review', 'review_inspection_handoff', 'recovered_review_allowance'):
        state.pop(key, None)
    dump(state_path, state)
    return receipt


def restore(path, job, *, root, continuation=None):
    """Install an exact snapshot only into an empty execution workspace."""
    root, job = Path(root).resolve(), Path(job)
    if (root / 'runs').is_symlink() or (root / 'runs/projects').is_symlink():
        raise ValueError('recovery destination cannot use symlinked execution roots')
    source = json.loads((job / 'source-manifest.json').read_text())
    record = validate(path, source_digest=None if continuation else source['bundle_sha256'])
    migration = _continuation_contract(record, source, continuation) if continuation else None
    if record['prepared']['state'] != 'paused' and not migration:
        raise ValueError('failed snapshot retained; a diagnosed controller continuation is required before resume')
    if record['root'] != str(root):
        raise ValueError('recovery requires the original runtime install path')
    destinations = [root / 'runs/state.sqlite3', root / 'runs/projects' / record['project_id'],
                    root / 'runs' / record['run_id']]
    if any(p.exists() or p.is_symlink() for p in destinations):
        raise ValueError('recovery refuses to overwrite an existing execution workspace')
    root.joinpath('runs').mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root / 'runs') as staging:
        staging = Path(staging)
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(record['payload_base64'])), mode='r:gz') as tar:
            members = tar.getmembers()
            for member in members:
                if not member.isfile() or member.name.startswith('inputs/'):
                    continue
                target = staging / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as f:
                    shutil.copyfileobj(tar.extractfile(member), f)
                target.chmod(member.mode & 0o777 & ~0o022)
            for member in members:
                if member.issym():
                    target = staging / member.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.symlink_to(member.linkname)
        with closing(sqlite3.connect('file:' + str(staging / 'runs/state.sqlite3') + '?mode=ro', uri=True)) as db:
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('recovered SQLite integrity check failed')
            if db.execute('SELECT state FROM runs WHERE id=?', (record['run_id'],)).fetchone() != (record['prepared']['state'],):
                raise ValueError('recovered run does not match its archived outcome')
            if db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='project_result' AND json_extract(payload,'$.accepted_commit') IS NOT NULL", (record['run_id'],)).fetchone():
                raise ValueError('accepted work cannot be reopened by a continuation')
            if db.execute("SELECT 1 FROM calls WHERE run_id=? AND state='pending'", (record['run_id'],)).fetchone():
                raise ValueError('recovered workspace has pending tool mutations')
        for destination in destinations:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.parent.is_symlink():
                raise ValueError('unsafe recovery destination')
        for destination in destinations:
            (staging / destination.relative_to(root)).rename(destination)
    from .store import Store
    from .project_profiling import _discovery_measurement_host
    state_path = root / 'runs/projects' / record['project_id'] / '.tasks' / ('project-worker-' + record['run_id']) / 'runs/controller/cumulative-state.json'
    previous = json.loads(state_path.read_text())['binding']['measurement_host'] if state_path.is_file() else None
    checkpoint_restore = (_restore_selected_checkpoint(state_path.parents[2], migration['candidate_checkpoint'])
                          if migration and migration.get('candidate_checkpoint') else None)
    candidate_repair = (_restore_candidate_edits(state_path.parents[2], migration['candidate_edits'])
                        if migration and migration.get('candidate_edits') else None)
    store = Store(root / 'runs')
    try:
        store.event(record['run_id'], 'machine_recovery', {
            'source_job_id': record['origin_job_id'], 'job_id': job.name,
            'payload_sha256': record['payload_sha256'], 'previous_host': previous,
            'new_host': _discovery_measurement_host(), **({'migration': migration} if migration else {})})
        if record.get('reconstruction'):
            store.event(record['run_id'], 'ledger_reconstruction', record['reconstruction'])
        if migration:
            # Preserve the old terminal event. An explicit new event reopens
            # only the saved controller state, never a fresh writer search.
            store.event(record['run_id'], 'controller_continuation', {
                **migration, 'previous_state': record['prepared']['state'],
                'source_job_id': record['origin_job_id'], 'job_id': job.name})
            if checkpoint_restore:
                store.event(record['run_id'], 'controller_checkpoint_restore', checkpoint_restore)
            if candidate_repair:
                store.event(record['run_id'], 'controller_candidate_repair', candidate_repair)
            events = store.budget_events(record['run_id'])
            settled = {e['payload'].get('reservation') for e in events if e['kind'] in {'usage', 'abandoned_request'}}
            for event in events:
                if event['kind'] == 'reservation' and event['payload']['id'] not in settled:
                    store.abandon_request(record['run_id'], event['payload']['id'],
                        'worker stopped before a response; retain uncertain billing on diagnosed continuation')
            store.event(record['run_id'], 'project_result', {'state': 'paused',
                'reason': 'diagnosed controller continuation: ' + migration['reason']})
            store.state(record['run_id'], 'paused')
        store.event(record['run_id'], 'project_phase', {'phase': 'recovery_preflight',
            'source_job_id': record['origin_job_id'], 'job_id': job.name})
    finally:
        store.close()
    prepared = {**record['prepared'], 'recovery_parent_job_id': record['origin_job_id']}
    if migration:
        prepared.update(state='paused', continuation=migration)
        for key in ('finished_at', 'exit_code', 'controller_error', 'failure_reason', 'last_phase'):
            prepared.pop(key, None)
    dump(job / 'prepare-result.json', prepared)
    dump(job / 'remote-job.json', prepared)
    return prepared


def rebind_measurements(state, binding, task_root, recoveries, messages=()):
    """Invalidate old-machine evidence without discarding session/history limits."""
    changes = {key for key in state['binding'].keys() | binding.keys()
               if state['binding'].get(key) != binding.get(key)}
    recovery = recoveries[-1]['payload'] if recoveries else None
    digest = recovery.get('payload_sha256') if recovery else None
    migration = recovery.get('migration') if recovery else None
    allowed = {'measurement_host', 'recovery_generation'}
    if migration:
        for key in ('runtime_identity', 'benchmark_runner_hash'):
            if (state['binding'].get(key) != migration.get('previous_' + key) or
                    binding.get(key) != migration.get(key)):
                # After a completed rebind the old identity is intentionally
                # gone; the same generation is an idempotent restart.
                if not (state.get('recovery_digest') == digest and state['binding'].get(key) == binding.get(key) == migration.get(key)):
                    raise ValueError('continuation harness binding mismatch')
        allowed |= {'runtime_identity', 'benchmark_runner_hash'}
    if changes - allowed:
        raise ValueError('cumulative workflow inputs changed after freeze')
    if not recovery or state.get('recovery_digest') == digest:
        if changes:
            raise ValueError('cumulative measurement host changed without verified recovery')
        return False
    if (state['binding']['measurement_host'] != recovery.get('previous_host') or
            binding['measurement_host'] != recovery.get('new_host')):
        raise ValueError('recovery measurement host binding mismatch')
    if 'recovery_generation' in binding and binding['recovery_generation'] != digest:
        raise ValueError('recovery generation binding mismatch')
    task_root = Path(task_root)
    history = task_root / 'runs/bundle/previous-machines' / digest
    history.mkdir(parents=True, exist_ok=True)
    if not (history / 'cumulative-state.json').exists():
        dump(history / 'cumulative-state.json', state)
    for name in ('packet-diagnostics', 'broad-diagnostic', 'final-pairs'):
        source = task_root / 'runs/sandbox' / name
        if source.exists():
            source.rename(history / name)
    for source in (task_root / 'runs/bundle').glob('final-confirmation-*.json'):
        source.rename(history / source.name)
    active_review = state.pop('active_review', None)
    last_review = state.get('last_review') or {}
    review_record = active_review or last_review
    # Older controllers removed active_review before distinguishing completed
    # from interrupted reviews. Recover the completed inspection from their
    # retained machine state only when the candidate checkpoint is unchanged.
    if migration and not review_record and state.get('applied_head'):
        candidates = []
        for saved in (task_root / 'runs/bundle/previous-machines').glob('*/cumulative-state.json'):
            prior = json.loads(saved.read_text())
            meta = prior.get('active_review') or prior.get('last_review') or {}
            if prior.get('applied_head') != state['applied_head'] or not meta.get('session'):
                continue
            ends = [event for event in messages if event.get('kind') == 'agent_end'
                and event['payload'].get('session') == meta['session']
                and event['payload'].get('outcome', {}).get('status') == 'submitted'
                and (event['payload']['outcome'].get('result') or {}).get('verdict') == 'inconclusive']
            if ends:
                candidates.append((ends[-1].get('seq', 0), meta))
        if candidates:
            review_record = max(candidates, key=lambda item: item[0])[1]
    review_session = review_record.get('session')
    completed = next((event['payload'].get('outcome', {}) for event in reversed(messages)
        if event.get('kind') == 'agent_end' and event['payload'].get('session') == review_session), {})
    if (migration and completed.get('status') == 'submitted' and
            (completed.get('result') or {}).get('verdict') == 'inconclusive'):
        from .agent import _review_recovery_summary
        from .project_checks import _candidate_output_fingerprint
        fingerprint = _candidate_output_fingerprint(task_root)
        recorded = review_record.get('candidate_source_fingerprint')
        if recorded is not None and recorded != fingerprint:
            raise ValueError('completed review source changed before recovery')
        events = [event for event in messages if event['payload'].get('session') == review_session]
        used = max((event['payload'].get('completed_turn', {}).get('turn', 0) for event in events), default=0)
        state['review_inspection_handoff'] = {'previous_session': review_session, 'turns_spent': used,
            'candidate_source_fingerprint': fingerprint, 'approval': False,
            'notes': completed['result'], 'coverage_ledger': _review_recovery_summary(events)}
        # A completed inconclusive review is historical, not an interrupted
        # five-turn tail. The repaired controller schedules a new independent
        # review with the existing cap and preserves all earlier spend/events.
        state.pop('recovered_review_allowance', None)
    elif active_review:
        used = max((event['payload'].get('completed_turn', {}).get('turn', 0)
                    for event in messages if event['payload'].get('session') == active_review['session']), default=0)
        state['recovered_review_allowance'] = max(0, active_review['turn_limit'] - used)
    # Verification and independent approval are repeated on the replacement VM.
    for key in ('verification', 'approved', 'counts'):
        state.pop(key, None)
    state['binding'] = binding
    state['recovery_digest'] = digest
    return True
