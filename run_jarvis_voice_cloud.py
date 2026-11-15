"""DeepSeek/Doubao direct voice; local wake standby when explicitly enabled."""
import argparse
import json
import os


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true',help='Read-only readiness, no recording or paid calls')
    parser.add_argument('--manual',action='store_true',help='Legacy three-turn, five-second recording trial')
    parser.add_argument('--setup',action='store_true',help='Open the independent BYOK profile wizard')
    parser.add_argument('--user-data',help='Absolute directory for a separate voice user profile')
    args=parser.parse_args()
    from agent_service.voice_paths import ROOT as CODE_ROOT, default_user_home, isolated
    if args.user_data:
        os.environ['JARVIS_VOICE_HOME'] = args.user_data
    elif args.setup or (not isolated() and not (CODE_ROOT/'data/agent_service/voice-cloud-permission.json').is_file()):
        os.environ['JARVIS_VOICE_HOME'] = str(default_user_home())
    if not args.check:
        from agent_service.voice_diagnostics import install
        install()
    if isolated():
        from agent_service.voice_onboarding import readiness, run_setup
        status = readiness()
        if args.check:
            print(json.dumps(status,ensure_ascii=False,indent=2))
            return 0 if status['ready'] else 2
        if args.setup or not status['ready']:
            if not run_setup():
                return 0
    from agent_service.voice_cloud import read_permission,ROOT,_key,pending_voice_reservations
    from agent_service.voice_companion import device_info
    from agent_service.voice_interaction import read_interaction
    interaction_mode, interaction_info = ('manual', None) if args.manual else read_interaction()
    permit = read_permission()
    for name in ['DEEPSEEK_API_KEY.txt','VOLC_API_KEY.txt']:_key(ROOT/name)
    pending=pending_voice_reservations()
    if args.check:
        from agent_service.voice_memory import memory_readiness
        from agent_service.voice_turn_end import turn_readiness
        from agent_service.voice_expression import load_persona
        from agent_service.voice_initiative import initiative_readiness
        initiative_info=initiative_readiness() if not args.manual else None
        persona_info=None if args.manual else load_persona()[1]
        memory_info=None if args.manual else memory_readiness()
        turn_info=None if args.manual else turn_readiness()
        from agent_service.voice_wake import wake_readiness
        wake_info=None if args.manual else wake_readiness()
        ready=not pending and (args.manual or memory_info['ready'] and turn_info['ready']
            and (not initiative_info['enabled'] or initiative_info['ready']) and wake_info['ready'])
        owner_info = None
        if not args.manual and interaction_mode == 'owner':
            from agent_service.voice_owner import load_owner_profile
            owner_info = load_owner_profile()[1]
        print(json.dumps({'ready':ready,'mode':'manual' if args.manual else 'continuous',
            'local_audio_guards':'checked_during_window_preparation','network':'direct','llm':'deepseek-flash',
            'asr':permit['asr_resource'],'tts':'doubao-tts-2.0','device':device_info(),
            'time_context':__import__('agent_service.voice_time',fromlist=['current_time_context']).current_time_context(),
            'initiative':initiative_info,
            'owner_profile':owner_info,
            'memory':memory_info,
            'turn_detection':turn_info,
            'wake':wake_info,
            'persona':persona_info,
            'acoustic_cues':{'provider':'doubao-asr-emotion','configured':True,'network':'direct',
                'included_in_asr':True,'extra_cloud_calls':0,'local_worker_required':False,
                'required_for_chat':False} if not args.manual else None,
            'interaction':interaction_info if not args.manual else None,
            'blocking_voice_reservations':pending,
            'retained_voice_reservations':pending_voice_reservations(include_reviewed=True),
            'paid_calls':0,'microphone_opened':False},ensure_ascii=False,indent=2))
        return 0 if ready else 2
    if pending:
        print('语音云调用存在未结算回执，已阻止新付费派发。请先核验失败回执；不会自动重试或清账。')
        return 2
    if args.manual:
        from agent_service.voice_companion import VoiceWindow
        VoiceWindow().root.mainloop()
    else:
        # Native Arrow/ModelScope imports crash on this Windows host when first
        # initialized by the warmup thread after Tk starts. Import on the main
        # thread; cached weights still load in the existing local warmup stage.
        if interaction_mode == 'owner':
            from asr.speaker_verify import SpeakerVerifyWorker  # noqa: F401
        else:
            from audio.speech_gate import SileroSpeechGate  # noqa: F401
        from agent_service.voice_wake import WakeSettings
        if WakeSettings().read()['enabled']:
            import sherpa_onnx  # noqa: F401; initialize native library before Tk/worker threads
        from agent_service.voice_realtime_window import RealtimeWindow
        RealtimeWindow().root.mainloop()
    return 0


if __name__=='__main__':
    raise SystemExit(main())
