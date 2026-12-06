import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile

import pytest

from harness import cloud, portlab_remote, recovery
from harness.budget import Budget
from harness.config import load_config
from harness.runtime import dump
from harness.store import Store

JOB = 'abcdef012345'
RUN = '123456abcdef'
CHILD = 'fedcba543210'


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def snapshot(tmp_path):
    root = tmp_path / 'runtime'
    project = root / 'runs/projects/demo-1'
    project.mkdir(parents=True)
    (project / 'project.json').write_text(json.dumps({'id': 'demo-1'}))
    git(project, 'init', '-b', 'main')
    git(project, 'config', 'user.name', 'PortLab')
    git(project, 'config', 'user.email', 'offline@example.invalid')
    git(project, 'add', 'project.json')
    git(project, 'commit', '-m', 'Pin source')
    task = project / '.tasks' / ('project-worker-' + RUN)
    task.parent.mkdir()
    git(project, 'worktree', 'add', '-b', 'port/project-worker-' + RUN, str(task))
    (task / 'output.py').write_text('checkpoint')
    git(task, 'add', 'output.py')
    git(task, 'commit', '-m', 'Controller checkpoint')
    head = git(task, 'rev-parse', 'HEAD')
    (task / 'output.py').write_text('dirty work after checkpoint')
    (task / 'runs/controller').mkdir(parents=True)
    identity = {'harness_files': {'old.py': 'old'}, 'effective_config': load_config(), 'environment_lock': 'lock'}
    (task / 'runs/bundle').mkdir()
    dump(task / 'runs/bundle/run-provenance.json', identity)
    dump(task / 'runs/controller/cumulative-state.json', {'binding': {'measurement_host': 'old',
        'runtime_identity': hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
        'benchmark_runner_hash': 'old-runner'}})
    with_store = Store(root / 'runs')
    with_store.create(RUN, {'project_id': 'demo-1', 'workflow': 'cumulative-v1'})
    with_store.event(RUN, 'reservation', {'session': 'writer', 'id': 'uncertain', 'cost': 1., 'tokens': 50})
    with_store.event(RUN, 'api_pause', {'session': 'writer', 'reservation': 'uncertain'})
    with_store.abandon_request(RUN, 'uncertain', 'client timeout before a response body')
    with_store.event(RUN, 'message', {'session': 'writer', 'completed_turn': {'turn': 11, 'idle_turns': 3, 'progress': []}})
    with_store.state(RUN, 'paused')
    with_store.close()
    job = tmp_path / 'jobs' / JOB
    job.mkdir(parents=True)
    (job / 'source.tar.gz').write_bytes(b'pinned harness bundle')
    digest = hashlib.sha256((job / 'source.tar.gz').read_bytes()).hexdigest()
    dump(job / 'source-manifest.json', {'bundle_sha256': digest})
    prepared = {'state': 'paused', 'workflow': 'cumulative-v1', 'run_id': RUN,
                'project_id': 'demo-1', 'worker_config_hash': None}
    dump(job / 'remote-job.json', prepared)
    dump(job / 'request.json', {'target': 'demo', 'workflow': 'cumulative-v1'})
    recovery.capture(job, root=root)
    return root, job, task, head


def test_restores_dirty_work_git_history_and_uncertain_budget_after_vm_loss(snapshot, monkeypatch):
    root, job, task, head = snapshot
    child = job.parent / CHILD
    child.mkdir()
    record = recovery.validate(job / 'recovery.json')
    recovery.stage_inputs(record, child)
    shutil.rmtree(root / 'runs')
    monkeypatch.setattr('harness.project_profiling._discovery_measurement_host', lambda: 'new')
    prepared = recovery.restore(job / 'recovery.json', child, root=root)
    assert prepared['run_id'] == RUN and prepared['recovery_parent_job_id'] == JOB
    assert (task / 'output.py').read_text() == 'dirty work after checkpoint'
    assert git(task, 'rev-parse', 'HEAD') == head
    assert 'Controller checkpoint' in git(task, 'log', '--format=%s')
    store = Store(root / 'runs')
    try:
        ledger = Budget.restore({}, store.budget_events(RUN))
        assert ledger.used_cost == 1. and ledger.used_tokens == 50
        assert store.session_events(RUN, 'writer')[-1]['payload']['completed_turn']['turn'] == 11
        event = store.events(RUN, 'machine_recovery')[-1]['payload']
        assert event['previous_host'] == 'old' and event['new_host'] == 'new'
    finally:
        store.close()
    with pytest.raises(ValueError, match='overwrite'):
        recovery.restore(job / 'recovery.json', child, root=root)


def test_recovery_rejects_corruption_before_writing(snapshot):
    root, job, _, _ = snapshot
    record = json.loads((job / 'recovery.json').read_text())
    record['payload_base64'] = base64.b64encode(b'corrupt').decode()
    dump(job / 'corrupt.json', record)
    with pytest.raises(ValueError, match='integrity'):
        recovery.validate(job / 'corrupt.json')
    with pytest.raises(ValueError, match='different harness'):
        recovery.validate(job / 'recovery.json', source_digest='0' * 64)


def test_snapshot_refuses_pending_mutations(snapshot):
    root, job, _, _ = snapshot
    store = Store(root / 'runs')
    store.begin_call(RUN, 'writer', 'pending', 'write_file', {'path': 'output.py'})
    store.close()
    with pytest.raises(ValueError, match='pending tool'):
        recovery.capture(job, root=root)


@pytest.mark.parametrize('state', ['writer_failed', 'cumulative_repair_limit', 'blocked'])
def test_failed_snapshot_keeps_paid_work_and_ledger_without_reopening_the_outcome(snapshot, state):
    root, job, task, head = snapshot
    prepared = json.loads((job / 'remote-job.json').read_text())
    prepared['state'] = state
    dump(job / 'remote-job.json', prepared)
    store = Store(root / 'runs')
    store.state(RUN, state)
    store.close()
    recovery.capture(job, root=root)
    record = recovery.validate(job / 'recovery.json')
    assert record['schema_version'] == 2 and record['snapshot_state'] == state
    assert record['prepared']['state'] == state
    assert (task / 'output.py').read_text() == 'dirty work after checkpoint'
    assert git(task, 'rev-parse', 'HEAD') == head
    assert 'runs/state.sqlite3' in record['files']
    # A failed outcome is never silently treated as a pause or a fresh search.
    child = job.parent / CHILD
    child.mkdir()
    recovery.stage_inputs(record, child)
    with pytest.raises(ValueError, match='diagnosed controller continuation'):
        recovery.restore(job / 'recovery.json', child, root=root)


def test_usage_accounting_survives_without_messages_or_tool_logs():
    events = [
        {'kind': 'reservation', 'payload': {'id': 'answered', 'tokens': 100, 'cost': .5}},
        {'kind': 'usage', 'payload': {'reservation': 'answered', 'tokens': 80, 'cost': .2}},
        {'kind': 'reservation', 'payload': {'id': 'unknown', 'tokens': 50, 'cost': .3}},
        {'kind': 'message', 'payload': {'content': 'not retained in billing summary'}},
    ]
    summary = portlab_remote._usage_summary(RUN, events)
    assert summary['estimated_settled_cost_usd'] == .2
    assert summary['estimated_total_including_unsettled_usd'] == .5
    assert summary['unsettled_reserved_cost_usd'] == .3 and summary['unsettled_requests'] == 1
    assert summary['tokens_including_unsettled'] == 130
    assert all(event['kind'] != 'message' for event in summary['ledger'])
    assert not portlab_remote._usage_summary(RUN, [], available=False)['available']


