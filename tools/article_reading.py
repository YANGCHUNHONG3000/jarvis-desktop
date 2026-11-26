"""Prepare an article reading plan or render an approved plan with the Jarvis voice provider.

Run from the project root with python -m tools.article_reading.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import wave
from decimal import Decimal
from pathlib import Path

from filelock import FileLock

from agent_service.article_narration import director_request, narration_sections
from agent_service.voice_cloud import (
    ARTICLE_SPEAKERS, PREFIX, SPEAKER, DoubaoVoice, TTS_MICRO_PER_CHAR, tts_request_bytes,
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    with path.open("x", encoding="utf-8") as target:
        json.dump(value, target, ensure_ascii=False, indent=2)


def _segment(voice, output, index, text, control, speaker):
    receipt_path = output / f"tts-{index:02d}.json"
    started_path = output / f"tts-{index:02d}.started"
    pcm_path = output / f"segment-{index:02d}.pcm"
    expected_hash = PREFIX + "tts:" + hashlib.sha256(tts_request_bytes(text, speaker, control)).hexdigest()

    if not pcm_path.exists() and not started_path.exists() and not receipt_path.exists():
        voice.last_tts = None
        try:
            with pcm_path.open("xb") as pcm:
                for chunk in voice.synthesize_article(text, speaker=speaker, voice_control=control):
                    if pcm.tell() == 0:
                        write_json(started_path, voice.last_tts)
                    pcm.write(chunk)
                pcm.flush()
                os.fsync(pcm.fileno())
        except Exception:
            # The provider sets last_tts before sending. A failed preflight made no paid POST.
            if voice.last_tts is None and pcm_path.is_file() and pcm_path.stat().st_size == 0:
                pcm_path.unlink()
            elif voice.last_tts and not started_path.exists():
                write_json(started_path, voice.last_tts)
            raise
        call = dict(voice.last_tts)
    elif receipt_path.is_file():
        call = read_json(receipt_path)
    elif started_path.is_file():
        call = read_json(started_path)
    else:
        raise ValueError(f"Segment {index} lacks its call receipt; review before resuming")

    if call["speaker"] != speaker or call.get("voice_control") != control or not pcm_path.is_file():
        raise ValueError(f"Segment {index} has mismatched controls or missing audio")
    with sqlite3.connect(voice.tts_ledger.path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute("SELECT request_hash,reserved_micro,charge_micro,usage_json FROM reservations WHERE id=?",
                         (call["reservation_id"],)).fetchone()
    if not row or row[0] != expected_hash or row[1] != call["reserved_micro"] or row[2] is None or not row[3]:
        raise ValueError(f"Segment {index} lacks a matching settled ledger entry")
    usage = json.loads(row[3])
    data = pcm_path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if (not data or len(data) % 2 or usage.get("pcm_sha256") != digest
            or usage.get("pcm_bytes") != len(data) or usage.get("kind") != "doubao_tts"):
        raise ValueError(f"Segment {index} PCM does not match the settled audio")
    facts = dict(state="settled", charged_micro=row[2], output_pcm_bytes=len(data), pcm_sha256=digest,
                 reported_characters=usage["reported_characters"], output_audio_seconds=len(data)/48000)
    if receipt_path.exists():
        if any(call.get(k) != v for k, v in facts.items()):
            raise ValueError(f"Segment {index} receipt does not match the ledger")
    else:
        if call.get("state") != "settled":
            call["recovered_from_ledger"] = True
        # The immutable start record and ledger allow recovery if writing this file is interrupted.
        scratch = receipt_path.with_suffix(".partial")
        with scratch.open("w", encoding="utf-8") as f:
            json.dump({**call, **facts}, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        scratch.replace(receipt_path)
    return data


def _render_locked(blocks, plan, sections, output, max_cny, speaker, bound):
    job = {"micro_cny": bound, "max_cny": str(max_cny), "speaker": speaker}
    budget_path = output / "reservation-bound.json"
    if budget_path.exists():
        if (read_json(budget_path) != job or read_json(output / "plan.json") != plan
                or read_json(output / "input.json") != blocks):
            raise ValueError("Existing render has different inputs, voice or budget")
    else:
        if any(p.name != ".render.lock" for p in output.iterdir()):
            raise ValueError("Start the render in an empty directory")
        write_json(output / "plan.json", plan)
        write_json(output / "input.json", blocks)
        write_json(budget_path, job)

    partial = output / "reading.partial.wav"
    final = output / "reading.wav"
    voice = DoubaoVoice()
    digest = hashlib.sha256()
    pcm_bytes = 0
    try:
        with wave.open(str(partial), "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            for index, (text, control) in enumerate(sections, start=1):
                data = _segment(voice, output, index, text, control, speaker)
                wav.writeframesraw(data)
                digest.update(data)
                pcm_bytes += len(data)
    finally:
        voice.close()
    with wave.open(str(partial), "rb") as wav:
        verified = hashlib.sha256()
        while data := wav.readframes(24000):
            verified.update(data)
        if wav.getnframes() * 2 != pcm_bytes or verified.digest() != digest.digest():
            raise RuntimeError("WAV verification failed")
    partial.replace(final)
    return final


def render(blocks, plan, output, max_cny, *, speaker=SPEAKER):
    sections = narration_sections(plan, blocks)
    if speaker not in ARTICLE_SPEAKERS:
        raise ValueError("Unsupported article voice")
    bound = sum((len(text.strip().encode("utf-8")) + 16) * TTS_MICRO_PER_CHAR for text, _ in sections)
    if not max_cny.is_finite() or bound > max_cny * 1_000_000:
        raise ValueError("TTS reservation exceeds the requested budget")
    output.mkdir(exist_ok=True)
    with FileLock(str(output / ".render.lock"), timeout=0):
        return _render_locked(blocks, plan, sections, output, max_cny, speaker, bound)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("prepare", help="Write the model's directing instructions, input and schema")
    prepare.add_argument("article", type=Path, help="JSON array of original paragraphs")
    prepare.add_argument("request", type=Path)
    synth = actions.add_parser("render", help="Synthesize a verified reading plan")
    synth.add_argument("article", type=Path)
    synth.add_argument("plan", type=Path)
    synth.add_argument("output", type=Path, help="Directory for new or resumed audio and receipts")
    synth.add_argument("--speaker", choices=ARTICLE_SPEAKERS, default=SPEAKER)
    synth.add_argument("--max-cny", required=True, type=Decimal)
    args = parser.parse_args()
    blocks = read_json(args.article)
    if args.action == "prepare":
        write_json(args.request, director_request(blocks))
    else:
        print(render(blocks, read_json(args.plan), args.output, args.max_cny, speaker=args.speaker))


if __name__ == "__main__":
    main()
