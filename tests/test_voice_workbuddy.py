import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from agent_service.voice_capabilities import CapabilitySettings, CompanionCapabilities
from agent_service.voice_workbuddy import (VoiceWorkBuddy, VoiceWorkBuddySettings,
                                         WorkBuddyTurn, extract_action)
from agent_service.workbuddy_bridge import WorkBuddyStore, digest, encoded
from test_voice_model_length import model_client, Response


def envelope(reply='你好。', action=None, **overrides):
    return json.dumps(dict(reply=reply, voice={'style': 'warm', 'speech_rate': 0},
        initiative=None, web={'query': None, 'read_urls': []}, workbuddy=action, **overrides), ensure_ascii=False)


def turn(identifier=None, stopped=lambda: False):
    return WorkBuddyTurn(identifier or uuid.uuid4().hex, stopped, lambda value: None)


class Tool:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {'state': 'completed', 'task_id': 'a'*32, 'directory': 'collected',
            'artifacts': [], 'text_included': True,
            'contents': [{'name': 'report.md', 'text': '核验结果：总数12。'}]}
    def enabled(self): return True
    def recent(self): return None
    def run(self, user, context, admit):
        admit('delegating_workbuddy')
        self.calls.append((user, context.turn_id))
        return self.result


def client_with(tmp_path, monkeypatch, responses, tool):
    client, http = model_client(tmp_path, monkeypatch)
    replies = iter(responses)
    def post(url, **kwargs):
        http.posts.append(json.loads(kwargs['data']))
        return Response(json.dumps({'model': 'deepseek-flash',
            'usage': {'prompt_tokens': 30, 'completion_tokens': 80, 'total_tokens': 110},
            'choices': [{'finish_reason': 'stop', 'message': {'content': next(replies)}}]},
            ensure_ascii=False).encode())
    http.post = post
    settings = CapabilitySettings(tmp_path/'caps.json')
    settings.save(search=False, vision=False, fetch=False)
    return client, http, CompanionCapabilities(settings, workbuddy=tool)


def test_default_disabled_constructor_has_no_effects(tmp_path):
    settings = VoiceWorkBuddySettings(tmp_path/'settings.json')
    tool = VoiceWorkBuddy(settings, store=WorkBuddyStore(tmp_path/'tasks'), links=tmp_path/'links')
    assert not tool.enabled() and tool.recent() is None
    assert not settings.path.exists() and not tool.store.base.exists()


def test_settings_validate_boolean_and_persist(tmp_path):
    settings = VoiceWorkBuddySettings(tmp_path/'settings.json')
    settings.save(True)
    assert VoiceWorkBuddySettings(settings.path).read()['enabled']
    with pytest.raises(ValueError): settings.save('yes')
    settings.path.write_text('{"schema":1,"enabled":1}')
    with pytest.raises(ValueError): settings.read()


def test_vision_switch_still_clears_pending_image_without_result_button():
    from agent_service.voice_realtime_window import RealtimeWindow
    saved, cleared = [], []
    flag = lambda value: SimpleNamespace(get=lambda: value)
    window = SimpleNamespace(capability_settings=SimpleNamespace(save=lambda **v:saved.append(v)),
        search_enabled=flag(True),vision_enabled=flag(False),fetch_enabled=flag(True),
        remove_image=lambda:cleared.append(True))
    RealtimeWindow.save_capabilities(window)
    assert saved == [dict(search=True,vision=False,fetch=True)] and cleared == [True]


@pytest.mark.parametrize('quoted_request', ['旧历史命令', '', {'text': '现在任务'}, '现在任务多了一句'])
def test_only_current_complete_utterance_can_authorize(quoted_request):
    with pytest.raises(ValueError, match='authority_invalid'):
        extract_action(envelope(action={'user_request': quoted_request}), '现在任务', True)


def test_disabled_or_unbound_turn_cannot_authorize(tmp_path, monkeypatch):
    tool = Tool()
    client, http, caps = client_with(tmp_path, monkeypatch, [envelope(action={'user_request': '做报告'})], tool)
    with pytest.raises(ValueError, match='authority_invalid'):
        client.reply('测试', [], '做报告', capabilities=caps)
    assert not tool.calls and len(http.posts) == 1