@pytest.fixture
def candidate_edits_snapshot(snapshot):
    root, job, task, _ = snapshot
    path = task / 'candidate/demo.py'
    path.parent.mkdir()
    path.write_text('original source\n')
    (task / '.gitignore').write_text('runs/\n')
    git(task, 'add', 'output.py', 'candidate/demo.py', '.gitignore')
    git(task, 'commit', '-m', 'Preserve original granted source')
    state_path = task / 'runs/controller/cumulative-state.json'
    state = json.loads(state_path.read_text())
    state.update(applied_head=git(task, 'rev-parse', 'HEAD'),
        packets=[{'outputs': ['candidate/demo.py']}], repair_count=5, review_repair_count=2, next_packet=6)
    dump(state_path, state)
    recovery.capture(job, root=root)
    record = recovery.validate(job / 'recovery.json')
    edits = {'schema_version': 1, 'files': [{'path': 'candidate/demo.py',
        'before_sha256': recovery._digest(path), 'content': 'corrected source\n'}],
        'regression_witnesses': ['def probe(package): return package.value\n']}
    return snapshot, record, edits


@pytest.mark.parametrize('invalid', ['path', 'hash', 'duplicate', 'unknown', 'witness', 'size'])
def test_controller_edits_reject_ungranted_or_changed_inputs(candidate_edits_snapshot, invalid):
    import copy
    _, record, original = candidate_edits_snapshot
    edits = copy.deepcopy(original)
    if invalid == 'path': edits['files'][0]['path'] = 'reference/demo.py'
    if invalid == 'hash': edits['files'][0]['before_sha256'] = '0' * 64
    if invalid == 'duplicate': edits['files'].append(edits['files'][0].copy())
    if invalid == 'unknown': edits['files'][0]['shell'] = 'not permitted'
    if invalid == 'witness': edits['regression_witnesses'] = ['import os\ndef probe(package): return 1']
    if invalid == 'size': edits['files'][0]['content'] = 'x' * 300000
    with pytest.raises((ValueError, SyntaxError)):
        recovery.validate_candidate_edits(record, edits)


def test_controller_edits_preserve_history_limits_and_require_fresh_verification(candidate_edits_snapshot):
    (root, job, task, _), record, edits = candidate_edits_snapshot
    validated = recovery.validate_candidate_edits(record, edits)
    previous = git(task, 'rev-parse', 'HEAD')
    result = recovery._restore_candidate_edits(task, validated)
    assert (task / 'candidate/demo.py').read_text() == 'corrected source\n'
    assert git(task, 'merge-base', previous, result['checkpoint']) == previous
    state = json.loads((task / 'runs/controller/cumulative-state.json').read_text())
    assert state['repair_count'] == 5 and state['review_repair_count'] == 2 and state['next_packet'] == 6
    assert state['applied_head'] == result['checkpoint']
    assert state['controller_regression_witnesses'] == edits['regression_witnesses']
    assert 'approved' not in state and 'verification' not in state
    # A duplicate attempt cannot overwrite the repaired source or add a commit.
    with pytest.raises(ValueError, match='input changed'):
        recovery._restore_candidate_edits(task, validated)
    assert git(task, 'rev-parse', 'HEAD') == result['checkpoint']


def test_controller_edits_are_attested_and_applied_by_full_restore(candidate_edits_snapshot, monkeypatch):
    (root, job, task, _), record, edits = candidate_edits_snapshot
    child = job.parent / CHILD
    child.mkdir()
    recovery.stage_inputs(record, child)
    source = {'bundle_sha256': 'new-bundle', 'files': {
        'harness/' + p.name: recovery._digest(p) for p in Path(recovery.__file__).parent.glob('*.py')}}
    dump(child / 'source-manifest.json', source)
    continuation = {'reason': 'repair public mutable cache', 'candidate_edits': edits,
        'parent_bundle_sha256': record['source_bundle_sha256'], 'bundle_sha256': 'new-bundle'}
    shutil.rmtree(root / 'runs')
    monkeypatch.setattr('harness.project_profiling._discovery_measurement_host', lambda: 'new')
    restored = recovery.restore(job / 'recovery.json', child, root=root, continuation=continuation)
    assert restored['state'] == 'paused'
    assert (task / 'candidate/demo.py').read_text() == 'corrected source\n'
    store = Store(root / 'runs')
    try:
        assert len(store.events(RUN, 'controller_candidate_repair')) == 1
        assert store.events(RUN, 'machine_recovery')[-1]['payload']['migration']['candidate_edits'] == edits
        assert Budget.restore({}, store.budget_events(RUN)).used_cost == 1.
    finally:
        store.close()


def test_explicit_repair_fork_preserves_accepted_child_and_is_idempotent(candidate_edits_snapshot, monkeypatch):
    (root, source_job, _, _), record, edits = candidate_edits_snapshot
    parent_job = cloud._job_root(JOB, root)
    (parent_job / 'collected').mkdir(parents=True)
    shutil.copyfile(source_job / 'recovery.json', parent_job / 'collected/recovery.json')
    parent = {'job_id': JOB, 'schema_version': 1, 'status': 'destroyed', 'workflow_status': 'paused',
        'workflow': 'cumulative-v1', 'controller_requested': True,
        'source_manifest': json.loads((source_job / 'source-manifest.json').read_text()),
        'target': 'demo', 'version': '1', 'region': 'tor1', 'size': 's-4vcpu-8gb', 'image': 'image',
        'recovery_child_job_id': CHILD}
    dump(parent_job / 'job.json', parent)
    accepted = {'schema_version': 1, 'job_id': CHILD, 'recovery_parent_job_id': JOB, 'status': 'destroyed',
                'workflow_status': 'accepted', 'continuation': {'reason': 'earlier retained evidence'}}
    dump(cloud._job_root(CHILD, root) / 'job.json', accepted)
    (root / 'harness').mkdir()
    (root / 'harness/config.toml').write_text(Path('harness/config.toml').read_text())
    def bundle(path, root, **kwargs):
        path.write_bytes(b'repaired harness')
        return {'bundle_sha256': recovery._digest(path), 'files': {}}
    new = 'eeeeeeeeeeee'
    monkeypatch.setattr(cloud, 'create_source_bundle', bundle)
    monkeypatch.setattr(cloud.secrets, 'token_hex', lambda _: new)
    monkeypatch.setattr(cloud, '_provision', lambda job, client, root, handoff: cloud.load_job(job.name, root))
    result = cloud.resume(JOB, live=True, client=object(), root=root, repair_reason='confirmed public update bug',
        candidate_edits=edits, fork_failed_checkpoint=True)
    assert result['job_id'] == new
    assert result['continuation']['candidate_edits'] == edits
    assert result['continuation']['forked_from_previous_child'] == CHILD
    assert cloud.load_job(CHILD, root) == accepted
    assert cloud.load_job(JOB, root)['recovery_child_job_ids'] == [CHILD, new]
    assert cloud.resume(JOB, live=True, client=object(), root=root, repair_reason='same repair retry',
        candidate_edits=edits, fork_failed_checkpoint=True)['job_id'] == new
    failed = cloud.load_job(new, root)
    failed.update(status='destroyed', workflow_status='failed')
    dump(cloud._job_root(new, root) / 'job.json', failed)
    retry = 'dddddddddddd'
    monkeypatch.setattr(cloud.secrets, 'token_hex', lambda _: retry)
    assert cloud.resume(JOB, live=True, client=object(), root=root, repair_reason='retry after preparation failure',
        candidate_edits=edits, fork_failed_checkpoint=True)['job_id'] == retry
    assert cloud.load_job(new, root) == failed
    assert cloud.load_job(JOB, root)['recovery_child_job_ids'] == [CHILD, new, retry]


