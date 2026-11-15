"""Per-request wall clock context; unrelated to monotonic audio/billing clocks."""
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')
TIME_GUIDE = ('time_context是程序在本轮请求前读取的系统时间，默认北京时间（东八区）。'
    '回答现在、今天、明天、星期几等问题时以它为准，不沿用旧对话的当前时间。'
    '历史事件仍按历史记录的发生时间理解。系统时间可能由用户调整；没有联网校时回执时不要声称已联网校时。'
    '知道时间不代表具有定时提醒或后台执行权限。')


def current_time_context(now=None):
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None:
        raise ValueError('voice_time_requires_aware_datetime')
    local = now.astimezone(BEIJING)
    return {'source':'system_clock', 'timezone':'Asia/Shanghai', 'utc_offset':'+08:00',
            'now':local.isoformat(timespec='seconds'), 'date':local.date().isoformat(),
            'time':local.strftime('%H:%M:%S'), 'weekday':'星期'+'一二三四五六日'[local.weekday()],
            'yesterday':(local.date()-timedelta(days=1)).isoformat(),
            'tomorrow':(local.date()+timedelta(days=1)).isoformat()}
