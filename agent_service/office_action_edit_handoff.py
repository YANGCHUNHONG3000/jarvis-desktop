"""Deliver a verified semantic-action batch into the existing editing workspace."""
from copy import deepcopy


def prepare(task, context, instruction, submitted, *, task_base, submitted_workspace=None, panel_ticket=None):
    from .office_action_batch import inspect
    from .office_action_native import NativeBackend
    from .office_handoff import select_outputs
    from .workspace_state import verify
    if type(context) is not dict or context.get('unavailable'):
        raise ValueError('office_action_edit_workspace_unavailable')
    view = inspect(task, NativeBackend(pilot=False))
    if view['state'] != 'complete':
        raise ValueError('office_action_edit_incomplete')
    records = [{'path': item['path'], 'sha256': item['sha256']} for item in view['outputs']]
    refs = select_outputs(records, base=task_base, action_batch=task)
    current = context['payload']['draft']
    if (submitted_workspace is not None and context.get('draft_owner') is not None
            and context.get('draft_owner') == submitted_workspace.get('draft_owner')
            and context.get('revision') == submitted_workspace.get('revision')
            and current == submitted_workspace['payload']['draft']
            and current.strip() == (submitted or '').strip()):
        current = ''
    draft = current or (instruction if instruction.strip() != (submitted or '').strip() else '')
    verified = verify({'draft': draft, 'records': records, 'source': None}, task_base)
    if verified['refs'] != refs:
        raise ValueError('office_action_edit_reference_changed')
    return {'edit_delivery': verified, 'workspace_context': deepcopy(context),
            'panel_instruction': instruction, 'panel_ticket': deepcopy(panel_ticket)}


def adopt(result, context, instruction, apply, *, panel_ticket=None):
    if (context != result['workspace_context'] or instruction != result['panel_instruction']
            or panel_ticket != result.get('panel_ticket')):
        return False
    return apply(result['edit_delivery']) is True