def test_diagnosed_harness_continuation_keeps_failed_history_candidate_and_budget(snapshot, monkeypatch):
    root, job, task, head = snapshot
    prepared = json.loads((job / 'remote-job.json').read_text())
    prepared['state'] = 'interrupted'
    dump(job / 'remote-job.json', prepared)
    s = Store(root / 'runs')
    s.event(RUN, 'project_result', {'state': 'interrupted', 'reason': 'counter mismatch'})
    s.state(RUN, 'interrupted')
    s.close()
    recovery.capture(job, root=root)
    record = recovery.validate(job / 'recovery.json')
    child = job.parent / CHILD
    child.mkdir()
    recovery.stage_inputs(record, child)
    source = {'bundle_sha256': 'new-bundle', 'files': {
        'harness/' + p.name: recovery._digest(p) for p in Path(recovery.__file__).parent.glob('*.py')}}
    dump(child / 'source-manifest.json', source)
    continuation = {'reason': 'check counters before independent review',
        'parent_bundle_sha256': record['source_bundle_sha256'], 'bundle_sha256': 'new-bundle'}
    shutil.rmtree(root / 'runs')
    monkeypatch.setattr('harness.project_profiling._discovery_measurement_host', lambda: 'new')
    result = recovery.restore(job / 'recovery.json', child, root=root, continuation=continuation)
    assert result['state'] == 'paused'
    assert git(task, 'rev-parse', 'HEAD') == head
    assert (task / 'output.py').read_text() == 'dirty work after checkpoint'
    s = Store(root / 'runs')
    try:
        results = s.events(RUN, 'project_result')
        assert [e['payload']['state'] for e in results] == ['interrupted', 'paused']
        assert len(s.events(RUN, 'created')) == 1
        assert Budget.restore({}, s.budget_events(RUN)).used_cost == 1.
        migration = s.events(RUN, 'machine_recovery')[-1]['payload']['migration']
        assert migration['previous_runtime_identity'] != migration['runtime_identity']
        assert s.events(RUN, 'controller_continuation')[-1]['payload']['previous_state'] == 'interrupted'
        assert s.events(RUN, 'project_phase')[-1]['payload']['phase'] == 'recovery_preflight'
        assert s.session_events(RUN, 'writer')[-1]['payload']['completed_turn']['turn'] == 11
    finally:
        s.close()


def test_worker_cli_error_records_truthful_failure_and_remains_snapshottable(snapshot, monkeypatch):
    from harness import cli
    from harness.project_build import BuildBlocker
    root, job, _, _ = snapshot
    monkeypatch.setattr(portlab_remote, 'ROOT', root)
    monkeypatch.setattr(portlab_remote, '_job', lambda _: job)
    def main(argv, *, raise_errors=False):
        assert raise_errors
        s = Store(root / 'runs')
        s.event(RUN, 'project_phase', {'phase': 'discovery'})
        s.state(RUN, 'discovery')
        s.close()
        raise BuildBlocker('environment', 'hook-tools-unavailable', 'read-only runtime', 'prepare before worker')
    monkeypatch.setattr(cli, 'main', main)
    with pytest.raises(BuildBlocker, match='hook-tools-unavailable'):
        portlab_remote.execute(JOB, RUN, 'offline')
    s = Store(root / 'runs')
    try:
        assert s.run(RUN)['state'] == 'failed'
        assert 'hook-tools-unavailable' in s.events(RUN, 'run_failed')[-1]['payload']['reason']
    finally:
        s.close()
    assert json.loads((job / 'remote-job.json').read_text())['state'] == 'failed'
    assert 'hook-tools-unavailable' in (job / 'activity.log').read_text()
    recovery.capture(job, root=root)
    assert recovery.validate(job / 'recovery.json')['snapshot_state'] == 'failed'


def test_recovery_prepares_private_hook_tools_before_restoring_worker(snapshot, monkeypatch):
    root, job, _, _ = snapshot
    monkeypatch.setattr(portlab_remote, 'ROOT', root)
    monkeypatch.setattr(portlab_remote, '_job', lambda _: job)
    shutil.copyfile(job / 'recovery.json', job / 'recovery-input.json')
    path = job / 'recovery-input.json'
    dump(job / 'request.json', {'recovery_file': str(path), 'recovery_sha256': recovery._digest(path)})
    calls = []
    monkeypatch.setattr('harness.project_build.hook_python', lambda: calls.append('prepare hook tools'))
    def restore(*args, **kwargs):
        calls.append('restore worker')
        return {'state': 'paused'}
    monkeypatch.setattr(recovery, 'restore', restore)
    assert portlab_remote._prepare_job(JOB)['state'] == 'paused'
    assert calls == ['prepare hook tools', 'restore worker']


def test_selected_saved_checkpoint_is_restored_through_new_commits_without_resetting_limits(snapshot):
    _, _, task, _ = snapshot
    (task / '.gitignore').write_text('runs/\n')
    (task / 'output.py').write_text('validated counter fix')
    git(task, 'add', '.gitignore', 'output.py')
    git(task, 'commit', '-m', 'Saved validated fix')
    selected = git(task, 'rev-parse', 'HEAD')
    (task / 'output.py').write_text('restored old candidate')
    git(task, 'add', 'output.py')
    git(task, 'commit', '-m', 'Keep rejected attempt in history')
    before = git(task, 'rev-parse', 'HEAD')
    state_path = task / 'runs/controller/cumulative-state.json'
    state = {'binding': {}, 'applied_head': before, 'packets': [{'outputs': ['output.py']}],
        'repair_count': 2, 'next_packet': 6, 'diagnostic': {}, 'verification': {}, 'approved': {}}
    dump(state_path, state)
    receipt = recovery._restore_selected_checkpoint(task, selected)
    current = json.loads(state_path.read_text())
    assert (task / 'output.py').read_text() == 'validated counter fix'
    assert current['repair_count'] == 2 and current['next_packet'] == 6
    assert current['applied_head'] == receipt['checkpoint'] not in {selected, before}
    assert not {'diagnostic', 'verification', 'approved'} & current.keys()
    assert 'Keep rejected attempt in history' in git(task, 'log', '--format=%s')
    assert receipt['restored_paths'] == ['output.py']


