from runtime.barge_recovery import BargeRecoveryGuard


def _ready(guard, now, **overrides):
    values = dict(checkpoint_id="cp-1", listening=True, voice_active=False,
                  asr_busy=False, audio_pending=False, text_pending=False, now=now)
    values.update(overrides)
    return guard.should_resume(**values)


def test_auto_resumes_after_unconfirmed_noise_when_pipeline_idle():
    guard = BargeRecoveryGuard(timeout_seconds=4.0)
    guard.observe("cp-1", now=10.0)
    assert not _ready(guard, 13.9)
    assert _ready(guard, 14.0)


def test_waits_for_vad_and_asr_to_finish_after_deadline():
    guard = BargeRecoveryGuard(timeout_seconds=1.0)
    guard.observe("cp-1", now=1.0)
    assert not _ready(guard, 3.0, voice_active=True)
    assert not _ready(guard, 3.0, asr_busy=True)
    assert _ready(guard, 3.0)


def test_recognized_text_disarms_recovery():
    guard = BargeRecoveryGuard(timeout_seconds=1.0)
    guard.observe("cp-1", now=1.0)
    guard.confirm_user_text()
    assert not _ready(guard, 10.0)
