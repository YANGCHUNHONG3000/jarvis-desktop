"""Local presentation contracts, no network/audio or model calls."""
from pathlib import Path
from types import SimpleNamespace
import pytest

from agent_service.voice_avatar import AvatarAssets,AvatarSettings,DesktopDragon,avatar_state,PlaybackPresentation


def test_generated_assets_have_real_alpha_and_six_complete_cells():
    assets=AvatarAssets()
    assert assets.portrait.mode=='RGBA' and assets.portrait.size==(1024,1536)
    assert len(assets.frames)==6 and all(frame.size==(512,512) for frame in assets.frames)
    assert all(frame.getchannel('A').getextrema()[0]==0 for frame in assets.frames)


def test_hidden_preference_and_position_survive_new_instance(tmp_path):
    settings=AvatarSettings(tmp_path/'avatar.json')
    assert settings.read()['enabled'] and not settings.path.exists()
    settings.update(enabled=False,x=350,y=420)
    reloaded=AvatarSettings(settings.path).read()
    assert reloaded['enabled'] is False and (reloaded['x'],reloaded['y'])==(350,420)


def test_hidden_pet_constructor_never_creates_window_or_calls_external_resources(tmp_path):
    settings=AvatarSettings(tmp_path/'avatar.json');settings.update(enabled=False)
    callbacks=[]
    pet=DesktopDragon(object(),object(),settings=settings,on_visibility=callbacks.append,
        open_chat=lambda:pytest.fail('Unexpected action'))
    assert pet.window is None and pet.timer is None
    pet.close()
    assert settings.read()['enabled'] is False and callbacks==[]


def test_presentation_waits_for_real_progress_pauses_on_stall_and_resets_on_interrupt():
    now=[10.];view=PlaybackPresentation(clock=lambda:now[0]);turn={'id':'one'}
    def state(count,**changes):
        return view.state('listening','synthesizing',dict(turn,**changes),
            dict(conversation_id='one',rendered_pcm_bytes=count))
    assert state(0)=='thinking'  # A synthesis request is not playback.
    assert state(2048)=='speaking'
    now[0]+=.1;assert state(2048)=='speaking'
    now[0]+=.2;assert state(2048)=='thinking'
    assert state(4096)=='speaking'
    assert state(4096,interrupted=True)=='listening'
    assert view.state('stopped',None)=='rest'


def test_new_turn_never_inherits_previous_audio_and_wrong_job_counter_is_ignored():
    view=PlaybackPresentation(clock=lambda:10.)
    assert view.state('listening','synthesizing',{'id':'one'},
        dict(conversation_id='one',rendered_pcm_bytes=100))=='speaking'
    assert view.state('listening','synthesizing',{'id':'two'},
        dict(conversation_id='one',rendered_pcm_bytes=100))=='thinking'
    assert view.state('listening','thinking',{'id':'two'})=='thinking'


def test_presentation_does_not_change_runtime_or_user_preferences():
    view=PlaybackPresentation();turn={'id':'one'};value=dict(conversation_id='one',rendered_pcm_bytes=0)
    before=(dict(turn),dict(value));view.state('listening','synthesizing',turn,value)
    assert (turn,value)==before
