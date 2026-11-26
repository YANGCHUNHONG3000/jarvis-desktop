// SPDX-License-Identifier: MIT

// End an utterance at a real clause boundary so the next clause can wait for
// the microphone. A native pause event can precede acoustic silence by hundreds
// of milliseconds. Do not use it as evidence of independent speech.
export function phraseChunks(text) {
  const clauses = text.match(/[\s\S]+?(?:[，、；：。！？!?\n]+[”’」』）)]*|[,.;:](?=\s|$)|$)/gu) || [];
  const chunks = [];
  let part = "";
  for (const clause of clauses) {
    part += clause;
    const units = part.match(/\p{Script=Han}|[\p{L}\p{N}]+/gu) || [];
    if (units.length < 5) continue;
    chunks.push(part);
    part = "";
  }
  if (part) chunks.push(part);
  return chunks.flatMap(clause => {
    // Punctuation-free dictation can still be several paragraphs long.
    // Preserve words when possible and every source character in all cases.
    if (clause.length <= 24 || !/\p{Script=Han}/u.test(clause) && clause.length <= 140) return [clause];
    const words = typeof Intl.Segmenter === "function"
      ? Array.from(new Intl.Segmenter("zh", {granularity: "word"}).segment(clause), item => item.segment)
      : clause.match(/[a-zA-Z0-9]+|./gsu);
    const parts = [];
    let line = "", han = 0;
    for (const word of words.flatMap(item => item.match(/[\s\S]{1,140}/gu))) {
      const count = (word.match(/\p{Script=Han}/gu) || []).length;
      if (line && (han + count > 24 || line.length + word.length > 140) && /[\p{L}\p{N}]/u.test(word)) {
        parts.push(line);
        line = "";
        han = 0;
      }
      line += word;
      han += count;
    }
    if (line) parts.push(line);
    return parts;
  });
}

// A native pause/resume keeps its utterance and needs no cursor change. If a
// voice drops the utterance, replay from its last reported word/sentence start.
// Voices without boundary events can only recover the start of the current chunk.
export function createReadCursor(chunks) {
  let index = 0, submittedFrom = 0, lastBoundary = 0;
  return {
    get text() { return chunks[index]?.slice(submittedFrom) || ""; },
    get hasNext() { return index + 1 < chunks.length; },
    boundary(charIndex) {
      const chunk = chunks[index];
      if (!chunk || !Number.isSafeInteger(charIndex) || charIndex < 0) return;
      const absolute = submittedFrom + charIndex;
      if (absolute <= lastBoundary || absolute >= chunk.length) return;
      // Web Speech offsets are UTF-16 indices. Disregard a broken boundary
      // inside a surrogate pair so a replacement utterance cannot lose a glyph.
      const code = chunk.charCodeAt(absolute);
      if (code >= 0xdc00 && code <= 0xdfff) return;
      lastBoundary = absolute;
    },
    restart() {
      submittedFrom = lastBoundary;
      return this.text;
    },
    complete() {
      if (index < chunks.length) index++;
      submittedFrom = lastBoundary = 0;
    }
  };
}

// Positions in a canonical mono 24 kHz PCM WAV with a 44-byte header. Measure the rendered voice so the listener parks in a real
// pause even when punctuation and the speaker's phrasing do not line up.
export function voicedFrames(buffer) {
  if (!buffer || buffer.byteLength < 44) return null;
  const wav = new DataView(buffer);
  if (wav.getUint32(0) !== 0x52494646 || wav.getUint32(8) !== 0x57415645 ||
      wav.getUint32(12) !== 0x666d7420 || wav.getUint32(16, true) !== 16 ||
      wav.getUint16(20, true) !== 1 || wav.getUint16(22, true) !== 1 ||
      wav.getUint32(24, true) !== 24000 || wav.getUint16(34, true) !== 16 ||
      wav.getUint32(36) !== 0x64617461 || wav.getUint32(40, true) !== buffer.byteLength - 44 ||
      (buffer.byteLength - 44) % 2 !== 0) return null;
  const samplesPerFrame = 480; // 20 ms.
  const frames = Math.floor((buffer.byteLength - 44) / (2 * samplesPerFrame));
  const voiced = new Uint8Array(frames);
  for (let frame = 0; frame < frames; frame++) {
    const offset = 44 + frame * samplesPerFrame * 2;
    let power = 0, peak = 0;
    for (let i = 0; i < samplesPerFrame; i++) {
      const sample = wav.getInt16(offset + 2 * i, true);
      power += sample * sample;
      peak = Math.max(peak, Math.abs(sample));
    }
    voiced[frame] = Number(power > samplesPerFrame * 100 * 100 || peak > 400);
  }
  return voiced;
}

