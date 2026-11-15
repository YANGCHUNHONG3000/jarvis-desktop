from copy import deepcopy
from datetime import datetime,timezone,timedelta
import json
import threading
import time
import pytest

from agent_service.voice_initiative import InitiativeStore,VoiceInitiative,DateWake,quiet_now,initiative_readiness
from agent_service.voice_initiative_policy import feedback,decision,parse_reply

NOW=datetime(2026,11,14,17,tzinfo=timezone(timedelta(hours=8))).timestamp()
PERSONA={'styles':{'warm':'温暖','cheerful':'轻快'}}
def stamp(delta=60):return datetime.fromtimestamp(NOW+delta,timezone(timedelta(hours=8))).isoformat()
def control(**kwargs):
    return dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=stamp(),strategy='按用户需要联系',**kwargs)
def answer(action='wait',**kwargs):
    value=dict(action=action,reason='按用户刚才的意愿',next_review_at=stamp(123),speech='有空聊聊吗？' if action=='speak' else '',
        style='warm',speech_rate=0,source_ids=[]);value.update(kwargs);return value


class Wake:
    def __init__(self,callback):self.callback=callback;self.armed=None;self.closed=False
    def arm(self,at,revision):self.armed=(at,revision) if at is not None else None
    def fire(self):
        if self.armed:
            _,revision=self.armed;self.armed=None;self.callback(revision)
    def close(self):self.closed=True


def service(tmp_path,*,enabled=True,output=None,hook=lambda:None):
    calls=[]
    class Model:
        last_call={'state':'settled','reservation_id':'fixture'}
        def __init__(self,**kwargs):pass
        def decide_initiative(self,state,history,persona,**kwargs):
            calls.append(deepcopy(state));hook();return deepcopy(output or answer())
        def close(self):pass
    store=InitiativeStore(tmp_path/'strategy.sqlite3',clock=lambda:NOW)
    if enabled:store.enable(True)
    agent=VoiceInitiative(store=store,model_factory=Model,scheduler_factory=Wake,clock=lambda:NOW,
                          memory_directory=tmp_path/'memory')
    return agent,calls


def review(agent):
    agent.scheduler.fire();assert agent.poll([],PERSONA) is None
    assert agent.worker is not None;agent.worker.join(2);assert not agent.busy
    return agent.poll([],PERSONA)


def test_no_calls_before_start_or_without_opt_in(tmp_path):
    agent,calls=service(tmp_path,enabled=False)
    assert agent.poll([],PERSONA) is None and not calls and agent.scheduler is None
    agent.start();assert agent.scheduler is None and not calls
    agent.close()


