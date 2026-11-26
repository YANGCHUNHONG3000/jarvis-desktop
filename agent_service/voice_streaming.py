"""Incremental JSON sentences via ijson; metadata is committed before speech."""
import json

from .model import ModelError

STREAM_GUIDE = '''
本轮使用流式JSON传输，以下仅覆盖输出封装格式，其余人格、事实、权限、策略和工具规则不变。
只能输出一个JSON对象，严格按meta在前、sentences在后的顺序：
{"meta":{"voice":{"style":"warm","speech_rate":0},"initiative":null,"web":{"query":null,"read_urls":[]}},"sentences":["第一句完整的中文正文。","接下来的正文。"]}
meta完整包含原模板除reply以外的所有顶层字段；只有本轮启用WorkBuddy时才增加其workbuddy字段。
sentences拼接后就是原reply，所有正文只放这里，不在meta内放reply，不加其他顶层字段。
优先自然地说出第一句有实际内容的短句，再继续完整回答，不用“好的/请稍等”占位。
每个数组项是一句或自然短段；正文按需求完整展开，无总字数、句数或时长限制。
拆项时保留原标点、换行和空格，拼接不丢字。不输出Markdown围栏或控制标签。
需要搜索/读网页/WorkBuddy时先给原工具计划；尚无实际成果时sentences可为空，不能先声称完成。
'''


def stream_system(system,*,initiative=False,workbuddy=False):
    # Replace only our known wire examples. Keep all authorization, persona,
    # evidence and policy rules, without competing four/five-field templates.
    lines=[]
    for line in system.splitlines():
        if line=='只返回一个完整JSON对象，四个顶层字段：' or line.startswith('{"reply":"完整中文正文"'):continue
        if line.startswith('本轮增加workbuddy字段，JSON五个顶层字段为'):
            line='本轮启用WorkBuddy时，meta中增加workbuddy字段。'
        lines.append(line)
    guide=STREAM_GUIDE
    if initiative:
        policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='等待用户继续')
        guide=guide.replace('"initiative":null','"initiative":'+json.dumps(policy,ensure_ascii=False,separators=(',',':')))
        guide+='\n本轮initiative已启用，meta.initiative必须给出上述完整对象，不能为null；按用户事实调整各字段。'
    if workbuddy:guide=guide.replace('"web":{"query":null,"read_urls":[]}}','"web":{"query":null,"read_urls":[]},"workbuddy":null}')
    return '\n'.join(lines)+'\n'+guide


