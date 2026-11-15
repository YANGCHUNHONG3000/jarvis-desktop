"""Deterministic BYOK activation. No cloud requests or microphone on import/check."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import uuid

from .voice_paths import ROOT, data_path, voice_home, isolated, model_permission


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def safe_error(exc):
    # Never display arbitrary SDK/server exception text that may contain a key.
    value = str(exc)
    return value if re.fullmatch(r'(?:voice|model|memory)_[a-z0-9_]{1,90}', value) else 'voice_setup_failed'


def fingerprint():
    from .voice_credentials import load_keys
    keys = load_keys()
    values = [keys['deepseek'], keys['doubao']]
    for path in (data_path('agent_service/voice-cloud-permission.json'),
                 model_permission(), data_path('voice_devices.json'),
                 data_path('voice_realtime-interaction.json')):
        value = json.loads(path.read_text(encoding='utf-8'))
        value.pop('authorized_at', None)
        values.append(value)
    return sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def configure(deepseek, doubao, input_id, output_id, *, consent, headphones, asr_resource,auto_devices=True):
    if not isolated():
        raise ValueError('voice_profile_required')
    if consent is not True or headphones is not True:
        raise ValueError('voice_explicit_consent_required')
    if asr_resource not in ('volc.bigasr.sauc.duration', 'volc.seedasr.sauc.duration'):
        raise ValueError('voice_asr_resource_invalid')
    from .voice_devices import save_devices
    from .voice_devices import DevicePolicy
    from .voice_credentials import save_keys
    from .budget import BudgetLedger
    from .voice_cloud import SPEAKER, DEFAULT_LEDGER
    save_devices(input_id, output_id)
    DevicePolicy().update(auto_devices)
    save_keys(deepseek, doubao)
    _write(model_permission(), {'authorized':True, 'provider':'deepseek', 'model':'deepseek-flash',
        'timezone':'America/New_York', 'budget_mode':'unlimited', 'daily_limit_cny':None,
        'rolling_limit_cny':None, 'authorization':'user_clicked_byok_usage_consent',
        'authorized_at':datetime.now(timezone.utc).isoformat()})
    _write(data_path('agent_service/voice-cloud-permission.json'), {'schema':1, 'authorized':True,
        'llm':'deepseek-flash', 'asr_resource':asr_resource, 'tts_resource':'seed-tts-2.0',
        'speaker':SPEAKER, 'network':'direct'})
    _write(data_path('voice_realtime-interaction.json'), {'schema':1, 'mode':'headphones',
        'user_selected':True, 'headphones_confirmed':True})
    BudgetLedger(path=DEFAULT_LEDGER)  # Empty own ledger; no imported reservations/history.
    data_path('voice_memory').mkdir(parents=True, exist_ok=True)
    from .voice_wake import WakeSettings
    wake=WakeSettings()
    if not wake.path.exists():wake.update(enabled=True)
    return {'saved':True, 'credentials':'windows-current-user-dpapi', 'paid_calls':0,
            'microphone_opened':False}


def readiness():
    """Read-only; works even before transport/audio packages have been installed."""
    result = {'configured':False, 'cloud_verified':False, 'local_ready':False,
              'ready':False, 'paid_calls':0, 'microphone_opened':False}
    try:
        from .voice_cloud import read_permission, pending_voice_reservations, DEFAULT_LEDGER
        from .voice_credentials import load_keys
        from .model_policy import read_permission as read_model
        from .voice_memory import memory_readiness
        from .voice_turn_end import turn_readiness
        from .voice_devices import selected_device_info
        from .voice_interaction import read_interaction
        from .voice_initiative import initiative_readiness
        load_keys(); read_permission(); read_model(model_permission()); read_interaction()
        result['configured'] = True
        result['blocking_reservations'] = pending_voice_reservations(DEFAULT_LEDGER)
        result['device'] = selected_device_info()
        result['memory'] = memory_readiness()
        result['turn_detection'] = turn_readiness()
        result['local_ready'] = result['memory']['ready'] and result['turn_detection']['ready']
        result['initiative']=initiative_readiness()
        from .voice_wake import wake_readiness
        result['wake']=wake_readiness()
        result['local_ready'] = result['local_ready'] and (not result['initiative']['enabled'] or result['initiative']['ready'])
        result['local_ready'] = result['local_ready'] and result['wake']['ready']
        pointer = data_path('voice_setup/cloud-ready.json')
        if pointer.exists():
            receipt = json.loads(pointer.read_text(encoding='utf-8'))
            result['cloud_verified'] = receipt.get('ok') is True and receipt.get('fingerprint') == fingerprint()
        result['ready'] = result['local_ready'] and result['cloud_verified'] and not result['blocking_reservations']
    except (ValueError, OSError, ImportError) as exc:
        result['error'] = safe_error(exc)
    return result


def prepare_local(*, mirror=False, progress=lambda text: None):
    folder = data_path('voice_setup')/('prepare-'+uuid.uuid4().hex)
    folder.mkdir(parents=True)
    result = {'ok':False, 'paid_calls':0, 'microphone_opened':False, 'steps':[]}
    try:
        for script in ('setup_voice_memory.py', 'setup_voice_turn.py', 'setup_voice_initiative.py','setup_voice_wake.py'):
            progress('准备本地记忆模型…' if 'memory' in script else
                     '准备主动陪伴调度…' if 'initiative' in script else
                     '准备中文本地唤醒模型…' if 'wake' in script else '准备停顿检测模型…')
            command = [sys.executable, str(ROOT/'tools'/script)]
            if mirror:
                command.append('--mirror')
            with (folder/(script+'.log')).open('wb') as log:
                options = dict(cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                checked = subprocess.run(command+['--check'], **options)
                run = checked if checked.returncode==0 else subprocess.run(command, **options)
            result['steps'].append({'script':script, 'exit_code':run.returncode})
            if run.returncode:
                raise ValueError('voice_local_preparation_failed')
        # Actual offline preparation, including native AEC/VAD/ONNX and blank memory.
        from audio.speech_gate import SileroSpeechGate  # Main process preimports before Tk.
        from .voice_realtime import AudioRuntime
        from .voice_devices import selected_device_info
        from .voice_memory import VoiceMemory
        runtime = memory = None
        try:
            runtime = AudioRuntime(selected_device_info())
            runtime.prepare()
            memory = VoiceMemory()
            result['memory'] = memory.initial
            result['interaction'] = runtime.mode
            result['ok'] = True
        finally:
            if memory is not None:
                memory.close()
            if runtime is not None:
                runtime.stop()
        return result
    except Exception as exc:
        result['error'] = safe_error(exc)
        from .voice_diagnostics import record_exception
        record_exception(exc)
        raise ValueError(result['error']) from None
    finally:
        _write(folder/'result.json', result)


def cloud_probe(*, consent=False, progress=lambda text: None):
    if consent is not True:
        raise ValueError('voice_explicit_consent_required')
    from .voice_cloud import DoubaoVoice, VoiceDeepSeekClient, direct_session, _key, pending_voice_reservations
    if pending_voice_reservations():
        raise ValueError('voice_prior_effect_unknown')
    folder = data_path('voice_setup')/('cloud-'+uuid.uuid4().hex)
    folder.mkdir(parents=True)
    result = {'schema':1, 'ok':False, 'fingerprint':fingerprint(), 'network':'direct',
              'microphone_opened':False, 'purpose':'synthetic_chinese_connectivity_not_user_emotion_test'}
    voice = client = None
    try:
        progress('检查DeepSeek Key与余额…')
        with direct_session() as session:
            with session.get('https://api.deepseek.com/user/balance',
                    headers={'Authorization':'Bearer '+_key(ROOT/'DEEPSEEK_API_KEY.txt')},
                    timeout=(5,15), allow_redirects=False, proxies={}, verify=True) as response:
                result['balance_http_status'] = response.status_code
                if response.status_code != 200:
                    raise ValueError('voice_deepseek_key_or_service_rejected')
                if response.json().get('is_available') is not True:
                    raise ValueError('voice_deepseek_balance_unavailable')
        voice = DoubaoVoice()
        progress('检测豆包合成…')
        pcm = b''.join(voice.synthesize('你好，这是贾维斯的中文语音连接测试。测试编号'+str(uuid.uuid4().int)[-6:]+'。'))
        if not pcm:
            raise ValueError('voice_no_pcm')
        (folder/'speaker.pcm').write_bytes(pcm)
        # Native TTS is 24k; ASR accepts 16k. Keep this synthetic sample separate from memory.
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float64)
        positions = np.arange(0, len(samples)-1, 1.5)
        asr_pcm = np.interp(positions, np.arange(len(samples)), samples).astype('<i2').tobytes()
        progress('检测豆包中文识别与情绪字段…')
        text = voice.transcribe(asr_pcm, emotion=True)
        if not text.strip():
            raise ValueError('voice_asr_empty')
        result['recognized'] = text
        progress('检测DeepSeek中文回复与北京时间…')
        client = VoiceDeepSeekClient()
        result['reply'] = client.reply('你是贾维斯，使用中文。按本轮time_context如实回答，不声称已联网校时。',
                                      [], '现在北京时间是几月几日、星期几、几点？简短回答。')
        result['time_context'] = client.last_time_context
        result['ok'] = True
        result['speaker_pcm'] = str(folder/'speaker.pcm')
        result['speaker_sha256'] = sha256(pcm).hexdigest()
        _write(data_path('voice_setup/cloud-ready.json'), result)
        return result
    except Exception as exc:
        from .voice_diagnostics import record_exception
        record_exception(exc)
        result['error'] = safe_error(exc)
        raise ValueError(result['error']) from None
    finally:
        if voice is not None:
            result.update(asr=voice.last_asr, tts=voice.last_tts)
            voice.close()
        if client is not None:
            result['llm'] = client.last_call
            client.close()
        _write(folder/'result.json', result)


class SetupWindow:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk
        from .voice_devices import inventory
        self.root = tk.Tk()
        self.root.title('Jarvis · 首次配置')
        from .voice_diagnostics import attach_tk,export_dialog
        attach_tk(self.root)
        self.root.geometry('850x800')
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.events = queue.Queue(); self.busy = False; self.accepted = False
        frame = ttk.Frame(self.root, padding=18); frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='贾维斯 · 首次配置', font=('Microsoft YaHei UI',18)).pack(anchor='w')
        ttk.Label(frame, text='中文陪聊 · DeepSeek ＋ 豆包 · 默认北京时间（UTC+8）').pack(anchor='w', pady=8)
        ttk.Label(frame, text='先在供应商网站完成开户、实名、充值及对应模型开通。\n阿里云克隆声音仅用于可选测试，本次激活不需要。').pack(anchor='w')
        import webbrowser
        links = ttk.Frame(frame); links.pack(anchor='w')
        ttk.Button(links,text='打开DeepSeek控制台',command=lambda:webbrowser.open('https://platform.deepseek.com/')).pack(side='left')
        ttk.Button(links,text='打开豆包语音控制台',command=lambda:webbrowser.open('https://console.volcengine.com/speech/app')).pack(side='left')
        ttk.Button(links,text='导出诊断日志',command=lambda:export_dialog(self.root,self.status.set)).pack(side='left',padx=8)
        self.keys = []
        for label in ('DeepSeek API Key', '豆包语音 API Key（火山引擎语音控制台）'):
            ttk.Label(frame, text=label).pack(anchor='w', pady=(9,0))
            entry = ttk.Entry(frame, show='•', width=85); entry.pack(fill='x'); self.keys.append(entry)
        ttk.Label(frame, text='Key使用Windows当前用户加密保存。已有Key可留空保留。').pack(anchor='w')
        self.inputs = [d for d in inventory() if d['input']]
        self.outputs = [d for d in inventory() if d['output']]
        self.devices = []
        from .voice_devices import DevicePolicy
        self.auto_devices=tk.BooleanVar(value=DevicePolicy().read()['enabled'])
        def device_mode():
            for combo in self.devices:combo.configure(state='disabled' if self.auto_devices.get() else 'readonly')
        ttk.Checkbutton(frame,text='自动跟随Windows默认麦克风和输出设备；关闭后手动选择。',
            variable=self.auto_devices,command=device_mode).pack(anchor='w',pady=4)
        try:
            saved_devices = json.loads(data_path('voice_devices.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            saved_devices = {}
        import sounddevice as sd
        for role, items, default, key in (('麦克风',self.inputs,int(sd.default.device[0]),'input'),
                                     ('耳机/扬声器',self.outputs,int(sd.default.device[1]),'output')):
            ttk.Label(frame, text=role).pack(anchor='w', pady=(8,0))
            combo = ttk.Combobox(frame, state='readonly', width=85,
                values=[d['name']+' ['+d['host']+']' for d in items]); combo.pack(fill='x')
            if items:
                preferred = next((i for i,d in enumerate(items) if
                    {'name':d['name'],'host':d['host']}==saved_devices.get(key)), None)
                combo.current(preferred if preferred is not None else next((i for i,d in enumerate(items) if d['id']==default),0))
            self.devices.append(combo)
        device_mode()
        self.resource = ttk.Combobox(frame, state='readonly', values=['豆包ASR 2.0（新账号）','豆包ASR 1.0（已开通旧账号）'])
        self.resource.current(0); self.resource.pack(anchor='w', pady=8)
        try:
            permit = json.loads(data_path('agent_service/voice-cloud-permission.json').read_text(encoding='utf-8'))
            self.resource.current(0 if permit.get('asr_resource')=='volc.seedasr.sauc.duration' else 1)
        except (OSError,ValueError):
            pass
        self.headphones = tk.BooleanVar(value=False)
        self.consent = tk.BooleanVar(value=False)
        self.mirror = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame,text='我使用耳机，选择按人声打断；旁边其他人的讲话也可能接入。', variable=self.headphones).pack(anchor='w')
        ttk.Checkbutton(frame,text='允许检测、开场与对话按量计费；启动后本地开麦，叫“贾维斯”才上传语音。', variable=self.consent).pack(anchor='w')
        ttk.Checkbutton(frame,text='本地公开模型使用国内下载镜像；付费语音API仍直连。', variable=self.mirror).pack(anchor='w')
        self.buttons = []
        buttons = ttk.Frame(frame); buttons.pack(anchor='w',pady=8)
        actions = [('保存并自动准备、联网激活',self.activate),('仅保存配置',self.save), ('准备/继续下载本地模型',self.prepare),
                              ('3. 联网检测（会产生用量）',self.probe),
                              ('播放检测声音',self.listen),('录音3秒并回放（仅本地）',self.record),
                              ('进入实时对话',self.finish)]
        for i, (label, action) in enumerate(actions):
            button = ttk.Button(buttons,text=label,command=action)
            button.grid(row=i//2,column=i%2,sticky='ew',padx=4,pady=4)
            self.buttons.append(button)
        self.status = tk.StringVar(value='尚未开麦或调用付费API。数据独立保存在：'+str(voice_home()))
        ttk.Label(frame,textvariable=self.status,wraplength=800).pack(anchor='w',pady=8)
        self.poll_id = self.root.after(100,self.poll)

    def work(self, function):
        if self.busy:
            return
        self.busy = True
        for button in self.buttons:
            button.configure(state='disabled')
        def run():
            try:
                result = function()
                self.events.put(('done',result))
            except Exception as exc:
                from .voice_diagnostics import record_exception
                record_exception(exc)
                self.events.put(('error',safe_error(exc)))
        threading.Thread(target=run,daemon=True).start()

    def progress(self, text):
        self.events.put(('progress',text))

    def poll(self):
        try:
            while True:
                kind,value = self.events.get_nowait()
                if kind == 'progress':
                    self.status.set(value)
                else:
                    self.busy = False
                    for button in self.buttons:
                        button.configure(state='normal')
                    self.status.set('完成：'+json.dumps(value,ensure_ascii=False) if kind=='done' else
                        '未完成：'+value+'。检查Key、余额和模型开通状态；失败回执已保留，不自动重试。')
        except queue.Empty:
            pass
        self.poll_id = self.root.after(100,self.poll)

    def save(self):
        try:
            inputs,outputs = self.devices
            auto=self.auto_devices.get()
            if auto and self.consent.get() and self.headphones.get():
                from .voice_device_switch import refresh_backend
                selected=refresh_backend()
                input_id,output_id=selected['input_id'],selected['output_id']
            elif inputs.current()<0 or outputs.current()<0:
                raise ValueError('voice_audio_device_missing')
            else:input_id,output_id=self.inputs[inputs.current()]['id'],self.outputs[outputs.current()]['id']
            result = configure(*(e.get() for e in self.keys), input_id,output_id,consent=self.consent.get(), headphones=self.headphones.get(),
                asr_resource=('volc.seedasr.sauc.duration' if self.resource.current()==0 else 'volc.bigasr.sauc.duration'),auto_devices=auto)
            for entry in self.keys:
                entry.delete(0,'end')
            self.status.set('配置已加密保存；下一步准备模型，再联网检测。')
            return True
        except Exception as exc:
            self.status.set(safe_error(exc))
            return False

    def activate(self):
        if not self.save():
            return
        mirror,consent = self.mirror.get(),self.consent.get()
        def activate_all():
            prepare_local(mirror=mirror,progress=self.progress)
            if not readiness()['cloud_verified']:
                cloud_probe(consent=consent,progress=self.progress)
            return {'configured':True,'connection_ready':readiness()['ready'],
                    'next':'可以试听、录音回放，或进入实时对话。启用语音唤醒后，开场结束会本地开麦；叫“贾维斯”开始聊。'}
        self.work(activate_all)

    def prepare(self):
        mirror = self.mirror.get()
        self.work(lambda: prepare_local(mirror=mirror, progress=self.progress))

    def probe(self):
        consent = self.consent.get()
        self.work(lambda: {'cloud_verified':cloud_probe(consent=consent,progress=self.progress)['ok']})

    def listen(self):
        def play():
            from .voice_companion import play_pcm,device_info
            receipt = json.loads(data_path('voice_setup/cloud-ready.json').read_text(encoding='utf-8'))
            if receipt.get('fingerprint') != fingerprint():
                raise ValueError('voice_setup_changed')
            path = Path(receipt['speaker_pcm']).resolve()
            if not path.is_relative_to(data_path('voice_setup').resolve()):
                raise ValueError('voice_setup_path_invalid')
            pcm = path.read_bytes()
            if sha256(pcm).hexdigest()!=receipt['speaker_sha256']:
                raise ValueError('voice_setup_audio_changed')
            return play_pcm((part for part in (pcm,)),device_info(),lambda:False)
        self.work(play)

    def record(self):
        def trial():
            import sounddevice as sd
            import numpy as np
            from .voice_companion import record_pcm,device_info
            device = device_info()
            self.progress('现在录音3秒，请说一句话；随后用所选耳机回放。')
            pcm = record_pcm(device, lambda:False, seconds=3)
            sd.play(np.frombuffer(pcm,dtype='<i2'), samplerate=16000, device=device['output_id'], blocking=True)
            return {'local_recording_played':True,'paid_calls':0}
        self.work(trial)

    def finish(self):
        status = readiness()
        if not status['ready']:
            self.status.set('配置尚未就绪：'+json.dumps(status,ensure_ascii=False))
            return
        self.accepted = True
        self.destroy()

    def destroy(self):
        self.root.after_cancel(self.poll_id)
        self.root.destroy()

    def close(self):
        if self.busy:
            self.status.set('当前步骤仍在执行，请等待回执；不会中断后自动重试。')
        else:
            self.destroy()


def run_setup():
    # Avoid known native-library initialization crashes after Tk starts.
    from audio.speech_gate import SileroSpeechGate  # noqa: F401
    window = SetupWindow()
    window.root.mainloop()
    return window.accepted