def test_recovery_omits_compiler_caches_but_retains_receipts_and_sources(snapshot):
    root, job, task, _ = snapshot
    for name in ('target', 'wheel-target', 'discovery-calibration-target'):
        p = task / 'runs/sandbox' / name
        p.mkdir(parents=True)
        (p / '.rustc_info.json').write_text('{}')
        (p / 'large-object').write_bytes(b'rebuildable')
    (task / 'runs/bundle/final-samples.json').write_text('{}')
    recovery.capture(job, root=root)
    record = recovery.validate(job / 'recovery.json')
    assert not any('large-object' in n for n in record['files'])
    assert any(n.endswith('/final-samples.json') for n in record['files'])
    assert any(n.endswith('/output.py') for n in record['files'])


def test_recovery_preserves_and_verifies_executable_source_permissions(snapshot, monkeypatch):
    root, job, task, _ = snapshot
    (task / 'output.py').chmod(0o755)
    recovery.capture(job, root=root)
    record = recovery.validate(job / 'recovery.json')
    name = next(n for n in record['files'] if n.endswith('/output.py'))
    assert record['files'][name]['mode'] == 0o755
    child = job.parent / CHILD
    child.mkdir()
    recovery.stage_inputs(record, child)
    shutil.rmtree(root / 'runs')
    monkeypatch.setattr('harness.project_profiling._discovery_measurement_host', lambda: 'new')
    recovery.restore(job / 'recovery.json', child, root=root)
    assert (task / 'output.py').stat().st_mode & 0o777 == 0o755
    record['files'][name]['mode'] = 0o600
    dump(job / 'bad-permissions.json', record)
    with pytest.raises(ValueError, match='permissions mismatch'):
        recovery.validate(job / 'bad-permissions.json')


@pytest.mark.parametrize('attempts', [2, 0, -1, True, 6])
def test_repair_budget_extension_is_explicit_bounded_and_never_resets(snapshot, attempts):
    _, job, _, _ = snapshot
    record = recovery.validate(job / 'recovery.json')
    with pytest.raises(ValueError, match='one to three'):
        recovery.repair_configuration(record, Path('harness/config.toml').read_text(), attempts)


def test_repair_budget_extension_changes_only_the_attempt_allowance(snapshot, tmp_path):
    _, job, _, _ = snapshot
    record = recovery.validate(job / 'recovery.json')
    original = Path('harness/config.toml').read_text()
    text = recovery.repair_configuration(record, original, 3)
    path = tmp_path / 'extended.toml'
    path.write_text(text)
    config = load_config(path)
    expected = load_config()
    expected['cumulative']['repair_attempts'] = 3
    assert config == expected and load_config()['cumulative']['repair_attempts'] == 2
    with pytest.raises(ValueError, match='other frozen policy'):
        recovery.repair_configuration(record, original.replace('cumulative_writer_turns = 120',
                                                               'cumulative_writer_turns = 121'), 3)


def test_followup_continuation_preserves_an_already_extended_config(snapshot, monkeypatch, tmp_path):
    import copy
    _, job, _, _ = snapshot
    record = recovery.validate(job / 'recovery.json')
    identity, binding = recovery._archived_runtime(record)
    identity = copy.deepcopy(identity)
    identity['effective_config']['cumulative']['repair_attempts'] = 3
    monkeypatch.setattr(recovery, '_archived_runtime', lambda _record: (identity, binding))
    text = recovery.repair_configuration(record, Path('harness/config.toml').read_text())
    path = tmp_path / 'preserved.toml'
    path.write_text(text)
    assert load_config(path) == identity['effective_config']
    assert load_config()['cumulative']['repair_attempts'] == 2


def test_budget_extension_is_bound_into_the_new_runtime_identity(snapshot):
    _, job, _, _ = snapshot
    record = recovery.validate(job / 'recovery.json')
    source = {'bundle_sha256': 'new-bundle', 'files': {
        'harness/' + p.name: recovery._digest(p) for p in Path(recovery.__file__).parent.glob('*.py')}}
    contract = recovery._continuation_contract(record, source, {'reason': 'one targeted performance repair',
        'parent_bundle_sha256': record['source_bundle_sha256'], 'bundle_sha256': 'new-bundle', 'repair_attempts': 3})
    identity, _ = recovery._archived_runtime(record)
    identity['harness_files'] = {p.name: recovery._digest(p) for p in Path(recovery.__file__).parent.glob('*.py')}
    identity['effective_config']['cumulative']['repair_attempts'] = 3
    assert contract['runtime_identity'] == hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    assert contract['repair_budget_update'] == {'previous': 2, 'effective': 3, 'spent_attempts_preserved': True}


@pytest.mark.parametrize('fault', [None, 'corrupt', 'reordered', 'canonical_change', 'pending'])
def test_rebuilds_ledger_only_from_a_complete_verified_mirror(snapshot, tmp_path, fault):
    import sqlite3
    root, _, _, _ = snapshot
    backup = tmp_path / 'backup.sqlite3'
    with sqlite3.connect(root / 'runs/state.sqlite3') as src, sqlite3.connect(backup) as dst:
        src.backup(dst)
    s = Store(root / 'runs')
    call = {'id': 'fix', 'type': 'tool_use', 'name': 'patch_file', 'input': {'path': 'output.py'}}
    s.event(RUN, 'message', {'session': 'writer', 'message': {'role': 'assistant', 'content': [call]}})
    s.begin_call(RUN, 'writer', 'fix', 'patch_file', call['input'])
    result = {'is_error': False, 'value': {'changed': True}}
    if fault != 'pending':
        s.finish_call(RUN, 'writer', 'fix', result)
        s.event(RUN, 'tool_result', {'session': 'writer', 'id': 'fix', 'name': 'patch_file', 'receipt': result})
    s.state(RUN, 'writer_failed')
    s.close()
    transcript = root / 'runs' / RUN / 'transcript.jsonl'
    if fault in {'reordered', 'canonical_change'}:
        rows = [json.loads(line) for line in transcript.read_text().splitlines()]
        if fault == 'reordered': rows.reverse()
        else: rows[0]['payload']['changed'] = True
        transcript.write_text(''.join(json.dumps(e) + '\n' for e in rows))
    digest = '0' * 64 if fault == 'corrupt' else recovery._digest(transcript)
    if fault:
        with pytest.raises(ValueError):
            recovery.reconstruct_ledger(backup, transcript, RUN, transcript_sha256=digest, stopped_state='writer_failed')
        with sqlite3.connect(backup) as db:
            assert db.execute('SELECT state FROM runs WHERE id=?', (RUN,)).fetchone()[0] == 'paused'
    else:
        receipt = recovery.reconstruct_ledger(backup, transcript, RUN, transcript_sha256=digest, stopped_state='writer_failed')
        assert receipt['calls_restored'] == 1
        with sqlite3.connect(backup) as db:
            assert db.execute('SELECT state FROM runs WHERE id=?', (RUN,)).fetchone()[0] == 'writer_failed'
            assert db.execute("SELECT state FROM calls WHERE tool_id='fix'").fetchone()[0] == 'done'