export function replyPauses(buffer, voiced = voicedFrames(buffer)) {
  if (!voiced) return [];
  const positions = [];
  let quietFrames = 0, voicedFrames = 0, heardSpeech = false, pendingAt = null;
  for (let frame = 0; frame < voiced.length; frame++) {
    if (!voiced[frame]) {
      quietFrames++;
      voicedFrames = 0;
      pendingAt = null;
      continue;
    }
    if (heardSpeech && quietFrames >= 8) pendingAt = (frame - quietFrames + 4) / 50;
    quietFrames = 0;
    voicedFrames++;
    if (voicedFrames < 3) continue;
    heardSpeech = true;
    if (pendingAt !== null && pendingAt >= 0.36 &&
        (!positions.length || pendingAt - positions[positions.length - 1] >= 1.2)) positions.push(pendingAt);
    pendingAt = null;
  }
  return positions;
}

// The caller supplies the text and audible frames for one phrase.
// Estimate grapheme boundaries over its audible frames. Silence never advances
// the caption, including leading padding, punctuation gaps and a parked player.
export function phraseCaption(text, voiced) {
  const graphemes = typeof Intl.Segmenter === "function"
    ? Array.from(new Intl.Segmenter("zh").segment(text), item => item.segment) : Array.from(text);
  const audible = [];
  for (let i = 0; i < (voiced?.length || 0); i++) if (voiced[i]) audible.push(i);
  const offsets = [], times = [];
  let weight = 0, offset = 0;
  for (const glyph of graphemes) {
    offset += glyph.length;
    // Punctuation and spaces appear with the word that precedes them.
    weight += /[\p{P}\p{Z}\s]/u.test(glyph) ? 0 : /\p{Script=Latin}/u.test(glyph) ? .45 : 1;
    times.push(weight);
    offsets.push(offset);
  }
  for (let i = 0; i < times.length; i++) {
    const frame = Math.max(0, Math.ceil(times[i] * audible.length / (weight || 1)) - 1);
    times[i] = audible.length ? (audible[frame] + 1) / 50 : Infinity;
  }
  return seconds => {
    let n = 0;
    while (n < times.length && times[n] <= seconds) n++;
    return text.slice(0, offsets[n - 1] || 0);
  };
}

// Work from settled synthesis boundaries. A user's words cannot be an echo
// of a later part that the player hasn't reached. Keep the preceding three
// seconds for room decay and transcripts delivered after the sound.
export function playedReference(text, header, durationSeconds) {
  const fallback = () => text;
  if (!header || header.length > 4096 || !Number.isFinite(durationSeconds)) return fallback;
  let ends;
  try { ends = JSON.parse(header); } catch { return fallback; }
  if (!Array.isArray(ends) || ends.length < 2) return fallback;
  let frames = 0, offset = 0;
  for (const pair of ends) {
    if (!Array.isArray(pair) || pair.length !== 2) return fallback;
    const [f, i] = pair;
    if (!Number.isSafeInteger(f) || !Number.isSafeInteger(i) || f <= frames || i <= offset ||
        i > text.length || (text.charCodeAt(i) & 0xfc00) === 0xdc00) return fallback;
    frames = f;
    offset = i;
  }
  if (offset !== text.length || Math.abs(frames - durationSeconds * 24000) > 1) return fallback;
  return seconds => {
    if (!Number.isFinite(seconds) || seconds < 0) return text;
    const frame = Math.min(frames - 1, Math.floor(seconds * 24000));
    const first = ends.findIndex(([end]) => end > frame - 3 * 24000);
    const last = ends.findIndex(([end]) => end > frame);
    return text.slice(first ? ends[first - 1][1] : 0, ends[last][1]);
  };
}

// Map 16 kHz sample offsets in two independently checked windows to the
// same microphone clock. Overlapping requests can see the same syllable.
export function playingVoiceEvidence(first, startMs, endMs, spans) {
  const runs = spans === true ? [] : spans.map(([a, b]) => [startMs + a / 16, startMs + b / 16]);
  const sustained = runs.find(([a, b]) => b - a >= 320);
  const current = {startMs, endMs, throughMs: runs.at(-1)?.[1] ?? endMs, sustained,
    expiresMs: endMs + (sustained ? 3000 : 1200), disjointFrom: spans === true ? endMs + 20 : undefined};
  if (!first || endMs > first.expiresMs) return current;
  // Adjacent syllables can be brief. To bridge a longer gap in attribution
  // require sustained independent speech on both sides of the gap.
  const fresh = runs.some(([a, b]) => b - Math.max(a, first.throughMs) >= 96 &&
    (a - first.throughMs <= 320 || first.sustained && b - a >= 320 && a - first.sustained[1] <= 2000));
  // A later analysis can lose the final consonant or part of the vowel. A
  // new window still corroborates sustained speech well past the first 192
  // ms when the starts of the two supported regions are themselves distinct.
  const laterRegion = first.sustained && endMs - first.endMs >= 160 && runs.some(([a, b]) =>
    b - a >= 320 && a - first.sustained[0] >= 192 && a <= first.sustained[1]);
  if (fresh || laterRegion || spans === true && startMs >= first.endMs - 1) return {...first, confirmed: true};
  // A duplicate carries no new onset or lease on the evidence. A separate
  // unsupported burst starts a new candidate for subsequent observations.
  return runs[0]?.[0] > first.throughMs || sustained && !first.sustained ? current : first;
}