def test_readiness_does_not_create_profile_or_start_scheduler(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    value=initiative_readiness()
    assert not value['enabled'] and not value['ready'] and value['paid_calls']==0
    assert list(tmp_path.iterdir())==[]


def test_model_chosen_time_arms_single_review_and_wait_is_silent(tmp_path):
    agent,calls=service(tmp_path,output=answer(next_review_at=stamp(739)))
    agent.start()
    try:
        assert review(agent) is None and len(calls)==1
        assert agent.scheduler.armed[0]==NOW+739
        assert agent.store.read()['next_review_at']==stamp(739)
    finally:agent.close()


def test_future_strategy_survives_restart_as_review_without_replaying_speech(tmp_path):
    agent,_=service(tmp_path,output=answer('speak'));agent.start();ready=review(agent)
    # A ready but unplayed speech is not a persisted autoplay item.
    agent.close()
    resumed,calls=service(tmp_path,enabled=False);resumed.start()
    assert resumed.scheduler.armed[0]==NOW+123 and not calls
    assert resumed.ready.empty()
    resumed.close()


def test_one_contact_only_null_strategy_is_not_restarted_as_a_new_contact(tmp_path):
    agent,_=service(tmp_path,output=answer('speak',next_review_at=None));agent.start();ready=review(agent)
    assert agent.claim(ready);agent.delivered(ready,True,False);agent.close()
    resumed,calls=service(tmp_path,enabled=False);resumed.start()
    assert resumed.scheduler.armed is None and not calls
    resumed.close()


def test_explicit_reenable_or_resume_allows_new_review_after_model_chose_null(tmp_path):
    agent,_=service(tmp_path,output=answer(next_review_at=None));agent.start();review(agent);agent.close()
    agent,_=service(tmp_path,enabled=False)
    agent.store.resume();agent.start()
    assert agent.scheduler.armed[0]==NOW
    agent.close()


def test_ready_contact_claim_is_exactly_once_and_has_outcome(tmp_path):
    agent,calls=service(tmp_path,output=answer('speak'))
    agent.start()
    try:
        ready=review(agent);assert ready and len(calls)==1
        assert agent.claim(ready) is True and agent.claim(ready) is False
        agent.delivered(ready,True,False)
        assert agent.context()['outcomes'][-1]['completed'] is True
        assert agent.context()['outcomes'][-1]['user_returned'] is False
    finally:agent.close()


def test_quiet_supersedes_already_generated_speech_and_persists(tmp_path):
    agent,_=service(tmp_path,output=answer('speak'));agent.start()
    ready=review(agent);agent.hush()
    assert not agent.claim(ready) and agent.scheduler.armed is None
    agent.close()
    second,calls=service(tmp_path,enabled=False);second.start()
    assert second.context()['quiet_active'] and second.scheduler.armed is None and not calls
    second.close()


def test_question_does_not_lift_quiet_but_explicit_resume_does(tmp_path):
    agent,_=service(tmp_path);agent.start();agent.hush()
    revision,stop=agent.observe_user('现在几点？','question')
    assert not stop
    assert agent.apply_feedback(control(),'现在几点？','question',revision) is False
    assert agent.context()['quiet_active'] and agent.scheduler.armed is None
    revision,_=agent.observe_user('现在可以主动陪我聊天了','resume')
    value=control();value['quiet']=dict(mode='resume',until=None,evidence='现在可以主动陪我聊天了')
    agent.apply_feedback(value,'现在可以主动陪我聊天了','resume',revision)
    assert not agent.context()['quiet_active'] and agent.scheduler.armed is not None
    agent.close()


@pytest.mark.parametrize('text,quiet',[('别打扰我',True),('让我静静。',True),('我想一个人待着',True),
    ('如果别人说别打扰我怎么办',False),('我没说别打扰我',False),('你之前说“别打扰我”是什么意思',False)])
def test_immediate_quiet_commands_do_not_match_quoted_or_negated_phrases(tmp_path,text,quiet):
    agent,_=service(tmp_path);agent.start()
    _,actual=agent.observe_user(text,'turn');assert actual==quiet
    agent.close()


def test_profile_facts_need_current_user_quote_and_replace_with_provenance(tmp_path):
    agent,_=service(tmp_path);text='我是70岁的老人，我喜欢晚饭后散步。'
    revision,_=agent.observe_user(text,'one')
    item=dict(key='散步习惯',value='晚饭后散步',kind='routine',evidence='我喜欢晚饭后散步',expires_at=None)
    value=control();value['facts']=[item];agent.apply_feedback(value,text,'one',revision)
    facts=agent.context()['facts'];assert len(facts)==1 and next(iter(facts.values()))['turn_id']=='one'
    assert not any(f['kind']=='reminder' for f in facts.values())
    bad=deepcopy(value);bad['facts'][0]['evidence']='每天早上吃降压药'
    with pytest.raises(ValueError):feedback(bad,text,NOW)
    revision,_=agent.observe_user('我改成午饭后散步','two')
    value['facts']=[dict(item,value='午饭后散步',evidence='我改成午饭后散步')]
    agent.apply_feedback(value,'我改成午饭后散步','two',revision)
    facts=agent.context()['facts'];assert len(facts)==1 and next(iter(facts.values()))['turn_id']=='two'
    agent.close()


def test_completed_item_replaces_same_key_but_keeps_original_audit_and_source(tmp_path):
    agent,_=service(tmp_path)
    first='请明天下午提醒我面试。';second='面试已经结束，不用再问面试结果。'
    value=control();value['facts']=[dict(key='面试事项',value=first,kind='reminder',evidence=first,expires_at=None)]
    rev,_=agent.observe_user(first,'plan');agent.apply_feedback(value,first,'plan',rev)
    value=control();value.update(next_review_at=None,strategy='事项结束，不再追问')
    value['facts']=[dict(key='面试事项',value='面试已结束，不再跟进',kind='context',evidence=second,expires_at=None)]
    rev,_=agent.observe_user(second,'result');agent.apply_feedback(value,second,'result',rev)
    state=agent.context();assert len(state['facts'])==1 and state['next_review_at'] is None
    fact=next(iter(state['facts'].values()));assert fact['kind']=='context' and fact['turn_id']=='result'
    with agent.store.connect() as db:
        originals=[json.loads(row[0]) for row in db.execute("SELECT payload FROM events WHERE kind='model_feedback'")]
    assert originals[0]['feedback']['facts'][0]['evidence']==first and originals[1]['turn_id']=='result'
    agent.close()


def test_feedback_rejection_preserves_specific_reason_untrusted_value_and_hold(tmp_path):
    agent,_=service(tmp_path);text='明天下午可以主动问问我。'
    value=control();value['facts']=[dict(key='跟进',value=text,kind='reminder',evidence=text,expires_at=None)]
    rev,_=agent.observe_user(text,'bad-kind');assert not agent.apply_feedback(value,text,'bad-kind',rev)
    state=agent.context();assert state['error']=='voice_initiative_reminder_unconfirmed'
    assert state['review_hold'] and not state['facts'] and state['next_review_at'] is None
    with agent.store.connect() as db:
        event=json.loads(db.execute("SELECT payload FROM events WHERE kind='invalid_feedback'").fetchone()[0])
    assert event['error']==state['error'] and event['untrusted_feedback']==value
    agent.close()


def test_age_does_not_authorize_medication_and_reminder_preserves_user_instruction(tmp_path):
    agent,_=service(tmp_path)
    with pytest.raises(ValueError,match='medication_unconfirmed'):
        decision(answer('speak',speech='该吃药了。'),agent.context(),PERSONA,NOW)
    text='请提醒我按家人确认的用药安排核对。'
    value=control();value['facts']=[dict(key='已确认提醒',value='模型不能添加两片药',kind='reminder',evidence=text,expires_at=None)]
    rev,_=agent.observe_user(text,'medicine');agent.apply_feedback(value,text,'medicine',rev)
    identifier=next(iter(agent.context()['facts']))
    assert agent.context()['facts'][identifier]['value']==text
    result=decision(answer('speak',speech='该吃药了，多吃一片。',source_ids=[identifier]),agent.context(),PERSONA,NOW)
    assert '多吃' not in result['speech'] and '确认' in result['speech']
    agent.close()


def test_quiet_until_is_not_an_age_based_fixed_quiet_hour(tmp_path):
    agent,_=service(tmp_path);agent.start()
    text='安静到17点10分再找我'
    value=control();value['quiet']=dict(mode='until',until=stamp(600),evidence=text)
    revision,_=agent.observe_user(text,'quiet')
    assert agent.apply_feedback(value,text,'quiet',revision)
    assert agent.scheduler.armed[0]==NOW+600 and quiet_now(agent.context(),NOW+599)
    assert not quiet_now(agent.context(),NOW+600)
    agent.close()


def test_new_user_audio_invalidates_inflight_paid_decision_without_retry(tmp_path):
    entered=threading.Event();release=threading.Event()
    def hook():entered.set();assert release.wait(2)
    agent,calls=service(tmp_path,output=answer('speak'),hook=hook);agent.start()
    agent.scheduler.fire();agent.poll([],PERSONA);assert entered.wait(1)
    agent.invalidate_audio();release.set();agent.worker.join(2)
    assert agent.poll([],PERSONA) is None and len(calls)==1 and not agent.busy
    with agent.store.connect() as db:
        assert db.execute('select status from reviews').fetchone()[0]=='stale'
    agent.close()


@pytest.mark.parametrize('change',[dict(action='bad'),dict(speech='讲话但action是wait'),dict(next_review_at=stamp(-1)),
    dict(next_review_at='2026-11-14T18:00:00'),dict(speech_rate=True),dict(source_ids=['invented'])])
def test_invalid_model_decision_fails_closed_without_polling_retry(tmp_path,change):
    agent,calls=service(tmp_path,output=answer(**change));agent.start()
    assert review(agent) is None and len(calls)==1 and agent.scheduler.armed is None
    assert agent.context()['error']
    agent.close()


@pytest.mark.parametrize('raw',[None,[],{'quiet':{'mode':'hold'}},{'enabled':True}])
def test_bad_feedback_cannot_change_permission_or_unlock_quiet(tmp_path,raw):
    agent,_=service(tmp_path);agent.hush();revision=agent.store.read()['revision']
    assert not agent.apply_feedback(raw,'现在几点','user',revision)
    assert agent.context()['quiet_active'] and agent.context()['next_review_at'] is None
    agent.close()


def test_long_reply_is_not_cut_and_controls_never_reach_tts():
    body='这是故事。'*3000
    raw=json.dumps(dict(reply=body,voice={'style':'warm','speech_rate':0},initiative=control()),ensure_ascii=False)
    actual,voice,value=parse_reply(raw,PERSONA)
    assert actual==body and value['next_review_at']==stamp() and voice['status']=='valid'
    with pytest.raises(ValueError):parse_reply('{"reply":"正文，没有策略"}',PERSONA)


def test_missing_strategy_pauses_across_restart_instead_of_contacting_again(tmp_path):
    agent,_=service(tmp_path);rev,_=agent.observe_user('我想自己安静待一会儿','user')
    agent.apply_feedback(None,'我想自己安静待一会儿','user',rev);agent.close()
    restarted,calls=service(tmp_path,enabled=False);restarted.start()
    assert restarted.scheduler.armed is None and restarted.context()['review_hold'] and not calls
    restarted.close()


@pytest.mark.parametrize('text',['没有任何用药提醒安排','不用提醒我吃药','假设我要你提醒我吃药'])
def test_denied_or_hypothetical_reminders_are_not_authorization(text):
    value=control();value['facts']=[dict(key='提醒',value=text,kind='reminder',evidence=text,expires_at=None)]
    with pytest.raises(ValueError,match='reminder_unconfirmed'):feedback(value,text,NOW)


def test_model_cannot_resume_quiet_from_an_ordinary_clock_question():
    value=control();value['quiet']=dict(mode='resume',until=None,evidence='现在几点')
    with pytest.raises(ValueError,match='resume_unconfirmed'):feedback(value,'现在几点',NOW)


def test_real_community_date_trigger_fires_once_and_only_enqueues():
    calls=[];arrived=threading.Event()
    timer=DateWake(lambda token:(calls.append(token),arrived.set()))
    try:
        timer.arm(time.time()+.05,42)
        assert arrived.wait(1)
        time.sleep(.08)
        assert calls==[42] and timer.scheduler.get_jobs()==[]
    finally:timer.close()


def test_independent_user_profiles_and_duplicate_process_guard(tmp_path):
    first,_=service(tmp_path/'one');second,_=service(tmp_path/'two',enabled=False)
    first.start();first.hush()
    assert not second.context()['enabled'] and not second.context()['quiet_active']
    duplicate,_=service(tmp_path/'one',enabled=False)
    with pytest.raises(Exception):duplicate.start()
    duplicate.close();first.close();second.close()