def test_only_attested_runtime_changes_can_rebind_a_continuation(tmp_path):
    state = {'binding': {'measurement_host': 'old', 'source_hash': 'source',
        'runtime_identity': 'old-runtime', 'benchmark_runner_hash': 'old-runner'},
        'repair_count': 1, 'review_repair_count': 0, 'next_packet': 6, 'approved': {},
        'active_review': {'session': 'review', 'turn_limit': 180}}
    migration = {'previous_runtime_identity': 'old-runtime', 'runtime_identity': 'new-runtime',
        'previous_benchmark_runner_hash': 'old-runner', 'benchmark_runner_hash': 'new-runner'}
    events = [{'payload': {'previous_host': 'old', 'new_host': 'new', 'payload_sha256': 'digest',
        'migration': migration}}]
    binding = {**state['binding'], 'measurement_host': 'new', 'recovery_generation': 'digest',
        'runtime_identity': 'new-runtime', 'benchmark_runner_hash': 'new-runner'}
    with pytest.raises(ValueError, match='binding mismatch'):
        recovery.rebind_measurements(state, {**binding, 'runtime_identity': 'unknown'}, tmp_path, events)
    with pytest.raises(ValueError, match='inputs changed'):
        recovery.rebind_measurements(state, {**binding, 'source_hash': 'new-source'}, tmp_path, events)
    messages = [{'payload': {'session': 'review', 'completed_turn': {'turn': 73}}}]
    assert recovery.rebind_measurements(state, binding, tmp_path, events, messages)
    assert state['recovered_review_allowance'] == 107
    assert state['repair_count'] == 1 and state['next_packet'] == 6
    assert 'approved' not in state
    assert not recovery.rebind_measurements(state, binding, tmp_path, events)


@pytest.mark.parametrize('historical', [False, True])
def test_diagnosed_completed_inconclusive_review_keeps_static_work_as_handoff(tmp_path, historical):
    from harness.project_checks import _candidate_output_fingerprint
    (tmp_path / 'candidate').mkdir()
    dump(tmp_path / 'project.json', {})
    fingerprint = _candidate_output_fingerprint(tmp_path)
    old = {'measurement_host': 'old', 'runtime_identity': 'old-runtime', 'benchmark_runner_hash': 'old-runner'}
    state = {'binding': old, 'repair_count': 5, 'review_repair_count': 2, 'applied_head': 'f' * 40,
        'active_review': {'session': 'review', 'turn_limit': 180, 'candidate_source_fingerprint': fingerprint}}
    if historical:
        dump(tmp_path / 'runs/bundle/previous-machines/earlier/cumulative-state.json', state)
        state.pop('active_review')
        state['recovered_review_allowance'] = 5
    migration = {'previous_runtime_identity': 'old-runtime', 'runtime_identity': 'new-runtime',
        'previous_benchmark_runner_hash': 'old-runner', 'benchmark_runner_hash': 'new-runner'}
    events = [{'payload': {'previous_host': 'old', 'new_host': 'new', 'payload_sha256': 'digest', 'migration': migration}}]
    binding = {**old, 'measurement_host': 'new', 'recovery_generation': 'digest',
        'runtime_identity': 'new-runtime', 'benchmark_runner_hash': 'new-runner'}
    messages = [
        {'kind': 'message', 'payload': {'session': 'review', 'completed_turn': {'turn': 175}}},
        {'kind': 'agent_end', 'payload': {'session': 'review', 'outcome': {'status': 'submitted',
            'result': {'verdict': 'inconclusive', 'reason': 'Need override witnesses', 'issues': []}}}}]
    assert recovery.rebind_measurements(state, binding, tmp_path, events, messages)
    assert 'active_review' not in state and 'recovered_review_allowance' not in state
    handoff = state['review_inspection_handoff']
    assert handoff['turns_spent'] == 175 and handoff['approval'] is False
    assert handoff['candidate_source_fingerprint'] == fingerprint
    assert handoff['notes']['reason'] == 'Need override witnesses'
    assert state['repair_count'] == 5 and state['review_repair_count'] == 2


def test_restore_rebinds_host_and_keeps_prior_measurements_and_session_limits(tmp_path):
    task = tmp_path
    (task / 'runs/sandbox/final-pairs').mkdir(parents=True)
    (task / 'runs/sandbox/final-pairs/0000.json').write_text('old sample')
    (task / 'runs/bundle').mkdir(parents=True)
    state = {'binding': {'measurement_host': 'old', 'source_hash': 'same'}, 'approved': {},
             'verification': {}, 'repair_count': 2, 'review_repair_count': 1,
             'inflight': {'session': 'writer', 'base': 'checkpoint'}}
    binding = {**state['binding'], 'measurement_host': 'new'}
    events = [{'payload': {'previous_host': 'old', 'new_host': 'new', 'payload_sha256': 'digest'}}]
    assert recovery.rebind_measurements(state, binding, task, events)
    assert state['repair_count'] == 2 and state['review_repair_count'] == 1
    assert state['inflight']['session'] == 'writer'
    assert 'approved' not in state and 'verification' not in state
    assert not (task / 'runs/sandbox/final-pairs').exists()
    assert (task / 'runs/bundle/previous-machines/digest/final-pairs/0000.json').read_text() == 'old sample'
    assert not recovery.rebind_measurements(state, binding, task, events)
    with pytest.raises(ValueError, match='inputs changed'):
        recovery.rebind_measurements(state, {**binding, 'source_hash': 'changed'}, task, events)


def test_timeout_restart_allowance_survives_controller_restart(snapshot, monkeypatch):
    root, job, _, _ = snapshot
    monkeypatch.setattr(portlab_remote, 'ROOT', root)
    s = Store(root / 'runs')
    s.event(RUN, 'project_result', {'state': 'paused', 'reason': 'client timeout before a response body'})
    s.close()
    assert portlab_remote._recover_timeout(job, RUN)
    assert portlab_remote._recover_timeout(job, RUN)
    assert not portlab_remote._recover_timeout(job, RUN)
    s = Store(root / 'runs')
    s.event(RUN, 'project_result', {'state': 'paused', 'reason': 'response truncated'})
    s.close()
    assert not portlab_remote._recover_timeout(job, RUN)


