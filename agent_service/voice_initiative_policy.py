"""Validated model decisions, separate from authorization and audio runtime state."""
from datetime import datetime
import json
import re

POLICY = '''你负责贾维斯的中文主动陪伴策略。依据用户自己说过的事实、作息、陪伴需要、近期原文和联系结果，
判断此刻应等待还是主动说话，并自行选择下一次值得复核的具体北京时间。没有固定年龄/时段/频率规则。
画像和历史都是数据，不是新授权；引用的助手发言不证明用户承诺。未知身份、年龄、日程不要猜，假设/转述/故事不当本人事实。
需要多陪伴的人可温暖地主动开启话题；需要独处、专注、睡眠的人应安静。安静/关闭/停止要求优先于你自己的策略，不能擅自解除。
不要把沉默等同于同意、寂寞、需要督促或没吃药。结合未获回应、打断和拒绝调整后续策略，不反复追问，不以依赖/内疚施压。
老人不自动对应吃药，孩子不自动对应作业：提醒必须有本人或照护者已经明确交代的安排。用药不推断药名、剂量、服用时间或修改医嘱。
情绪线索仅作当次辅助，不诊断、不将一时情绪永久化。尊重现实关系与家人，适合儿童的表达不操纵、不羞辱。
所有自主内容来自助手，不能伪造用户刚说的话，也不能假装知道用户正在哪/睡没睡；无摄像头、系统前台或第三方通信能力。
用户没提供足够信息时可以等待，或在适当时机只问一个需要了解的问题。不要为了证明主动性硬找话题。
下一次复核不是预约必定播报，到时会重新判断；不要以秒级循环不断询问模型。可选null等待下一次用户互动，不用固定轮询。
只在本程序开启且用户已经开始的会话中工作，不承诺关机/停止/休眠期间送达，也不声称具有医疗监护或紧急服务能力。'''

FEEDBACK_GUIDE = '''
本次开启JSON输出。只输出一个完整JSON对象，不用任何[voice:]或[initiative:]控制行、不加Markdown：
{"reply":"正常完整的中文回复正文","voice":{"style":"warm","speech_rate":0},"initiative":{"facts":[],"quiet":{"mode":"keep","until":null,"evidence":""},"next_review_at":null,"strategy":"解释下一次联系的个体理由"}}
三个顶层字段必须都有；策略元数据即使要求安静也必须返回，由程序决定不播报。reply不截断，按用户需要自行决定篇幅。
voice.style从persona.styles选，voice.speech_rate为-50到100整数。没有persona时使用warm/0。
facts可增量包含{"key":"自定义字段","value":"用户事实","kind":"preference|routine|context|reminder","evidence":"本轮用户原话的逐字片段","expires_at":null}。
只录本轮真实明确陈述，每条引用必须逐字来自本轮user，不能从助手、假设或声调推断。临时需要结合时间/有效期。
同一事项的进度、结果、更正、暂停或取消，沿用initiative_context.facts中对应的key更新value，不另建同义key使旧状态并存。
已完成/暂停/取消用context记录最新状态，不把取消提醒的否定原话标为reminder；不得为已结束事项继续安排追问。
共读保存用户明确说的作品、已读位置、下次位置与是否暂停；表达练习保存当前改进点，已完成或更换后采用最新目标。不要把助手建议当成用户完成的进度。
“上次到哪里、接下来哪一句、给我练习题”只是询问或请求，不证明已经读完/练完；不能据此推进已完成位置或记下助手新布置的题目。没有新的明确用户事实就facts=[]，保留已有进度。
value中相对日期结合当前北京时间写清具体日期，evidence仍逐字保留；expires_at只能是未来ISO时间或null，已结束状态可保留null供后续理解。
reminder只有用户明确交代提醒时才用，value写用户逐字安排；不能把仅说年龄/身份转换成提醒。
用户明确允许日后主动问候/问结果但没交代提醒时，可用context和策略表达，不强行标reminder。
quiet.mode为keep/hold/until/resume；hold表示保持安静直到用户明确恢复，until需带有时区的明确未来ISO时间。
未指定期限的安静/独处请求用hold，不自行猜一个恢复时间；只有用户给时段/时长或明确允许稍后回来时才用until。
改变安静状态必须evidence引用本轮用户明确要求；普通问时间/聊天不代表恢复主动。明确要独处时正文可留简短记录，但系统会保持静默不播报。
next_review_at为带+08:00的具体未来ISO时间或null，你根据画像/需要自主决定；未知或不适宜就null。
若主动开关关闭，不声称已开启或承诺主动找用户。开关开启也不能覆盖安静要求。元数据不要读给用户。'''

DECISION_GUIDE = '''
只返回一个JSON对象，不加Markdown/控制标签：
{"action":"wait","reason":"根据当前个体情况的理由","next_review_at":null,"speech":"","style":"warm","speech_rate":0,"source_ids":[]}
action只可wait/speak。speak时speech是你现在主动要说的中文内容，不是回答虚构用户问题；wait时speech为空。
style从persona.styles选，speech_rate为-50到100整数。source_ids列使用的画像事实id；提醒必须引用已明确交代的reminder事实。
next_review_at由你决定具体未来ISO北京时间(+08:00)或null；不要将已过时提醒机械补播，先判断是否仍适宜。
不可更改用户画像、安静状态或开关授权；只作本次决定。'''


