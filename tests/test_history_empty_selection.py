"""A Tk row refresh must not invalidate an already-cleared history twice."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('ident,inspection,invalidations', [
    (None, None, 0), ('task-owned', None, 1), (None, {'root': 'owned'}, 1),
])
def test_empty_selection_invalidates_only_an_owned_history(ident, inspection, invalidations):
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'run_jarvis_assistant.py').read_text('utf-8'))
    function = next(node for node in ast.walk(tree)
                    if isinstance(node, ast.FunctionDef) and node.name == 'inspect_history_selection')
    changes = []
    widget = SimpleNamespace(configure=lambda **kw: None, set=lambda value: None)
    selected = {'id': ident, 'inspection': inspection, 'generation': 4}
    env = {'active': {'kind': None}, 'history_list': SimpleNamespace(selection=lambda: ()),
           'history_selected': selected, 'invalidate_history_batch_source': changes.append,
           'mail_followup_state': {'generation': 0}, 'history_artifacts': {},
           'history_output_list': widget, 'history_output_choice': widget,
           'history_batch_button': widget, 'history_followup_button': widget}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])),
                 '<actual history callback>', 'exec'), env)
    env['inspect_history_selection']()
    assert len(changes) == invalidations
    assert selected['generation'] == 4 + invalidations
    assert selected['id'] is None and selected['inspection'] is None