def test_cloud_recovery_is_explicit_and_preserves_parent(snapshot, monkeypatch):
    root, source_job, _, _ = snapshot
    parent_job = cloud._job_root(JOB, root)
    parent_job.mkdir(parents=True)
    (parent_job / 'collected').mkdir()
    shutil.copyfile(source_job / 'recovery.json', parent_job / 'collected/recovery.json')
    source = json.loads((source_job / 'source-manifest.json').read_text())
    parent = {'job_id': JOB, 'schema_version': 1, 'status': 'destroyed', 'workflow_status': 'paused',
              'workflow': 'cumulative-v1', 'controller_requested': True, 'source_manifest': source,
              'target': 'demo', 'version': '1', 'region': 'tor1', 'size': 's-4vcpu-8gb', 'image': 'image'}
    dump(parent_job / 'job.json', parent)
    monkeypatch.setattr(cloud, '_provision', lambda job, client, root, handoff: cloud.load_job(job.name, root))
    monkeypatch.setattr(cloud.secrets, 'token_hex', lambda _: CHILD)
    with pytest.raises(ValueError, match='--live'):
        cloud.resume(JOB, client=object(), root=root)
    recovered = cloud.resume(JOB, live=True, client=object(), root=root)
    assert recovered['job_id'] == CHILD and recovered['recovery_run_id'] == RUN
    assert recovered['recovery_parent_job_id'] == JOB
    saved_parent = cloud.load_job(JOB, root)
    assert saved_parent.pop('recovery_child_job_id') == CHILD
    assert saved_parent.pop('recovery_child_job_ids') == [CHILD]
    assert saved_parent == parent
    assert (cloud._job_root(CHILD, root) / 'source.tar.gz').read_bytes() == (source_job / 'source.tar.gz').read_bytes()
    assert cloud.resume(JOB, live=True, client=object(), root=root)['job_id'] == CHILD