class SentenceReceiver:
    def __init__(self,accept,emit,on_error=lambda:None):
        import ijson
        from ijson.common import ObjectBuilder
        self.meta=None;self.body=[];self.failure=None;self.accept=accept;self.emit=emit;self.on_error=on_error
        self.enabled=False;self.state='root';self.builder=ObjectBuilder();self.depth=0;self.keys=[];self.raw=[]
        @ijson.coroutine
        def target():
            while True:self.event(*((yield)))
        self.parser=ijson.parse_coro(target(),use_float=True);self.parser_failed=False

    def abort(self,exc):
        if self.failure is None:
            self.failure=exc
            self.on_error()

    def deliver(self,call,*args):
        if self.failure is None:
            try:return call(*args)
            except Exception as exc:self.abort(exc)

    def event(self,prefix,event,value):
        if self.state=='meta':
            if event=='start_map':self.keys.append(set())
            if event=='map_key':
                if value in self.keys[-1]:raise ValueError('voice_stream_duplicate_key')
                self.keys[-1].add(value)
            self.builder.event(event,value)
            if event in ('start_map','start_array'):self.depth+=1
            if event in ('end_map','end_array'):
                self.depth-=1
                if event=='end_map':self.keys.pop()
            if self.depth==0:
                self.meta=self.builder.value
                if type(self.meta) is not dict:raise ValueError('voice_stream_metadata_invalid')
                self.enabled=bool(self.deliver(self.accept,self.meta));self.state='sentences_key'
            return
        expected={'root':('','start_map'), 'meta_key':('','map_key'),
            'meta_value':('meta','start_map'), 'sentences_key':('','map_key'),
            'array':('sentences','start_array'),'end':('','end_map')}
        if self.state=='items':
            if (prefix,event)==('sentences','end_array'):self.state='end';return
            if (prefix,event)!=('sentences.item','string'):raise ValueError('voice_stream_sentence_invalid')
            self.body.append(value)
            if self.enabled:self.deliver(self.emit,value)
            return
        if self.state not in expected or (prefix,event)!=expected[self.state]:raise ValueError('voice_stream_shape_invalid')
        if self.state=='root':self.state='meta_key'
        elif self.state=='meta_key':
            if value!='meta':raise ValueError('voice_stream_metadata_first_required')
            self.state='meta_value'
        elif self.state=='meta_value':
            self.state='meta';self.event(prefix,event,value)
        elif self.state=='sentences_key':
            if value!='sentences':raise ValueError('voice_stream_shape_invalid')
            self.state='array'
        elif self.state=='array':self.state='items'
        else:self.state='done'

    def feed(self,text):
        self.raw.append(text)
        if not self.parser_failed:
            try:self.parser.send(text.encode('utf-8'))
            except Exception as exc:
                self.parser_failed=True;self.abort(ValueError('voice_stream_json_invalid'))

    def content(self):
        if not self.parser_failed:
            try:self.parser.close()
            except Exception:self.abort(ValueError('voice_stream_json_incomplete'))
        if self.state!='done':self.abort(ValueError('voice_stream_json_incomplete'))
        if self.failure is not None:return ''.join(self.raw)
        return json.dumps({**self.meta,'reply':''.join(self.body)},ensure_ascii=False)

    def finish(self):
        if self.failure is not None:raise self.failure


def read_completion(client,response,started,receiver):
    """Keep reading after a local speech failure so the model usage can settle."""
    pending=bytearray();finish=None;usage=None;done=False;identity=None
    try:
        if response.status_code!=200:
            client._read(response,started)  # Preserve the existing HTTP-error evidence.
            raise ModelError('model_stream_http_invalid')
        for chunk in response.iter_content(chunk_size=64):
            client._check_deadline(started);pending.extend(chunk)
            if len(pending)>2*1024*1024:raise ModelError('model_stream_frame_too_large')
            while b'\n' in pending:
                line,_,rest=pending.partition(b'\n');pending=bytearray(rest);line=line.strip()
                if not line or line.startswith(b':'):continue
                if done or not line.startswith(b'data:'):raise ModelError('model_stream_protocol_invalid')
                data=line[5:].strip()
                if data==b'[DONE]':done=True;continue
                frame=json.loads(data)
                if frame.get('model')!=client.last_call['model']:raise ModelError('model_identity_changed')
                if identity is None:identity=frame.get('id')
                if not isinstance(identity,str) or frame.get('id')!=identity:raise ModelError('model_stream_identity_invalid')
                choices=frame.get('choices')
                if not isinstance(choices,list) or len(choices)>1:raise ModelError('model_stream_choices_invalid')
                if choices:
                    choice=choices[0];delta=choice.get('delta') or {}
                    if choice.get('index')!=0 or delta.get('tool_calls'):raise ModelError('model_stream_choices_invalid')
                    text=delta.get('content')
                    if text:
                        if type(text) is not str or finish is not None:raise ModelError('model_stream_content_invalid')
                        client.last_call.setdefault('first_token_seconds',round(client.clock()-started,3))
                        receiver.feed(text)
                    if choice.get('finish_reason') is not None:
                        if finish is not None:raise ModelError('model_stream_finish_invalid')
                        finish=choice['finish_reason']
                if frame.get('usage') is not None:
                    if usage is not None:raise ModelError('model_stream_usage_invalid')
                    usage=frame['usage']
        if pending.strip() or not done or finish is None or usage is None:raise ModelError('model_stream_receipt_incomplete')
        return dict(model=client.last_call['model'],usage=usage,
            choices=[dict(finish_reason=finish,message=dict(content=receiver.content()))])
    except Exception as exc:
        receiver.abort(exc);raise
    finally:response.close()
