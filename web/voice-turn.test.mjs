// SPDX-License-Identifier: MIT
import assert from "node:assert/strict";
import test from "node:test";
import {classify, compatibleLead} from "./transcript-echo.mjs";
import {
  createReadCursor, phraseCaption, phraseChunks, playedReference,
  playingVoiceEvidence, replyPauses, voicedFrames,
} from "./playback-timing.mjs";

// A 24 kHz mono WAV in memory. One level per 20 ms frame.
function makeWav(levels) {
  const pcmBytes = levels.length * 480 * 2;
  const buffer = new ArrayBuffer(44 + pcmBytes);
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  const tag = (offset, text) => bytes.set(new TextEncoder().encode(text), offset);
  tag(0, "RIFF");
  view.setUint32(4, 36 + pcmBytes, true);
  tag(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 24000, true);
  view.setUint32(28, 48000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  tag(36, "data");
  view.setUint32(40, pcmBytes, true);
  for (const [frame, level] of levels.entries()) {
    for (let i = 0; i < 480; i++) {
      view.setInt16(44 + 2 * (frame * 480 + i), i % 2 ? -level : level, true);
    }
  }
  return buffer;
}

test("echo comparison normalizes Mandarin numbers and full-width characters", () => {
  assert.deepEqual(classify("第１２页", "请打开第十二页。", {final: true}), {kind: "echo", text: ""});
});

test("a final transcript can retain new words after a played prefix", () => {
  const heard = "继续读取下一段，窗外下雨了吗？";
  assert.deepEqual(classify(heard, "继续读取下一段。", {final: true}), {kind: "speech", text: "窗外下雨了吗？"});
});

test("a short interim remains provisional and a final stop is recognized", () => {
  assert.equal(classify("停", "继续播放").kind, "ambiguous");
  assert.equal(classify("暂停", "继续播放").kind, "candidate");
  assert.deepEqual(classify("停", "继续播放", {final: true}), {kind: "speech", text: "停"});
});

test("a revision can preserve the opening after a filler or a homophone", () => {
  assert.equal(compatibleLead("嗯蓝色", "兰色的方块"), true);
  assert.equal(compatibleLead("蓝色", "先说完再找蓝色"), false);
});

test("chunking preserves punctuation, whitespace and unpunctuated long text", () => {
  const text = "把第一段读完，\n然后读第二段。" + "继续向前".repeat(40);
  const chunks = phraseChunks(text);
  assert.ok(chunks.length > 2);
  assert.equal(chunks.join(""), text);
  assert.deepEqual(phraseChunks(""), []);
});

test("restart uses a UTF-16 boundary and complete advances exactly one phrase", () => {
  const cursor = createReadCursor(["甲🍵乙。", "再见。"]);
  cursor.boundary(2); // Inside the emoji.
  assert.equal(cursor.restart(), "甲🍵乙。");
  cursor.boundary(3);
  assert.equal(cursor.restart(), "乙。");
  assert.equal(cursor.hasNext, true);
  cursor.complete();
  assert.equal(cursor.restart(), "再见。");
  assert.equal(cursor.hasNext, false);
  cursor.complete();
  assert.equal(cursor.text, "");
});

test("a decoded reply exposes a pause inside two audible runs", () => {
  const levels = [...Array(5).fill(0), ...Array(25).fill(800),
    ...Array(10).fill(0), ...Array(8).fill(500), ...Array(8).fill(0)];
  const wav = makeWav(levels);
  const frames = voicedFrames(wav);
  assert.deepEqual([...frames], levels.map(level => Number(level > 0)));
  assert.deepEqual(replyPauses(wav, frames), [0.68]);
  assert.deepEqual(replyPauses(makeWav(Array(24).fill(0))), []);
});

test("unsupported WAV layouts produce no timing information", () => {
  const wav = makeWav([600, 600]);
  new DataView(wav).setUint32(24, 16000, true);
  assert.equal(voicedFrames(wav), null);
  assert.deepEqual(replyPauses(wav), []);
  assert.equal(voicedFrames(new ArrayBuffer(8)), null);
});

test("caption progress follows audible frames and preserves graphemes", () => {
  const frames = voicedFrames(makeWav([0, 0, 500, 500, 0, 0, 500, 500, 0]));
  const at = phraseCaption("甲，🍵。", frames);
  assert.equal(at(0.04), "");
  assert.equal(at(0.08), "甲，");
  assert.equal(at(0.12), "甲，");
  assert.equal(at(0.16), "甲，🍵。");
  assert.equal(phraseCaption("甲", new Uint8Array(10))(20), "");
});

test("the player's reference excludes the upcoming phrase", () => {
  const text = "先说甲。再说乙。最后丙。";
  const reference = playedReference(text, "[[96000,4],[192000,8],[288000,12]]", 12);
  assert.equal(reference(0.5), "先说甲。");
  assert.equal(reference(5), "先说甲。再说乙。");
  assert.equal(reference(11.5), "最后丙。");
  assert.equal(playedReference(text, "[]", 12)(1), text);
});

test("repeated samples have one vote; a later voiced tail confirms an interruption", () => {
  const first = playingVoiceEvidence(null, 0, 1000, [[8000, 12800]]);
  const duplicate = playingVoiceEvidence(first, 200, 1200, [[4800, 9600]]);
  assert.equal(duplicate.confirmed, undefined);
  const next = playingVoiceEvidence(duplicate, 500, 1500, [[4800, 9600]]);
  assert.equal(next.confirmed, true);
  assert.equal(next.startMs, 0);
});

test("expired evidence starts a new candidate", () => {
  const first = playingVoiceEvidence(null, 0, 1000, [[8000, 12800]]);
  const next = playingVoiceEvidence(first, 3000, 4000, [[8000, 12800]]);
  assert.equal(next.confirmed, undefined);
  assert.equal(next.startMs, 3000);
});