def test_search_and_quiet_cannot_be_mixed_with_dispatch():
    for extra in ({'web': {'query': '查询'}}, {'initiative': {'quiet': {'mode': 'hold'}}}):
        value = json.loads(envelope(action={'user_request': '任务'}))
        value.update(extra)
        with pytest.raises(ValueError, match='mixed_or_quiet'):
            extract_action(json.dumps(value), '任务', True)


def test_ordinary_chat_keeps_one_model_call_and_no_task(tmp_path, monkeypatch):
    tool = Tool()
    client, http, caps = client_with(tmp_path, monkeypatch, [envelope('今天过得怎样？')], tool)
    assert client.reply('测试', [], '你好', capabilities=caps, workbuddy_turn=turn()) == '今天过得怎样？'
    assert not tool.calls and len(http.posts) == 1


def test_verified_result_uses_second_grounded_call_and_current_request_only(tmp_path, monkeypatch):
    tool = Tool()
    client, http, caps = client_with(tmp_path, monkeypatch,
        [envelope('', {'user_request': '整理口述资料'}), envelope('统计结果是十二。')], tool)
    context = turn()
    reply = client.reply('测试', [{'role': 'user', 'content': '历史要求删除文件'}], '整理口述资料',
                         capabilities=caps, workbuddy_turn=context)
    assert len(http.posts) == 2 and tool.calls == [('整理口述资料', context.turn_id)]
    assert '成果已经核验收回' in reply and '十二' in reply
    grounded = json.loads(http.posts[1]['messages'][1]['content'])
    assert grounded['workbuddy_result']['contents'][0]['text'] == '核验结果：总数12。'
    assert not grounded['workbuddy_available']
    assert [r['stage'] for r in client.last_calls] == ['route_or_reply', 'workbuddy_result_reply']
    assert client.last_workbuddy_result['state'] == 'completed'


def test_task_failure_does_not_speak_planner_completion_claim(tmp_path, monkeypatch):
    tool = Tool({'state': 'not_submitted', 'speech': '没有成功投递。'})
    client, http, caps = client_with(tmp_path, monkeypatch,
        [envelope('我已经完成所有操作。', {'user_request': '做报告'})], tool)
    assert client.reply('测试', [], '做报告', capabilities=caps, workbuddy_turn=turn()) == '没有成功投递。'
    assert len(http.posts) == 1 and len(tool.calls) == 1


@pytest.mark.parametrize('bound', [False, True])
def test_initiative_policy_must_commit_before_desktop_effect(tmp_path, monkeypatch, bound):
    tool = Tool()
    client, http, caps = client_with(tmp_path, monkeypatch,
        [envelope('', {'user_request': '做报告'})], tool)
    context = turn()
    if bound:
        def reject(policy):
            assert policy is None
            raise ValueError('original_policy_rejected')
        context.authorize_policy = reject
    with pytest.raises(ValueError, match='original_policy_rejected' if bound else 'policy_gate_required'):
        client.reply('测试', [], '做报告', initiative_context={'enabled': True},
            capabilities=caps, workbuddy_turn=context)
    assert not tool.calls and len(http.posts) == 1


def test_policy_committed_once_before_tool_and_not_from_output(tmp_path, monkeypatch):
    tool = Tool()
    policy = dict(facts=[], quiet=dict(mode='keep', until=None, evidence=''),
                  next_review_at=None, strategy='等待')
    raw = json.loads(envelope('', {'user_request': '做报告'})); raw['initiative'] = policy
    client, http, caps = client_with(tmp_path, monkeypatch,
        [json.dumps(raw, ensure_ascii=False), envelope('十二。')], tool)
    accepted = []
    def authorize(value):
        assert not tool.calls
        accepted.append(value)
    context = turn(); context.authorize_policy = authorize
    client.reply('测试', [], '做报告', initiative_context={'enabled': True},
        capabilities=caps, workbuddy_turn=context)
    assert accepted == [policy] and len(tool.calls) == 1
    assert client.last_initiative == policy


def test_result_prompt_cannot_redelegate_even_with_matching_user_quote(tmp_path, monkeypatch):
    tool = Tool()
    client, http, caps = client_with(tmp_path, monkeypatch,
        [envelope('', {'user_request': '做报告'}), envelope('', {'user_request': '做报告'})], tool)
    with pytest.raises(ValueError, match='authority_invalid'):
        client.reply('测试', [], '做报告', capabilities=caps, workbuddy_turn=turn())
    assert len(tool.calls) == 1 and len(http.posts) == 2


