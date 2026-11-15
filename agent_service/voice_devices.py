"""Portable device selection without opening an audio stream."""
import json
from pathlib import Path
import uuid
from .voice_paths import data_path


class DevicePolicy:
    def __init__(self,path=None):self.path=Path(path) if path is not None else data_path('voice_device_switching.json')
    def read(self):
        if not self.path.exists():
            legacy=data_path('voice_devices.json').exists() or data_path('agent_service/voice-cloud-permission.json').exists()
            return dict(schema=1,enabled=not legacy)
        try:
            value=json.loads(self.path.read_text(encoding='utf-8'))
            if type(value) is not dict or set(value)!={'schema','enabled'} or type(value['schema']) is not int or value['schema']!=1 or type(value['enabled']) is not bool:raise ValueError()
            return value
        except (OSError,ValueError,KeyError,TypeError):raise ValueError('voice_device_policy_invalid') from None
    def update(self,enabled):
        if type(enabled) is not bool:raise ValueError('voice_device_policy_invalid')
        value=dict(schema=1,enabled=enabled);self.path.parent.mkdir(parents=True,exist_ok=True)
        temp=self.path.with_name(self.path.name+'.'+uuid.uuid4().hex+'.tmp')
        temp.write_text(json.dumps(value),encoding='utf-8');temp.replace(self.path);return value


def inventory(sd=None):
    if sd is None:
        import sounddevice as sd
    hosts = sd.query_hostapis()
    return [dict(id=i, name=d['name'], host=hosts[d['hostapi']]['name'],
                 input=d['max_input_channels'] > 0, output=d['max_output_channels'] > 0)
            for i, d in enumerate(sd.query_devices())]


def save_devices(input_id, output_id, sd=None):
    items = inventory(sd)
    selected = {}
    for role, index in (('input', input_id), ('output', output_id)):
        item = next((d for d in items if d['id'] == index and d[role]), None)
        if item is None:
            raise ValueError('voice_device_invalid')
        selected[role] = {'name':item['name'], 'host':item['host']}
    path = data_path('voice_devices.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(schema=1, **selected), ensure_ascii=False), encoding='utf-8')


def selected_device_info(sd=None,*,automatic=None):
    if sd is None:
        import sounddevice as sd
    path = data_path('voice_devices.json')
    follow_default=DevicePolicy().read()['enabled'] if automatic is None else automatic
    if follow_default:
        input_id,output_id=map(int,sd.default.device)
    elif path.exists():
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if (type(value) is not dict or set(value) != {'schema','input','output'}
                    or type(value.get('schema')) is not int or value['schema'] != 1):
                raise ValueError()
            items = inventory(sd)
            ids = []
            for role in ('input', 'output'):
                matches = [d for d in items if d[role] and
                           {'name':d['name'], 'host':d['host']} == value[role]]
                if len(matches) != 1:
                    raise ValueError()
                ids.append(matches[0]['id'])
            input_id, output_id = ids
        except (OSError, ValueError, TypeError, KeyError):
            raise ValueError('voice_selected_device_missing_or_ambiguous') from None
    else:
        input_id, output_id = map(int, sd.default.device)
    if input_id < 0 or output_id < 0:
        raise ValueError('voice_audio_device_missing')
    inp, out = sd.query_devices(input_id), sd.query_devices(output_id)
    sd.check_input_settings(device=input_id, channels=1, dtype='int16', samplerate=16000)
    sd.check_output_settings(device=output_id, channels=1, dtype='int16', samplerate=24000)
    return {'input_id':input_id, 'input_name':inp['name'], 'output_id':output_id, 'output_name':out['name']}
