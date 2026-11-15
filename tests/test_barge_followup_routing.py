from run_with_speaker import _barge_followup_intent
from audio.player import PCMPlayer
from utils.payloads import CancellationToken, RuntimeEvent


def test_barge_followup_three_actions_and_wake_word():
    assert _barge_followup_intent("没事了，你接着背。") == "resume"
    assert _barge_followup_intent("继续说") == "resume"
    assert _barge_followup_intent("停一下，不用背了") == "stop"
    assert _barge_followup_intent("等一下") == "stop"
    assert _barge_followup_intent("静默") == "stop"
    assert _barge_followup_intent("贾维斯") == "wake"
    assert _barge_followup_intent("小维斯") == "wake"
    assert _barge_followup_intent("背兰亭序") == "replace"


def test_referential_continuation_goes_to_conversation_brain():
    """Explicit earlier targets select the prior resumable task."""
    assert _barge_followup_intent("你接着讲刚才你说的那个故事。") == "previous"
    assert _barge_followup_intent("继续前面的故事") == "previous"
    assert _barge_followup_intent("回到最开始说的内容") == "previous"


def test_player_adds_actual_rendered_bytes_to_interrupt_payload():
    player = PCMPlayer(cancel_token=CancellationToken())
    player._batch_rendered_start = 1_000
    player._bytes_rendered = 1_750
    payload = {"conversation_id": "conv"}

    player.on_control_event(RuntimeEvent.INTERRUPT, payload)

    assert payload["played_pcm_bytes"] == 750
