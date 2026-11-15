"""Explicit reviewed development actions; read/refresh never dispatch work."""
from pathlib import Path
import shutil
import uuid

from . import adapter_development as dev, local_skills, openmaus_dispatch as dispatch
from . import openmaus_handoff, office_workflow as workflow, task_history


class WorkbenchError(ValueError):
    pass


def _roots(base, store, jobs_root):
    roots = tuple(Path(p).absolute() for p in (base, store, jobs_root))
    for root in roots:
        for part in (root, *root.parents):
            if task_history._linked(part):
                raise WorkbenchError('openmaus_workbench_linked_path')
    return roots


def _entry(task, job=None):
    return {'entry_id': workflow._hash({'task': str(task), 'job': str(job) if job else None}),
            'task_root': str(task), 'job_root': str(job) if job else None,
            'label': ('已有研发 · ' + str(job.name) if job else '待审任务 · ' + task.name)}


def _checked_entry(entry, base, store, jobs_root):
    base, store, jobs_root = _roots(base, store, jobs_root)
    task = task_history._task(entry['task_root'], base)
    job = Path(entry['job_root']).absolute() if entry.get('job_root') else None
    if job is not None:
        if not job.is_relative_to(jobs_root) or job == jobs_root:
            raise WorkbenchError('openmaus_workbench_job_outside_scope')
        for part in (job, *job.parents):
            if task_history._linked(part):
                raise WorkbenchError('openmaus_workbench_linked_path')
    if entry.get('entry_id') != _entry(task, job)['entry_id']:
        raise WorkbenchError('openmaus_workbench_entry_changed')
    return task, job


def list_entries(base, store, jobs_root):
    base, store, jobs_root = _roots(base, store, jobs_root)
    rows, claimed = [], set()
    paths = sorted([*jobs_root.glob('*/job.json'), *jobs_root.glob('*/rejected-retry/job.json')])
    if len(paths) > 500:
        raise WorkbenchError('openmaus_workbench_list_limit')
    for path in paths:
        if task_history._linked(path) or task_history._linked(path.parent):
            continue
        job = dispatch._read(path)
        task = task_history._task(job['task_root'], base)
        claimed.add(str(task))
        row = _entry(task, path.parent)
        row['label'] += ' · ' + ('已导入候选' if (path.parent/'admitted.json').exists() else '原任务待核对')
        rows.append(row)
    for gap in dev.list_requests(base, store):
        if gap['task_root'] not in claimed and gap['state'] == 'queued':
            row = _entry(Path(gap['task_root']))
            row['label'] = '待审任务 · ' + gap['instruction'][:55]
            rows.append(row)
    return rows


def _view(entry, base, store, jobs_root):
    task, root = _checked_entry(entry, base, store, jobs_root)
    _, instruction, request_hash = dev._request(task, base)
    source = dev._source_reference(task, base)
    view = {'entry': entry, 'task_root': str(task), 'job_root': str(root) if root else None,
            'instruction': instruction, 'request_sha256': request_hash,
            'source_sha256': workflow._hash(source), 'implementation_sha256': local_skills.implementation_sha256(),
            'candidate': None, 'proposal': None, 'actions': [], 'state': 'queued',
            'reason': '仅审阅此任务；明确批准后才使用现有模型和费用账本。'}
    if root is None:
        claim = store / 'openmaus-dispatch-claims' / (workflow._hash({'task': str(task), 'gap': request_hash})+'.json')
        if claim.exists():
            view.update(state='blocked', reason='该任务已有分派记录，请刷新并核对原任务，禁止重复派发。')
        else:
            view['actions'] = ['dispatch']
        return view
    job = dispatch.load_job(root, base, store)
    if Path(job['task_root']) != task:
        raise WorkbenchError('openmaus_workbench_task_changed')
    view['job_sha256'] = workflow._hash(job)
    if not (root/'dispatch-intent.json').exists():
        if (root/'gateway').exists():
            view.update(state='blocked', reason='已有运行尝试但无完整分派证明；请只读核对，不能重新开始。')
        else:
            view['actions'] = ['dispatch']
        return view
    view['actions'] = ['reconcile']
    view.update(state='needs_reconciliation', reason='已有原任务；刷新不会派发，只读核对不会调用模型。')
    from .openmaus_reconcile import inspect_original
    check = inspect_original(root, base, store)
    view['reconciliation'] = check
    if check['state'] != 'reconciled_completed':
        view.update(state='blocked' if check['state'] == 'blocked' else 'original_rejected', reason=check['reason'])
        return view
    if not (root/'returned.json').exists():
        return view
    returned = dispatch._read(root/'returned.json')
    candidate = returned['candidate']
    if returned.get('job_sha256') != workflow._hash(job) or returned.get('candidate_sha256') != workflow._hash(candidate):
        raise WorkbenchError('openmaus_workbench_candidate_changed')
    view.update(candidate=candidate, state='returned_for_review', reason='模型候选尚不代表已测试或已启用。')
    if not (root/'admitted.json').exists():
        view['actions'].append('admit')
        return view
    admitted, candidate = openmaus_handoff._admission(job)
    inspection = dev.inspect(task, base, store, digest=admitted['proposal_digest'])
    proposals = inspection.get('proposals', [])
    if len(proposals) != 1:
        raise WorkbenchError('openmaus_workbench_proposal_ambiguous')
    proposal = proposals[0]
    _, _, original = dev._selected(task, base, store, admitted['proposal_digest'])
    if original['manifest'] != candidate['manifest'] or original['effect'] != candidate['effect'].strip() or original['source_artifact'] != source:
        raise WorkbenchError('openmaus_workbench_proposal_changed')
    view.update(proposal=proposal, state=proposal['state'], reason='下列阶段来自实际门禁；已通过阶段不会重复运行。')
    view['actions'] += ['review' if a == 'review_cli' else a for a in proposal.get('actions', [])]
    if proposal['stages'].get('activation'):
        view['actions'].append('suspend')
        if proposal['state'] == 'succeeded':
            view['actions'].append('handoff')
    results = {}
    for name in ('offline', 'review', 'live'):
        if proposal['stages'].get(name):
            results[name] = dev._gate(store, original, name+'.json')
    view['test_results'] = results
    view['offline_result'] = results.get('offline')
    return view


