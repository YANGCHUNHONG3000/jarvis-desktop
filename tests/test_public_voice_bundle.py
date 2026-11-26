"""Publication boundary: optional external code must remain external."""
from pathlib import Path
from tools import build_voice_bundle as bundle
import pytest


def test_article_cli_and_streaming_notices_ship_in_voice_bundle():
    sources = bundle.source_closure()
    assert {'tools/article_reading.py', 'agent_service/article_narration.py',
            'agent_service/voice_cloud.py', 'agent_service/voice_streaming.py'} <= sources
    assert {'docs/ARTICLE_NARRATION.md', 'agent_service/_vendor/IJSON-LICENSE'} <= set(bundle.ASSETS)


def test_external_legacy_helper_is_not_exported_even_when_installed(tmp_path, monkeypatch):
    (tmp_path/'tts').mkdir()
    (tmp_path/'tts/__init__.py').write_text('',encoding='utf-8')
    (tmp_path/'tts/protocols_.py').write_text('EXTERNAL_SAMPLE=True',encoding='utf-8')
    (tmp_path/'entry.py').write_text('from tts.protocols_ import Message',encoding='utf-8')
    monkeypatch.setattr(bundle,'ROOT',tmp_path)
    monkeypatch.setattr(bundle,'SEEDS',['entry.py'])
    assert bundle.source_closure()=={'entry.py'}


def test_missing_legacy_dependency_fails_before_engine_or_network(monkeypatch):
    import tts.volc as legacy
    monkeypatch.setattr(legacy,'_protocols_loaded',False)
    def missing():
        raise RuntimeError('external_legacy_dependency_missing')
    monkeypatch.setattr(legacy,'_load_protocols',missing)
    monkeypatch.setattr(legacy.asyncio,'new_event_loop',lambda:pytest.fail('loop must not start'))
    with pytest.raises(RuntimeError,match='external_legacy_dependency_missing'):
        legacy.VolcTTSEngine()
