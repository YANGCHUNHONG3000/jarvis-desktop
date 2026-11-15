"""Bounded read retries; routed Edge is offline evidence, never live-site evidence."""
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error, ElementHandle

from test_browser_github import github_fixture, config as edge_config
from test_github_resume_adapter import offline, config, cursor


def destroyed():
    return Error('Execution context was destroyed, most likely because of a navigation')


def assert_quiet(snapshot):
    assert snapshot['text'] == ''
    assert snapshot['actions'] == []
    assert not snapshot['checks']['goal_met']
    assert not snapshot['discovery']['query_verified']
    assert not snapshot['discovery']['repository_verified']


def test_real_edge_enter_context_retry_never_replays_search(github_fixture, monkeypatch):
    monkeypatch.setattr('agent_service.research._public_search_proxy', lambda:None)
    session = github_fixture(edge_config())
    try:
        # Open and fill through the actual Edge dispatch implementation.
        for _ in range(2):
            assert session.execute(session.observe()['actions'][0])['ok']
        action = session.observe()['actions'][0]
        assert action['kind'] == 'browser_click'
        press = ElementHandle.press
        challenge = session._challenge
        state = {'press':0, 'armed':False, 'errors':0}
        def once_press(handle, *args, **kwargs):
            state['press'] += 1
            result = press(handle, *args, **kwargs)
            state['armed'] = True
            return result
        def once_challenge():
            if state['armed']:
                state['armed'] = False
                state['errors'] += 1
                raise destroyed()
            return challenge()
        monkeypatch.setattr(ElementHandle, 'press', once_press)
        monkeypatch.setattr(session, '_challenge', once_challenge)
        result = session.execute(action)
        assert result['ok'] and result['code'] == 'browser_github_search_submitted'
        assert result['observation']['discovery']['query_verified']
        assert result['observation']['discovery']['observation_retries'] == 1
        assert state == {'press':1, 'armed':False, 'errors':1}
        searches = [(method,url) for method,url,_ in session.requests if '/search?' in url]
        assert len(searches) == 1 and searches[0][0] == 'GET'
        assert len(session.requests) == 2
    finally:
        session.close()


def test_three_context_failures_lock_and_stop_all_reads(offline, monkeypatch):
    session = offline.session(config(), resume=cursor(config(), 'repository_opened'))
    calls = []
    def unavailable():
        calls.append(True)
        raise destroyed()
    monkeypatch.setattr(session, '_challenge', unavailable)
    snapshot = session.observe()
    assert snapshot['locked'] and len(calls) == 3
    assert snapshot['discovery']['observation_retries'] == 2
    assert snapshot['discovery']['last_observation_error'] == 'document_context_changed'
    assert_quiet(snapshot)
    monkeypatch.setattr(session.page.__class__, 'url', property(lambda self:pytest.fail('locked URL read')))
    monkeypatch.setattr(session, '_dom', lambda:pytest.fail('locked DOM read'))
    assert_quiet(session.observe())
    assert len(calls) == 3
    result = session._result('verified', 'synthetic_verified')
    assert result['state'] == 'unknown' and not result['ok']


@pytest.mark.parametrize('failure', [ValueError('unexpected'), Error('Target page, context or browser has been closed')])
def test_non_whitelisted_error_locks_without_retry(offline, monkeypatch, failure):
    session = offline.session(config())
    calls = []
    def unavailable():
        calls.append(True)
        raise failure
    monkeypatch.setattr(session, '_challenge', unavailable)
    snapshot = session.observe()
    assert snapshot['locked'] and len(calls) == 1
    assert snapshot['discovery']['observation_retries'] == 0
    assert snapshot['discovery']['last_observation_error'] == 'observation_failed'
    assert_quiet(snapshot)


def setup_dispatch(session, monkeypatch, *, identity_failure=False, dispatch_failure=False):
    original_dom = session._dom
    counts = {'dispatch':0, 'dom':0}
    def dom():
        counts['dom'] += 1
        value = original_dom()
        if identity_failure:
            session.registry = SimpleNamespace(evaluate=lambda *args:(_ for _ in ()).throw(destroyed()))
        else:
            session.registry = SimpleNamespace(evaluate=lambda *args:2)
        return value
    def fill(*args, **kwargs):
        counts['dispatch'] += 1
        if dispatch_failure:
            raise destroyed()
    handle = SimpleNamespace(evaluate=lambda *args:True, fill=fill,
                             input_value=lambda:session.config['query'])
    monkeypatch.setattr(session, '_dom', dom)
    monkeypatch.setattr(session.page, 'locator', lambda *args:SimpleNamespace(element_handle=lambda **kwargs:handle), raising=False)
    return counts


def test_dispatch_error_is_unknown_without_post_dispatch_reads_or_replay(offline, monkeypatch):
    session = offline.session(config())
    counts = setup_dispatch(session, monkeypatch, dispatch_failure=True)
    action = session.observe()['actions'][0]
    before = counts['dom']
    result = session.execute(action)
    assert result['state'] == 'unknown' and result['code'] == 'browser_effect_unknown'
    assert counts['dispatch'] == 1 and counts['dom'] == before + 1
    assert_quiet(result['observation'])
    session.observe()
    session.execute(action)
    assert counts['dispatch'] == 1 and counts['dom'] == before + 1


def test_predispatch_identity_error_is_stale_with_zero_dispatch(offline, monkeypatch):
    session = offline.session(config())
    counts = setup_dispatch(session, monkeypatch, identity_failure=True)
    action = session.observe()['actions'][0]
    result = session.execute(action)
    assert result['code'] == 'browser_action_stale'
    assert result['verification']['effect_dispatched'] is False
    assert counts['dispatch'] == 0 and not session.locked


@pytest.mark.parametrize('human', ['manual', 'human_needed'])
def test_retry_stops_before_dom_when_human_takes_ownership(offline, monkeypatch, human):
    session = offline.session(config())
    calls = []
    def challenge():
        calls.append(True)
        setattr(session, human, True)
        raise destroyed()
    monkeypatch.setattr(session, '_challenge', challenge)
    monkeypatch.setattr(session, '_dom', lambda:pytest.fail('human DOM read'))
    snapshot = session.observe()
    assert snapshot['human_required'] and not snapshot['locked']
    assert_quiet(snapshot)
    monkeypatch.setattr(session.page.__class__, 'url', property(lambda self:pytest.fail('human URL read')))
    assert_quiet(session.observe())
    assert len(calls) == 1


@pytest.mark.parametrize('change', ['url', 'epoch'])
def test_document_change_reobserves_and_old_action_is_stale(offline, monkeypatch, change):
    session = offline.session(config())
    old = session.observe()['actions'][0]
    original_dom = session._dom
    calls = []
    def moving_dom():
        snapshot = original_dom()
        calls.append(True)
        if len(calls) == 1:
            if change == 'url':
                session.page._url = cursor(config())['url']
            else:
                session._navigated(session.page.main_frame)
        return snapshot
    monkeypatch.setattr(session, '_dom', moving_dom)
    monkeypatch.setattr(session.page, 'locator', lambda *args:pytest.fail('stale action dispatched'), raising=False)
    fresh = session.observe()
    assert len(calls) == 2 and not fresh['locked']
    assert fresh['discovery']['observation_retries'] == 1
    assert fresh['discovery']['last_observation_error'] == 'document_changed'
    result = session.execute(old)
    assert result['code'] == 'browser_action_stale'
    assert result['verification']['effect_dispatched'] is False