def inspect_entry(entry, base, store, jobs_root):
    try:
        view = _view(entry, Path(base).absolute(), Path(store).absolute(), Path(jobs_root).absolute())
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # No paths/prompts/secret values from arbitrary exception messages.
        view = {'entry': entry, 'task_root': entry.get('task_root'), 'job_root': entry.get('job_root'),
                'instruction': '', 'candidate': None, 'proposal': None, 'actions': [], 'state': 'blocked',
                'reason': '任务或证据核验未通过，原记录保留；请核查来源与回执后刷新。',
                'reason_code': str(exc) if type(exc).__module__.startswith('agent_service.') else type(exc).__name__}
    view['token'] = workflow._hash(view)
    return view


def execute(entry, action, expected_token, base, store, jobs_root, *, reviewer='', note='', stop=None):
    base, store, jobs_root = _roots(base, store, jobs_root)
    jobs_root.mkdir(parents=True, exist_ok=True)
    with workflow._owner(jobs_root):
        view = inspect_entry(entry, base, store, jobs_root)
        if view['token'] != expected_token:
            raise WorkbenchError('openmaus_workbench_preview_changed')
        if action not in view['actions']:
            raise WorkbenchError('openmaus_workbench_action_not_available')
        task, root = _checked_entry(entry, base, store, jobs_root)
        if action == 'dispatch':
            if root is None:
                root = jobs_root / ('development-'+uuid.uuid4().hex)
                job = dispatch.prepare_job(task, base, store, root)
            else:
                job = dispatch.load_job(root, base, store)
            from run_jarvis_openmaus import run, PACKAGE
            run(job, PACKAGE, shutil.which('node'))
            entry = _entry(task, root)
        elif action == 'reconcile':
            from .openmaus_reconcile import inspect_original
            result = inspect_original(root, base, store,
                evidence_root=jobs_root.parent/'reconciliations'/uuid.uuid4().hex)
            refreshed = inspect_entry(entry, base, store, jobs_root)
            refreshed['reconciliation'] = result
            return refreshed
        elif action == 'admit':
            dispatch.admit(root, base, store, Path(dispatch._read(root/'dispatch-intent.json')['gateway_root']))
        elif action == 'handoff':
            batch = openmaus_handoff.verified_batch(root, base, store)
            refreshed = inspect_entry(entry, base, store, jobs_root)
            refreshed['handoff_records'] = batch['records']
            return refreshed
        else:
            digest = view['proposal']['digest']
            args = (task, base, store, digest)
            if action == 'review':
                if not isinstance(reviewer, str) or not reviewer.strip() or not isinstance(note, str) or len(note.strip()) < 20:
                    raise WorkbenchError('openmaus_workbench_independent_review_note_required')
                dev.review(*args, reviewer=reviewer.strip(), note=note.strip())
            elif action in {'trial','resume'}:
                getattr(dev, action)(*args, stop=stop)
            elif action in {'activate_one','activate_three'}:
                dev.activate(*args, runs=1 if action == 'activate_one' else 3)
            elif action in {'test','verify_live','suspend'}:
                getattr(dev, action)(*args)
            else:
                raise WorkbenchError('openmaus_workbench_action_not_available')
        return inspect_entry(entry, base, store, jobs_root)