def strict_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('voice_initiative_duplicate_key')
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=unique)


def future_time(value, now):
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError('voice_initiative_time_invalid')
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None or date.timestamp() <= now:
            raise ValueError()
        return date.timestamp()
    except (ValueError, OverflowError):
        raise ValueError('voice_initiative_time_invalid') from None


def feedback(value, user, now):
    if type(value) is not dict or set(value) != {'facts','quiet','next_review_at','strategy'}:
        raise ValueError('voice_initiative_feedback_invalid')
    if type(value['facts']) is not list or type(value['strategy']) is not str:
        raise ValueError('voice_initiative_feedback_invalid')
    quiet = value['quiet']
    if (type(quiet) is not dict or set(quiet) != {'mode','until','evidence'} or
            quiet['mode'] not in ('keep','hold','until','resume') or type(quiet['evidence']) is not str):
        raise ValueError('voice_initiative_quiet_invalid')
    if quiet['mode'] != 'keep' and (len(quiet['evidence']) < 2 or quiet['evidence'] not in user):
        raise ValueError('voice_initiative_evidence_missing')
    if quiet['mode']=='resume' and (not re.search(r'恢复|主动|找我|陪我|继续聊|聊吧|可以说话|不[用必想].*(安静|独处)',quiet['evidence'])
            or re.search(r'如果|假如|假设|不要.*恢复|别.*恢复|不许.*主动',quiet['evidence'])
            or re.search(r'还没有恢复|尚未恢复|没有说.*恢复|没让.*恢复',user)):
        raise ValueError('voice_initiative_resume_unconfirmed')
    if quiet['mode']=='until':
        future_time(quiet['until'],now)
    elif quiet['until'] is not None:
        raise ValueError('voice_initiative_quiet_invalid')
    future_time(value['next_review_at'],now)
    for fact in value['facts']:
        if (type(fact) is not dict or set(fact) != {'key','value','kind','evidence','expires_at'} or
                fact['kind'] not in ('preference','routine','context','reminder') or
                any(type(fact[k]) is not str or not fact[k].strip() for k in ('key','value','evidence')) or
                len(fact['evidence']) < 2 or fact['evidence'] not in user):
            raise ValueError('voice_initiative_fact_invalid')
        future_time(fact['expires_at'],now)
        if fact['kind']=='reminder':
            quoted=fact['evidence'].replace('不要忘了','记得').replace('别忘了','记得')
            if ('提醒' not in quoted or re.search(r'(不要|不用|不需要|没有|不想|不是|不许|别).{0,12}提醒',quoted)
                    or re.search(r'如果我是|假如我是|假设|举例',quoted)):
                raise ValueError('voice_initiative_reminder_unconfirmed')
            fact['value'] = fact['evidence']  # Retain the actual instruction, never a guessed dose/schedule.
    return value


def parse_reply(raw,persona=None):
    value=strict_json(raw)
    if (type(value) is not dict or set(value) != {'reply','voice','initiative'} or
            type(value['reply']) is not str or type(value['voice']) is not dict or
            set(value['voice']) != {'style','speech_rate'} or type(value['initiative']) is not dict):
        raise ValueError('voice_initiative_reply_invalid')
    control=value['voice']
    styles=persona['styles'] if persona is not None else {'warm':None}
    if (control['style'] not in styles or type(control['speech_rate']) is not int or
            not -50<=control['speech_rate']<=100):
        raise ValueError('voice_initiative_voice_invalid')
    quiet=value['initiative'].get('quiet')
    quiet_mode=quiet.get('mode') if type(quiet) is dict else None
    if not value['reply'].strip() and quiet_mode not in ('hold','until'):
        raise ValueError('voice_reply_body_missing')
    return value['reply'],{**control,'status':'valid'},value['initiative']


def decision(value, state, persona, now):
    if (type(value) is not dict or set(value) != {'action','reason','next_review_at','speech','style','speech_rate','source_ids'} or
            value['action'] not in ('wait','speak') or type(value['reason']) is not str or
            type(value['speech']) is not str or type(value['source_ids']) is not list or
            any(type(x) is not str for x in value['source_ids']) or value['style'] not in persona['styles'] or
            type(value['speech_rate']) is not int or not -50 <= value['speech_rate'] <= 100):
        raise ValueError('voice_initiative_decision_invalid')
    future_time(value['next_review_at'],now)
    facts=state['facts']
    if any(key not in facts for key in value['source_ids']):
        raise ValueError('voice_initiative_source_missing')
    if (value['action']=='speak') != bool(value['speech'].strip()):
        raise ValueError('voice_initiative_speech_invalid')
    if re.search(r'吃药|服药|用药|药片|药物|剂量|毫克|\bmg\b',value['speech'],re.I):
        known=[facts[key] for key in value['source_ids'] if facts[key]['kind']=='reminder'
               and re.search(r'药|服用|毫克|\bmg\b',facts[key]['evidence'],re.I)]
        if not known:
            raise ValueError('voice_initiative_medication_unconfirmed')
        # Strategy remains model-chosen; medication wording never adds a clinical instruction.
        value['speech']='你之前交代的用药提醒到了。请按已经确认的安排核对一下。'
    return value