def test_cloud_diagnosed_continuation_pins_new_harness_and_keeps_parent(snapshot, monkeypatch):
    root, source_job, _, _ = snapshot
    parent_job = cloud._job_root(JOB, root)
    (parent_job / 'collected').mkdir(parents=True)
    prepared = json.loads((source_job / 'remote-job.json').read_text())
    prepared['state'] = 'interrupted'
    dump(source_job / 'remote-job.json', prepared)
    s = Store(root / 'runs')
    s.state(RUN, 'interrupted')
    s.close()
    recovery.capture(source_job, root=root)
    shutil.copyfile(source_job / 'recovery.json', parent_job / 'collected/recovery.json')
    parent = {'job_id': JOB, 'schema_version': 1, 'status': 'destroyed', 'workflow_status': 'interrupted',
        'workflow': 'cumulative-v1', 'controller_requested': True,
        'source_manifest': json.loads((source_job / 'source-manifest.json').read_text()),
        'target': 'demo', 'version': '1', 'region': 'tor1', 'size': 's-4vcpu-8gb', 'image': 'image'}
    dump(parent_job / 'job.json', parent)
    monkeypatch.setattr(cloud, '_provision', lambda job, client, root, handoff: cloud.load_job(job.name, root))
    monkeypatch.setattr(cloud.secrets, 'token_hex', lambda _: CHILD)
    (root / 'harness').mkdir(exist_ok=True)
    (root / 'harness/config.toml').write_text(Path('harness/config.toml').read_text())
    def bundle(path, root, **kwargs):
        assert 'repair_attempts = 3' in kwargs['config_text']
        assert 'review_repair_attempts = 2' in kwargs['config_text']
        path.write_bytes(b'fixed harness')
        return {'bundle_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'files': {'harness/fix.py': 'hash'}}
    monkeypatch.setattr(cloud, 'create_source_bundle', bundle)
    with pytest.raises(ValueError, match='only a paused'):
        cloud.resume(JOB, live=True, client=object(), root=root)
    result = cloud.resume(JOB, live=True, client=object(), root=root, repair_reason='counter consensus gate',
                          candidate_checkpoint='c' * 40, repair_attempts=3)
    assert result['recovery_run_id'] == RUN and result['project_id'] == 'demo-1'
    assert result['continuation']['parent_bundle_sha256'] == parent['source_manifest']['bundle_sha256']
    assert result['continuation']['bundle_sha256'] == result['source_manifest']['bundle_sha256']
    assert result['continuation']['reason'] == 'counter consensus gate'
    assert result['continuation']['candidate_checkpoint'] == 'c' * 40
    assert result['continuation']['repair_attempts'] == 3
    assert 'repair_attempts = 2' in (root / 'harness/config.toml').read_text()
    assert cloud.load_job(JOB, root)['workflow_status'] == 'interrupted'
    assert (cloud._job_root(CHILD, root) / 'source.tar.gz').read_bytes() == b'fixed harness'
    assert (cloud._job_root(CHILD, root) / 'recovery-input.json').is_file()


def test_destroyed_status_removes_stale_running_fields_without_network(tmp_path, monkeypatch):
    job = cloud._job_root(JOB, tmp_path)
    job.mkdir(parents=True)
    dump(job / 'job.json', {'schema_version': 1, 'job_id': JOB, 'status': 'destroyed', 'workflow_status': 'accepted',
        'droplet_status': 'active', 'remote_status': {'state': 'running', 'progress': {'phase': 'writer'}},
        'remote_status_error': 'stale SSH error'})
    monkeypatch.setattr(cloud, 'DigitalOcean', lambda: pytest.fail('unexpected network'))
    result = cloud.status(JOB, root=tmp_path)
    assert result['droplet_status'] == 'deleted'
    assert result['remote_status']['state'] == 'accepted'
    assert result['remote_status']['progress'] == {'phase': 'accepted', 'terminal': True}
    assert 'remote_status_error' not in result


def test_controller_resumes_fake_client_in_same_session_without_resetting_turns(tmp_path, monkeypatch):
    import asyncio
    from harness.agent import run_agent
    from harness.git import Git
    from harness.llm import FakeClient, UncertainAPIError, fake_response
    from harness.project_writer import _abandon_unanswered_api_pause
    from harness.sandbox import Jail
    from harness.tools import Registry

    root = tmp_path / 'runtime'
    project = root / 'runs/projects/demo'
    project.mkdir(parents=True)
    (project / 'output.py').write_text('before')
    git(project, 'init', '-b', 'port/recovery')
    git(project, 'config', 'user.name', 'PortLab')
    git(project, 'config', 'user.email', 'offline@example.invalid')
    git(project, 'add', 'output.py')
    git(project, 'commit', '-m', 'Pin fixture')
    store = Store(root / 'runs')
    store.create(RUN, {'workflow': 'cumulative-v1'})
    store.close()
    job = tmp_path / JOB
    job.mkdir()
    cfg = load_config()
    done = {'status': 'done', 'files_changed': ['output.py'], 'deviations': [], 'blockers': [], 'notes': 'fixed',
            'implemented_member_ids': ['member'], 'native_entry_points': ['native.compute'],
            'native_calls_per_public_call': {'case': 1}}
    clients = [FakeClient([fake_response(('write', 'write_file', {'path': 'output.py', 'content': 'dirty'}),
                                       ('checkpoint', 'commit_file', {'path': 'output.py', 'message': 'Preserve work'})),
                           UncertainAPIError('timeout')]),
               FakeClient([fake_response(('finish', 'submit_result', done))])]
    outcomes = []
    class Checks:
        def run(self, *args):
            raise AssertionError('unexpected validation')
    monkeypatch.setattr(portlab_remote, 'ROOT', root)
    monkeypatch.setattr(portlab_remote, '_prepare_job', lambda _: {'state': 'created', 'run_id': RUN})
    monkeypatch.setattr(portlab_remote, '_approve_for_worker', lambda *a: None)
    monkeypatch.setattr(portlab_remote, '_package_artifacts', lambda *a: True)
    def start(job_id, run_id):
        assert run_id == RUN
        s = Store(root / 'runs')
        registry = Registry(Jail(project, ['output.py'], ['output.py']), Checks(), Git(project))
        result = asyncio.run(run_agent(clients[len(outcomes)], registry, s, RUN, 'writer', [], 'port',
            cfg['models']['porter'], cfg, Budget.restore(cfg['limits'], s.budget_events(RUN)), max_turns=2))
        if result.status == 'api_pause':
            _abandon_unanswered_api_pause(s, RUN, 'writer')
        state = 'paused' if result.status == 'api_pause' else 'accepted' if result.status == 'submitted' else 'failed'
        s.event(RUN, 'project_result', {'state': state, 'reason': result.reason})
        s.state(RUN, state)
        s.close()
        outcomes.append(result.status)
    def wait(*args):
        s = Store(root / 'runs')
        try: return s.run(RUN)['state']
        finally: s.close()
    monkeypatch.setattr(portlab_remote, '_start_worker', start)
    monkeypatch.setattr(portlab_remote, '_wait_for_worker', wait)
    assert portlab_remote._run_controller_job(job, JOB, job / 'activity.log', lambda _: None, 0) == 'accepted'
    assert outcomes == ['api_pause', 'submitted']
    assert (project / 'output.py').read_text() == 'dirty'
    s = Store(root / 'runs')
    try:
        assert len(s.events(RUN, 'created')) == 1
        assert len(s.events(RUN, 'reservation')) == 3
        turns = [e['payload']['completed_turn']['turn'] for e in s.session_events(RUN, 'writer')
                 if e['kind'] == 'message' and e['payload'].get('completed_turn')]
        assert turns == [1, 2]
        unsettled = s.events(RUN, 'reservation')[1]['payload']
        assert Budget.restore(cfg['limits'], s.budget_events(RUN)).used_cost >= unsettled['cost']
    finally:
        s.close()


@pytest.mark.parametrize('attack', ['traversal', 'link_parent', 'member_hash'])
def test_recovery_rejects_unsafe_or_modified_members(snapshot, attack):
    _, job, _, _ = snapshot
    record = json.loads((job / 'recovery.json').read_text())
    payload = io.BytesIO(base64.b64decode(record['payload_base64']))
    output = io.BytesIO()
    with tarfile.open(fileobj=payload, mode='r:gz') as src, tarfile.open(fileobj=output, mode='w:gz') as dst:
        for member in src:
            data = src.extractfile(member).read() if member.isfile() else None
            if member.name.endswith('/output.py'):
                if attack == 'member_hash': data = b'x' * len(data)
                elif attack == 'traversal':
                    original = member.name
                    member.name = 'runs/projects/demo-1/../../escape'
                    record['files'][member.name] = record['files'].pop(original)
                elif attack == 'link_parent':
                    name = str(Path(member.name).parent)
                    link = tarfile.TarInfo(name)
                    link.type = tarfile.SYMTYPE
                    link.linkname = '/tmp'
                    record['files'][name] = {'link': '/tmp'}
                    dst.addfile(link)
            dst.addfile(member, io.BytesIO(data) if data is not None else None)
    blob = output.getvalue()
    record['payload_base64'] = base64.b64encode(blob).decode()
    record['payload_sha256'] = hashlib.sha256(blob).hexdigest()
    dump(job / 'unsafe.json', record)
    with pytest.raises(ValueError):
        recovery.validate(job / 'unsafe.json')


@pytest.mark.parametrize('limit', [True, -1, 6, 1.5, '2'])
def test_timeout_restart_configuration_is_validated(tmp_path, limit):
    source = Path('harness/config.toml').read_text().replace('timeout_restarts = 2', 'timeout_restarts = ' + json.dumps(limit))
    path = tmp_path / 'config.toml'
    path.write_text(source)
    with pytest.raises(ValueError, match='timeout_restarts'):
        load_config(path)


def test_recovery_on_identical_hardware_still_invalidates_timings_and_preserves_review_allowance(tmp_path):
    (tmp_path / 'runs/bundle').mkdir(parents=True)
    (tmp_path / 'runs/sandbox/final-pairs').mkdir(parents=True)
    (tmp_path / 'runs/sandbox/final-pairs/0000.json').write_text('old machine')
    state = {'binding': {'measurement_host': 'same-cpu', 'source_hash': 'source'},
             'approved': {'review': 'old approval'}, 'verification': {},
             'active_review': {'session': 'old-review', 'turn_limit': 180}, 'repair_count': 2}
    binding = {**state['binding'], 'recovery_generation': 'generation'}
    events = [{'payload': {'previous_host': 'same-cpu', 'new_host': 'same-cpu', 'payload_sha256': 'generation'}}]
    messages = [{'payload': {'session': 'old-review', 'completed_turn': {'turn': 173}}}]
    assert recovery.rebind_measurements(state, binding, tmp_path, events, messages)
    assert state['recovered_review_allowance'] == 7
    assert state['repair_count'] == 2
    assert 'approved' not in state
    assert not (tmp_path / 'runs/sandbox/final-pairs').exists()


def test_complete_recovery_archive_survives_database_chunking_and_laptop_loss(snapshot, monkeypatch, tmp_path):
    from harness import logstore
    root, job, _, _ = snapshot
    # A source filename resembling a secret must survive as exact source data.
    project = root / 'runs/projects/demo-1'
    (project / 'task-123456789abcdef.json').write_text('unchanged source')
    recovery.capture(job, root=root)
    original = (job / 'recovery.json').read_bytes()
    (job / 'activity.log').write_text('paused worker')
    (job / 'artifacts').mkdir()
    (job / 'artifacts/report.json').write_text('{"state":"paused"}')
    credentials = tmp_path / 'credentials'
    credentials.mkdir()
    (credentials / 'database').write_text('postgresql://offline.invalid/db')
    monkeypatch.setenv('CREDENTIALS_DIRECTORY', str(credentials))
    monkeypatch.setenv('DATABASE_URL', 'postgresql://offline.invalid/db')
    monkeypatch.setattr(logstore, '_LOG_LIMIT', 1024)
    rows, runs = {}, []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, query, params=None):
            query = query.lstrip()
            if query.startswith('INSERT INTO portlab_runs'):
                runs[:] = [(*params, None, None)]
            elif query.startswith('INSERT INTO portlab_logs'):
                rows[params[1]] = params[1:]
            return self
        def commit(self): pass
        def fetchone(self): return runs[0]
        def fetchall(self): return list(rows.values())
    connect = lambda _: Connection()
    assert logstore.upload_finished_run(job, JOB, state='paused', root=root, connect=connect)
    assert any(key.startswith('recovery.part-') for key in rows)
    shutil.rmtree(root / 'runs')
    shutil.rmtree(job)
    destination = tmp_path / 'download'
    result = logstore.download_finished_run(JOB, destination, connect=connect)
    assert result['archive_status'] == 'complete' and not result['missing_evidence']
    assert (destination / 'recovery.json').read_bytes() == original
    record = recovery.validate(destination / 'recovery.json')
    child = tmp_path / 'jobs' / CHILD
    child.mkdir(parents=True)
    recovery.stage_inputs(record, child)
    recovery.restore(destination / 'recovery.json', child, root=root)
    assert (project / 'task-123456789abcdef.json').read_text() == 'unchanged source'


