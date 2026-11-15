"""Read verified isolated development outputs into a new workspace snapshot.

No candidate is activated, task dispatched, prompt changed or old snapshot edited.
The CLI handoff caller must first save/close the GUI. verified_batch is read-only
and can be adopted by the live GUI with its current unsent draft.
"""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from . import adapter_development as development
from . import budget, local_skills, office_handoff, openmaus_dispatch as dispatch
from . import office_workflow as workflow, workspace_state


class HandoffError(ValueError):
    """A fixed local failure code; no source content is included."""


def _admission(job):
    """Re-read the immutable admission and its exact paid response, without writes."""
    root = Path(job['root'])
    admitted, returned = dispatch._read(root / 'admitted.json'), dispatch._read(root / 'returned.json')
    candidate = returned['candidate']
    dispatched = dispatch._read(root / 'dispatch-intent.json')
    observation = dispatch._read(returned['observation'])
    if (admitted.get('job_sha256') != workflow._hash(job)
            or admitted.get('candidate_sha256') != workflow._hash(candidate)
            or returned.get('job_sha256') != workflow._hash(job)
            or returned.get('candidate_sha256') != admitted['candidate_sha256']
            or returned.get('targets') != dispatch._read(root / 'targets.json')
            or sha256(Path(returned['observation']).read_bytes()).hexdigest() != returned['observation_sha256']
            or not dispatch._settled_observation(observation)
            or observation.get('targetId') != returned['targets']['bot_id']
            or observation.get('taskId') != returned['targets']['task_id']
            or candidate.get('request_sha256') != job['request_sha256']
            or set(candidate) != {'request_sha256', 'manifest', 'effect', 'test_plan'}):
        raise HandoffError('openmaus_handoff_admission_changed')
    gateway = Path(dispatched['gateway_root'])
    start = dispatch._read(gateway / 'started.json')
    if (dispatched.get('job_sha256') != workflow._hash(job)
            or sha256((gateway / 'started.json').read_bytes()).hexdigest() != dispatched['gateway_start_sha256']
            or start.get('proof_kind') != 'production'
            or start.get('request_text_sha256') != job['prompt_sha256']
            or start.get('request_marker_sha256') != sha256(('JARVIS_DEVELOPMENT_REQUEST:' + job['marker']).encode()).hexdigest()):
        raise HandoffError('openmaus_handoff_gateway_changed')
    matched = []
    for call in gateway.glob('call-*'):
        if (call / 'unknown.json').exists():
            raise HandoffError('openmaus_handoff_gateway_unknown')
        result = dispatch._read(call / 'result.json')
        response, intent = dispatch._read(call / 'response.json'), dispatch._read(call / 'intent.json')
        if (result.get('proof_kind') != 'production' or result.get('state') != 'completed'
                or sha256((call / 'response.json').read_bytes()).hexdigest() != result['response_sha256']
                or result.get('request_sha256') != sha256(dispatch._bytes(intent['request'])).hexdigest()
                or intent.get('request_sha256') != result['request_sha256']
                or intent['request']['messages'][-1] != {'role': 'user', 'content': job['prompt']}):
            raise HandoffError('openmaus_handoff_gateway_changed')
        proof = result.get('last_call', {})
        with sqlite3.connect(Path(budget.DEFAULT_LEDGER).resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM reservations WHERE id=?', (proof.get('reservation_id'),)).fetchone()
        if (row is None or dict(row) != result.get('ledger_row') or row['settled_at'] is None
                or proof.get('state') != 'settled' or row['charge_micro'] != proof.get('charged_micro')
                or not proof.get('model') or proof.get('model') != proof.get('returned_model')
                or proof.get('provider') != 'openai'):
            raise HandoffError('openmaus_handoff_ledger_changed')
        value = json.loads(response['choices'][0]['message']['content'], object_pairs_hook=dispatch._unique)
        if (value == candidate and result['cloud_result_sha256'] == sha256(dispatch._bytes(value)).hexdigest()
                and result == admitted.get('gateway_call')):
            matched.append(result)
    if len(matched) != 1:
        raise HandoffError('openmaus_handoff_response_unproven')
    return admitted, candidate


def verified_batch(root, base, store):
    """Read-only production gate shared by live GUI and saved-workspace handoff."""
    job = dispatch.load_job(root, base, store)
    admitted, candidate = _admission(job)
    digest = admitted['proposal_digest']
    _, _, proposal = development._selected(job['task_root'], base, store, digest)
    if (proposal['manifest'] != candidate['manifest'] or proposal['effect'] != candidate['effect'].strip()
            or proposal['source_artifact'] != job['source']
            or proposal['manifest']['id'] != job['candidate_id']
            or proposal.get('proposer') != 'OpenMausBot isolated proposer ' + job['marker']
            or proposal['request_sha256'] != job['request_sha256']):
        raise HandoffError('openmaus_handoff_proposal_changed')
    inspected = development.inspect(job['task_root'], base, store, digest=digest)
    proposals = inspected.get('proposals', [])
    if (len(proposals) != 1 or proposals[0].get('digest') != digest
            or proposals[0].get('state') != 'succeeded'
            or any(proposals[0].get('stages', {}).get(name) is not True
                   for name in ('offline', 'review', 'live', 'activation'))):
        raise HandoffError('openmaus_handoff_gates_incomplete')
    selected = proposals[0]
    trial = selected.get('trial_task')
    # This includes native receipts, real writer identity and exact source binding;
    # stdout success or an injected test executor cannot qualify an output.
    local_skills._verify_success(trial, base, proposal['candidate_sha256'])
    records = [{'path': item['path'], 'sha256': item['sha256']}
               for item in selected.get('artifacts', [])]
    if (len(records) != 2 or {Path(item['path']).suffix.lower() for item in records} != {'.docx', '.xlsx'}):
        raise HandoffError('openmaus_handoff_requires_word_excel')
    refs = office_handoff.select_outputs(records, base=base)
    if any(ref.get('task_root') != trial for ref in refs):
        raise HandoffError('openmaus_handoff_artifact_owner_changed')
    return {'job_sha256': workflow._hash(job), 'proposal_digest': digest,
            'trial_task': trial, 'records': records, 'refs': refs}


def handoff(root, base, store, workspace_store, expected_id):
    """Append a CAS snapshot, preserving the saved draft and all old snapshots."""
    current = workspace_state.load(workspace_store)
    if current is None:
        raise HandoffError('openmaus_handoff_saved_workspace_required')
    if current['id'] != expected_id:
        raise workspace_state.WorkspaceError('workspace_conflict')
    batch = verified_batch(root, base, store)
    records = batch['records']
    payload = {'draft': current['payload']['draft'], 'records': records, 'source': None}
    workspace_state.verify(payload, base)
    saved = workspace_state.save(workspace_store, payload, expected_id)
    return {'schema': 1, 'state': 'workspace_saved', 'job_sha256': batch['job_sha256'],
            'proposal_digest': batch['proposal_digest'], 'trial_task': batch['trial_task'], 'records': records,
            'previous_workspace_id': current['id'], 'workspace_id': saved['id'],
            'draft_sha256': sha256(payload['draft'].encode()).hexdigest(),
            'next_task_started': False, 'source': None}
