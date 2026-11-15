import json
from pathlib import Path
import tempfile
import unittest

from agent_service.workbuddy_bridge import WorkBuddyStore, digest
from agent_service.workbuddy_desktop import acknowledge, desktop_message, drive, ready, wait_and_collect


def snapshot(**overrides):
    return {'complete': True, 'busy': False, 'edit_count': 1, 'send_count': 1,
            'new_task_count': 1, 'draft_empty': True, 'send_enabled': False,
            'home': True, **overrides}


class FakeUI:
    def __init__(self):
        self.binding = {'hwnd': 17, 'pid': 23, 'created': 11, 'image': 'WorkBuddy.exe'}
        self.initial = snapshot(home=False)
        self.actions = []
        self.composed = None
        self.echo_count = 1
        self.fail_send = False

    def snapshot(self):
        return self.initial

    def activate(self):
        self.actions.append('activate')

    def new_task(self):
        self.actions.append('new_task')

    def wait_home(self):
        return snapshot()

    def compose(self, message):
        self.actions.append('compose')
        self.message = message

    def wait_composed(self, message):
        return self.composed or snapshot(send_enabled=True, draft_empty=False,
                                         draft_sha256=digest(message.encode()))

    def send(self, message):
        self.actions.append('send')
        if self.fail_send:
            raise TimeoutError('unknown after input')

    def wait_ack(self, message):
        return {'echo_count': self.echo_count, 'home': False, 'draft_empty': True,
                'message_sha256': digest(message.encode())}


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkBuddyStore(Path(self.tmp.name) / 'tasks')
        self.task = self.store.prepare('独立新任务')['id']
        self.root = self.store.folder(self.task)
        self.journal = self.root / 'test-ui'
        self.journal.mkdir()
        self.ui = FakeUI()
        self.attempt = 0

    def run_ui(self):
        self.attempt += 1
        self.journal = self.root / ('test-ui-' + str(self.attempt))
        self.journal.mkdir()
        return drive(self.store, self.task, self.ui, self.journal)

    def test_complete_ui_submission(self):
        result = self.run_ui()
        self.assertEqual(self.ui.actions, ['activate', 'new_task', 'compose', 'send'])
        self.assertEqual(result['transport'], 'desktop-ui')
        self.assertEqual(self.store.inspect(self.task)['status'], 'submitted_desktop')
        self.assertIn(self.task, self.ui.message)

    def test_existing_draft_causes_zero_input_and_zero_claim(self):
        self.ui.initial = snapshot(draft_empty=False, send_enabled=True)
        with self.assertRaisesRegex(ValueError, 'existing_draft'):
            self.run_ui()
        self.assertEqual(self.ui.actions, ['activate'])
        self.assertFalse((self.root / 'dispatch-claim.json').exists())

    def test_busy_or_ambiguous_or_incomplete_causes_zero_input(self):
        for changes in ({'busy': True}, {'edit_count': 2}, {'send_count': 2},
                        {'new_task_count': 0}, {'complete': False}):
            self.ui.actions.clear()
            self.ui.initial = snapshot(**changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'not_ready'):
                self.run_ui()
            self.assertEqual(self.ui.actions, ['activate'])

    def test_placeholder_text_with_enabled_send_is_not_empty(self):
        self.ui.initial = snapshot(draft_empty=True, send_enabled=True)
        with self.assertRaisesRegex(ValueError, 'existing_draft'):
            self.run_ui()
        self.assertEqual(self.ui.actions, ['activate'])

    def test_composed_message_mismatch_never_sends(self):
        self.ui.composed = snapshot(send_enabled=True, draft_empty=False, draft_sha256='0' * 64)
        with self.assertRaisesRegex(ValueError, 'message_changed'):
            self.run_ui()
        self.assertNotIn('send', self.ui.actions)
        self.assertTrue((self.root / 'dispatch-claim.json').exists())

    def test_home_page_must_be_verified_before_composing(self):
        self.ui.wait_home = lambda: snapshot(home=False)
        with self.assertRaisesRegex(ValueError, 'new_task_not_verified'):
            self.run_ui()
        self.assertEqual(self.ui.actions, ['activate', 'new_task'])

    def test_send_exception_keeps_claim_and_never_retries(self):
        self.ui.fail_send = True
        with self.assertRaises(TimeoutError):
            self.run_ui()
        self.assertTrue((self.journal / '04-send-intent.json').exists())
        with self.assertRaisesRegex(ValueError, 'already_claimed'):
            self.run_ui()
        self.assertEqual(self.ui.actions.count('send'), 1)

    def test_ambiguous_or_missing_echo_is_unknown_not_submitted(self):
        self.ui.echo_count = 2
        with self.assertRaisesRegex(ValueError, 'outcome_unknown'):
            self.run_ui()
        self.assertFalse((self.root / 'desktop-result.json').exists())
        self.assertEqual(self.store.inspect(self.task)['status'], 'awaiting_verified_result')

    def test_ui_result_tampering_is_rejected(self):
        self.run_ui()
        path = self.root / 'desktop-result.json'
        result = json.loads(path.read_text('utf-8'))
        result['message_sha256'] = '0' * 64
        path.write_text(json.dumps(result), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'desktop_result_changed'):
            self.store.inspect(self.task)

    def test_read_restore_does_not_repeat_ui_actions(self):
        self.run_ui()
        for _ in range(3):
            self.assertEqual(WorkBuddyStore(self.store.base).inspect(self.task)['status'], 'submitted_desktop')
        self.assertEqual(self.ui.actions.count('send'), 1)

    def test_old_assisted_task_does_not_become_auto_dispatchable(self):
        self.store.stage_desktop(self.task)
        with self.assertRaisesRegex(ValueError, 'already_claimed'):
            self.run_ui()
        self.assertEqual(self.ui.actions, [])

    def test_task_changes_after_compose_prevent_send(self):
        original = self.ui.wait_composed
        def changed(message):
            path = self.root / 'task.json'
            path.write_text('{}', encoding='utf-8')
            return original(message)
        self.ui.wait_composed = changed
        with self.assertRaises(ValueError):
            self.run_ui()
        self.assertNotIn('send', self.ui.actions)

    def test_single_line_message_preserves_task_and_receipt_identifiers(self):
        value = desktop_message(self.store, self.task)
        self.assertNotIn('\n', value)
        self.assertTrue(value.startswith('Jarvis外包任务 ' + self.task))
        self.assertIn(json.loads((self.root / 'submission.json').read_text())['task_sha256'], value)

    def test_cancelled_result_wait_does_not_submit(self):
        import threading
        stop = threading.Event()
        stop.set()
        with self.assertRaisesRegex(ValueError, 'wait_cancelled'):
            wait_and_collect(self.store, self.task, stop_event=stop)
        self.assertFalse((self.root / 'dispatch-claim.json').exists())

    def test_read_only_acknowledgement_never_repeats_send(self):
        self.ui.echo_count = 0
        with self.assertRaises(ValueError):
            self.run_ui()
        self.ui.echo_count = 1
        before = list(self.ui.actions)
        acknowledge(self.store, self.task, self.ui)
        self.assertEqual(self.ui.actions, before)
        self.assertEqual(self.store.inspect(self.task)['status'], 'submitted_desktop')

    def test_offscreen_posted_message_and_busy_placeholder_remain_readable(self):
        from types import SimpleNamespace as NS
        from agent_service.workbuddy_desktop_native import NativeUI, PLACEHOLDER
        message = desktop_message(self.store, self.task)
        class Node:
            def __init__(self, kind, name='', *, visible=True, children=()):
                self.ControlTypeName, self.Name = kind, name
                self.IsOffscreen, self.IsPassword = not visible, False
                self.IsEnabled = True
                self.Element = NS(CurrentIsKeyboardFocusable=kind == 'EditControl',
                                  CurrentFrameworkId='Chrome', CurrentAriaRole='textbox')
                self.BoundingRectangle = NS(left=10, top=10, right=200, bottom=60)
                self.children = children
            def GetChildren(self):
                return self.children
            def GetRuntimeId(self):
                return [id(self)]
            def GetPattern(self, _):
                return NS(IsReadOnly=False, Value='\ufeff ' + PLACEHOLDER)
        root = Node('WindowControl', children=[Node('EditControl'), Node('ButtonControl', '停止'),
                                              Node('TextControl', message, visible=False)])
        ui = NativeUI.__new__(NativeUI)
        ui.hwnd, ui.message, ui.check = 1, message, lambda: None
        ui.uia = NS(ControlFromHandle=lambda _: root, PatternId=NS(ValuePattern=1, TextPattern=2))
        state = ui.snapshot()
        self.assertTrue(state['busy'])
        self.assertTrue(state['draft_empty'])
        self.assertEqual(state['echo_count'], 1)


if __name__ == '__main__':
    unittest.main()