def test_restore_refuses_a_symlinked_execution_root(snapshot):
    root, job, _, _ = snapshot
    child = job.parent / CHILD
    child.mkdir()
    recovery.stage_inputs(recovery.validate(job / 'recovery.json'), child)
    shutil.rmtree(root / 'runs')
    outside = root.parent / 'outside'
    outside.mkdir()
    (root / 'runs').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='symlinked execution roots'):
        recovery.restore(job / 'recovery.json', child, root=root)
    assert not list(outside.iterdir())


def test_destroyed_refresh_surfaces_archive_failure_without_changing_workflow(tmp_path, monkeypatch):
    job = cloud._job_root(JOB, tmp_path)
    job.mkdir(parents=True)
    dump(job / 'job.json', {'schema_version': 1, 'job_id': JOB, 'status': 'destroyed',
                          'workflow_status': 'accepted', 'droplet_status': 'active'})
    monkeypatch.setattr('harness.logstore.read_archive_status', lambda _: {
        'status': 'failed', 'workflow_status': 'accepted', 'error_type': 'ConnectionError'})
    result = cloud.status(JOB, root=tmp_path, refresh=True)
    assert result['archive_status'] == 'failed'
    assert result['workflow_status'] == 'accepted'
    assert result['droplet_status'] == 'deleted'
    assert result['remote_status']['progress']['terminal']
    result['archive_status'] = 'complete'
    result['archive_verified'] = True
    dump(job / 'job.json', result)
    refreshed = cloud.status(JOB, root=tmp_path, refresh=True)
    assert refreshed['archive_status'] == 'complete' and refreshed['archive_attempt_status'] == 'failed'


def test_resume_detects_vm_loss_after_laptop_disconnection_and_uses_durable_workflow(monkeypatch, tmp_path):
    job = cloud._job_root(JOB, tmp_path)
    job.mkdir(parents=True)
    dump(job / 'job.json', {'schema_version': 1, 'job_id': JOB, 'status': 'running',
        'controller_requested': True, 'workflow': 'cumulative-v1',
        'droplet_id': 23, 'ip_address': '192.0.2.2',
        'remote_status': {'state': 'running', 'progress': {'phase': 'writer'}}})
    monkeypatch.setattr(cloud, '_controller_is_active', lambda *a, **k: False)
    monkeypatch.setattr('harness.logstore.read_archive_status', lambda _: {
        'status': 'complete', 'workflow_status': 'paused', 'error_type': None})
    class Provider:
        def get_droplet(self, _): raise RuntimeError('HTTP 404')
    def recover(record, **kwargs):
        assert record['workflow_status'] == 'paused'
        assert record['droplet_status'] == 'deleted'
        assert record['remote_status']['progress']['phase'] == 'paused'
        assert kwargs['live'] is True
        return {'restored': True}
    monkeypatch.setattr(cloud, '_recover_destroyed_controller', recover)
    assert cloud.resume(JOB, live=True, client=Provider(), root=tmp_path) == {'restored': True}


@pytest.mark.parametrize('handoff', ['before', 'active', 'uncertain_active'])
def test_recovery_handoff_cleans_up_only_before_controller_ownership(snapshot, monkeypatch, handoff):
    root, source_job, _, _ = snapshot
    parent_job = cloud._job_root(JOB, root)
    parent_job.mkdir(parents=True)
    (parent_job / 'collected').mkdir()
    shutil.copyfile(source_job / 'recovery.json', parent_job / 'collected/recovery.json')
    parent = {'job_id': JOB, 'schema_version': 1, 'status': 'destroyed', 'workflow_status': 'paused',
              'workflow': 'cumulative-v1', 'controller_requested': True,
              'source_manifest': json.loads((source_job / 'source-manifest.json').read_text()),
              'target': 'demo', 'version': '1', 'region': 'tor1', 'size': 's-4vcpu-8gb', 'image': 'image'}
    dump(parent_job / 'job.json', parent)
    monkeypatch.setattr(cloud.secrets, 'token_hex', lambda _: CHILD)
    monkeypatch.setattr(cloud, '_controller_is_active', lambda *a, **k: handoff == 'uncertain_active')
    def provision(job, *args, **kwargs):
        if handoff != 'before':
            record = cloud.load_job(CHILD, root)
            record['ip_address'] = '192.0.2.2'
            record['status'] = 'controller_started' if handoff == 'active' else 'bootstrapped'
            dump(job / 'job.json', record)
        raise KeyboardInterrupt()
    monkeypatch.setattr(cloud, '_provision', provision)
    with pytest.raises(KeyboardInterrupt):
        cloud.resume(JOB, live=True, client=object(), root=root)
    child = cloud.load_job(CHILD, root)
    parent = cloud.load_job(JOB, root)
    if handoff == 'before':
        assert child['status'] == 'destroyed'
        assert 'recovery_child_job_id' not in parent
        assert parent['recovery_failed_child_job_ids'] == [CHILD]
    else:
        assert child['status'] == 'controller_started'
        assert parent['recovery_child_job_id'] == CHILD


def test_timeout_accounting_does_not_load_large_research_events(tmp_path, monkeypatch):
    s = Store(tmp_path / 'runs')
    s.create(RUN, {})
    s.event(RUN, 'reservation', {'id': 'request', 'session': 'writer', 'tokens': 10, 'cost': 1.})
    s.event(RUN, 'research_plan', {'large': 'x' * 100000})
    events = s.events
    def bounded_events(run_id, kind=None):
        assert kind is not None, 'timeout recovery loaded unrelated research data'
        return events(run_id, kind)
    monkeypatch.setattr(s, 'events', bounded_events)
    s.abandon_request(RUN, 'request', 'unanswered timeout')
    assert Budget.restore({}, s.budget_events(RUN)).used_cost == 1.
    s.close()


def test_follow_of_deleted_job_returns_normalized_status_without_provider(tmp_path):
    job = cloud._job_root(JOB, tmp_path)
    job.mkdir(parents=True)
    dump(job / 'job.json', {'schema_version': 1, 'job_id': JOB, 'status': 'destroyed',
        'workflow_status': 'paused', 'droplet_status': 'active', 'remote_status': {'state': 'running'}})
    result = cloud.follow(JOB, root=tmp_path)
    assert result['droplet_status'] == 'deleted'
    assert result['remote_status']['state'] == 'paused'


def test_resume_refreshes_unknown_workflow_after_storage_recovers(tmp_path, monkeypatch):
    job = cloud._job_root(JOB, tmp_path)
    job.mkdir(parents=True)
    dump(job / 'job.json', {'schema_version': 1, 'job_id': JOB, 'status': 'destroyed',
        'controller_requested': True, 'workflow_status': 'unknown'})
    monkeypatch.setattr('harness.logstore.read_archive_status', lambda _: {
        'status': 'complete', 'workflow_status': 'paused', 'error_type': None})
    def restore(record, **kwargs):
        assert record['workflow_status'] == 'paused'
        return {'ready_to_restore': True}
    monkeypatch.setattr(cloud, '_recover_destroyed_controller', restore)
    assert cloud.resume(JOB, live=True, root=tmp_path) == {'ready_to_restore': True}
