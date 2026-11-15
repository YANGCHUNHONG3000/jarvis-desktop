from datetime import datetime, timezone
import json
import pytest
from agent_service.voice_time import current_time_context, TIME_GUIDE


@pytest.mark.parametrize('utc,date,time,weekday',[
    ('2026-11-14T15:59:59+00:00','2026-11-14','23:59:59','星期六'),
    ('2026-11-14T16:00:00+00:00','2026-11-15','00:00:00','星期日'),
    ('2026-12-31T16:00:01+00:00','2027-01-01','00:00:01','星期五'),
    ('2028-02-28T16:00:00+00:00','2028-02-29','00:00:00','星期二'),
    ('2026-11-14T08:00:00-05:00','2026-11-14','21:00:00','星期六')])
def test_beijing_clock_rollovers(utc,date,time,weekday):
    value = current_time_context(datetime.fromisoformat(utc))
    assert (value['date'],value['time'],value['weekday']) == (date,time,weekday)
    assert value['now'].endswith('+08:00') and value['source']=='system_clock'


def test_clock_requires_timezone():
    with pytest.raises(ValueError):
        current_time_context(datetime(2026,1,1))


def test_each_reply_gets_fresh_clock_and_preserves_history(monkeypatch,tmp_path):
    from agent_service import voice_cloud as cloud, voice_time
    ledger = cloud.VoiceLedger('llm',path=tmp_path/'ledger.db')
    client = cloud.VoiceDeepSeekClient(ledger=ledger)
    dates = iter([datetime(2026,11,14,15,59,59,tzinfo=timezone.utc),
                  datetime(2026,11,14,16,0,0,tzinfo=timezone.utc)])
    monkeypatch.setattr(voice_time,'current_time_context',lambda:current_time_context(next(dates)))
    calls=[]
    def complete(system,user,**kwargs):
        calls.append((system,json.loads(user),kwargs))
        return '现在是北京时间。'
    monkeypatch.setattr(client,'complete',complete)
    history=[{'role':'user','content':'昨天聊过的内容'}]
    for _ in range(2):
        client.reply('陪聊',history,'现在几点？')
    assert len(calls)==2 and calls[0][1]['time_context']['date']=='2026-11-14'
    assert calls[1][1]['time_context']['date']=='2026-11-15'
    assert client.last_time_context==calls[1][1]['time_context']
    assert calls[0][0]=='陪聊\n'+TIME_GUIDE
    assert history==[{'role':'user','content':'昨天聊过的内容'}]
    assert calls[1][2]['max_tokens'] is None
    assert ledger.snapshot()['held_micro']==0
    client.close()