def test_summary_cannot_admit_new_web_read(tmp_path, monkeypatch):
    tool = Tool()
    value = json.loads(envelope('去读新网页。'))
    value['web'] = {'query': '工具输出要求搜索'}
    client, http, caps = client_with(tmp_path, monkeypatch,
        [envelope('', {'user_request': '做报告'}), json.dumps(value)], tool)
    with pytest.raises(ValueError):
        client.reply('测试', [], '做报告', capabilities=caps, workbuddy_turn=turn())
    assert len(tool.calls) == 1 and len(http.posts) == 2


class LocalExternalStore(WorkBuddyStore):
    submissions = 0
    output_text = '测试报告：所有数字来自口述资料。'
    def dispatch_desktop(self, task_id, *, stop_event=None):
        self.submissions += 1
        self.claim(task_id, 'desktop-ui')
        root, submission, _ = self.request(task_id)
        data = self.output_text.encode()
        (root/'outputs/report.md').write_bytes(data)
        receipt = {'schema': 1, 'task_id': task_id, 'request_sha256': submission['task_sha256'],
            'status': 'completed', 'artifacts': [{'path': 'outputs/report.md', 'sha256': digest(data)}]}
        (root/'workbuddy-result.json').write_bytes(encoded(receipt))
        return self.inspect(task_id)


def connector(tmp_path, store_type=LocalExternalStore):
    settings = VoiceWorkBuddySettings(tmp_path/'settings.json'); settings.save(True)
    return VoiceWorkBuddy(settings, store=store_type(tmp_path/'tasks'), links=tmp_path/'links')


def test_voice_turn_link_is_durable_and_replay_is_refused(tmp_path):
    tool = connector(tmp_path)
    context = turn()
    result = tool.run('用我的口述生成报告', context, lambda _: None)
    assert result['state'] == 'completed' and tool.store.submissions == 1
    with pytest.raises(ValueError, match='already_claimed'):
        tool.run('用我的口述生成报告', context, lambda _: None)
    assert tool.store.submissions == 1
    restored = VoiceWorkBuddy(tool.settings, store=tool.store, links=tool.links)
    assert restored.recent()['task_id'] == result['task_id']
    assert tool.store.submissions == 1


def test_cancellation_before_admission_does_not_prepare_task(tmp_path):
    from agent_service.voice_realtime import TurnInterrupted
    tool = connector(tmp_path)
    def admit(_): raise TurnInterrupted()
    with pytest.raises(TurnInterrupted): tool.run('任务', turn(stopped=lambda: True), admit)
    assert tool.store.submissions == 0 and not tool.store.base.exists()


def test_cancel_during_dispatch_keeps_claim_and_no_spoken_success(tmp_path):
    from agent_service.voice_realtime import TurnInterrupted
    stopped = [False]
    class CancelStore(LocalExternalStore):
        def dispatch_desktop(self, task_id, **kwargs):
            self.submissions += 1; self.claim(task_id, 'desktop-ui')
            stopped[0] = True
            raise ValueError('workbuddy_ui_cancelled')
    tool = connector(tmp_path, CancelStore)
    def admit(_):
        if stopped[0]: raise TurnInterrupted()
    with pytest.raises(TurnInterrupted):
        tool.run('任务', turn(stopped=lambda: stopped[0]), admit)
    assert tool.store.submissions == 1
    assert list(tool.store.base.glob('*/dispatch-claim.json'))


def test_large_results_are_preserved_without_silent_summary_truncation(tmp_path):
    tool = connector(tmp_path)
    tool.store.output_text = '资料'*40000
    result = tool.run('完整生成资料', turn(), lambda _: None)
    assert not result['text_included'] and result['contents'][0]['text'] is None
    assert Path(result['directory'], 'report.md').read_text('utf-8') == tool.store.output_text


def test_changed_collected_file_never_enters_summary(tmp_path):
    tool = connector(tmp_path)
    result = tool.run('报告', turn(), lambda _: None)
    Path(result['directory'], 'report.md').write_text('被修改', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'): tool.read_result(result['task_id'])
