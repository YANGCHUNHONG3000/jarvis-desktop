import concurrent.futures
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from agent_service.workbuddy_bridge import WorkBuddyStore, encoded


class WorkBuddyBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = WorkBuddyStore(self.root / 'tasks')
        source = self.root / 'input.txt'
        source.write_text('独立测试资料', encoding='utf-8')
        self.state = self.store.prepare('请整理资料成报告', [source])
        self.task_id = self.state['id']
        self.task_root = Path(self.state['root'])

    def finish(self, relative='outputs/report.md'):
        self.store.stage_desktop(self.task_id)
        data = '# 报告\n测试成果。'.encode('utf-8')
        (self.task_root / relative).write_bytes(data)
        submission = json.loads((self.task_root / 'submission.json').read_text('utf-8'))
        receipt = {'schema': 1, 'task_id': self.task_id,
                   'request_sha256': submission['task_sha256'], 'status': 'completed',
                   'artifacts': [{'path': relative, 'sha256': hashlib.sha256(data).hexdigest()}]}
        (self.task_root / 'workbuddy-result.json').write_bytes(encoded(receipt))
        return receipt

    def rewrite_receipt(self, receipt):
        (self.task_root / 'workbuddy-result.json').write_bytes(encoded(receipt))

    def test_read_restore_does_not_dispatch(self):
        for _ in range(3):
            restored = WorkBuddyStore(self.store.base).inspect(self.task_id)
            self.assertEqual(restored['status'], 'prepared')
        self.assertFalse((self.task_root / 'dispatch-claim.json').exists())

    def test_dispatch_claim_is_exclusive_across_threads(self):
        def claim(_):
            try:
                self.store.stage_desktop(self.task_id)
                return True
            except FileExistsError:
                return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(claim, range(2))), [False, True])

    def test_unknown_post_never_replayed(self):
        class Client:
            posts = 0
            def request(client, method='GET', **kwargs):
                if method == 'GET':
                    return {'online': True}
                client.posts += 1
                raise TimeoutError('unknown')
        client = Client()
        with self.assertRaises(TimeoutError):
            self.store.dispatch(self.task_id, client)
        with self.assertRaises(FileExistsError):
            self.store.dispatch(self.task_id, client)
        self.assertEqual(client.posts, 1)
        self.assertEqual(self.store.inspect(self.task_id)['status'], 'awaiting_verified_result')

    def test_offline_does_not_consume_claim(self):
        class Offline:
            def request(self):
                return {'online': False}
        with self.assertRaisesRegex(ValueError, 'offline'):
            self.store.dispatch(self.task_id, Offline())
        self.assertFalse((self.task_root / 'dispatch-claim.json').exists())

    def test_successful_api_message_retained(self):
        class Client:
            def request(self, method='GET', **kwargs):
                return {'online': True} if method == 'GET' else {'message_id': 'msg-test'}
        self.assertEqual(self.store.dispatch(self.task_id, Client())['status'], 'submitted')
        self.assertEqual(json.loads((self.task_root / 'dispatch-result.json').read_text())['message_id'], 'msg-test')

    def test_input_change_blocks_dispatch(self):
        (self.task_root / 'inputs/1.txt').write_text('变动', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'input_changed'):
            self.store.stage_desktop(self.task_id)
        self.assertFalse((self.task_root / 'dispatch-claim.json').exists())

    def test_request_change_blocks_dispatch(self):
        request = json.loads((self.task_root / 'task.json').read_text('utf-8'))
        request['instruction'] = '被替换'
        (self.task_root / 'task.json').write_bytes(encoded(request))
        with self.assertRaisesRegex(ValueError, 'submission_changed'):
            self.store.stage_desktop(self.task_id)

    def test_receipt_from_another_task_rejected(self):
        receipt = self.finish()
        receipt['task_id'] = '0' * 32
        self.rewrite_receipt(receipt)
        with self.assertRaisesRegex(ValueError, 'receipt_invalid'):
            self.store.collect(self.task_id)

    def test_receipt_without_dispatch_claim_rejected(self):
        self.finish()
        (self.task_root / 'dispatch-claim.json').unlink()
        with self.assertRaisesRegex(ValueError, 'missing_claim'):
            self.store.collect(self.task_id)

    def test_unverified_or_changed_output_is_not_collected(self):
        self.finish()
        (self.task_root / 'outputs/report.md').write_text('被替换', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            self.store.collect(self.task_id)
        self.assertFalse((self.task_root / 'collection.json').exists())

    def test_path_traversal_and_alternate_stream_rejected(self):
        receipt = self.finish()
        for relative in ('outputs/../input.txt', '../input.txt', 'outputs/a.txt:stream',
                         'outputs/a\\b.md', 'outputs/.hidden.md', 'outputs/tool.exe'):
            receipt['artifacts'][0]['path'] = relative
            self.rewrite_receipt(receipt)
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.store.collect(self.task_id)

    def test_duplicate_artifact_rejected(self):
        receipt = self.finish()
        receipt['artifacts'] *= 2
        self.rewrite_receipt(receipt)
        with self.assertRaisesRegex(ValueError, 'path_invalid'):
            self.store.collect(self.task_id)

    def test_collect_is_idempotent_and_restorable(self):
        self.finish()
        self.assertEqual(self.store.collect(self.task_id)['status'], 'collected')
        receipt_bytes = (self.task_root / 'collection.json').read_bytes()
        self.assertEqual(WorkBuddyStore(self.store.base).collect(self.task_id)['status'], 'collected')
        self.assertEqual(receipt_bytes, (self.task_root / 'collection.json').read_bytes())
        self.assertEqual((self.task_root / 'outputs/report.md').read_bytes(),
                         (self.task_root / 'collected/report.md').read_bytes())

    def test_changed_collected_copy_rejected(self):
        self.finish()
        self.store.collect(self.task_id)
        (self.task_root / 'collected/report.md').write_text('改动', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'collected_artifact_changed'):
            self.store.inspect(self.task_id)

    def test_collection_does_not_overwrite_conflicting_copy(self):
        self.finish()
        (self.task_root / 'collected').mkdir()
        copy = self.task_root / 'collected/report.md'
        copy.write_text('保留', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'collection_conflict'):
            self.store.collect(self.task_id)
        self.assertEqual(copy.read_text('utf-8'), '保留')

    def test_hardlink_output_rejected(self):
        self.finish()
        import os
        os.link(self.task_root / 'outputs/report.md', self.root / 'hardlink.md')
        with self.assertRaisesRegex(ValueError, 'file_invalid'):
            self.store.collect(self.task_id)

    def test_missing_receipt_is_pending_not_success(self):
        self.store.stage_desktop(self.task_id)
        with self.assertRaisesRegex(ValueError, 'no_verified_result'):
            self.store.collect(self.task_id)

    def test_task_id_escape_rejected(self):
        with self.assertRaisesRegex(ValueError, 'task_id_invalid'):
            self.store.inspect('../input')


if __name__ == '__main__':
    unittest.main()
