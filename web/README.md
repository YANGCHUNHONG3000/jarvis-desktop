# Browser voice components

These MIT-licensed ES modules help a browser voice interface handle interruptions and show captions in time with a reply. They operate on text, sample offsets and audio buffers supplied by the host application. Both run in a modern browser or Node.js without installing packages.

## Compare an interruption with playback

Pass the text already heard through the speakers and the recognizer's transcript. For a final result, `classify` can return just the new words after an echoed prefix.

```js
import {classify, compatibleLead} from "./transcript-echo.mjs";

const heard = "继续读取下一段，窗外下雨了吗？";
const result = classify(heard, "继续读取下一段。", {final: true});
// {kind: "speech", text: "窗外下雨了吗？"}
const sameOpening = compatibleLead("窗外", result.text); // true
```

The other classifications are `echo`, `ambiguous` and `candidate`. A candidate is a provisional interruption while recognition is still in progress. Pass the previous interim transcript as `previous` to compare revisions. The matching rules include Mandarin numbers, common homophones and short replies.

## Time a caption and resume playback

```js
import {phraseCaption, replyPauses, voicedFrames} from "./playback-timing.mjs";

// wavBuffer is an ArrayBuffer containing one synthesized phrase.
const frames = voicedFrames(wavBuffer);
if (frames) {
  const captionAt = phraseCaption(phraseText, frames);
  const pauses = replyPauses(wavBuffer, frames); // seconds into the clip
  audio.addEventListener("timeupdate", () => {
    captionNode.textContent = captionAt(audio.currentTime);
  });
}
```

`voicedFrames` accepts mono 24 kHz, signed 16-bit little-endian PCM with a standard 44-byte WAV header. Each flag covers 20 ms. Captions estimate progress from audible frames, so leading or interior silence holds the text still. Unsupported layouts return `null`.

- `phraseChunks(text)` splits text for native speech synthesis. Pass the chunks to `createReadCursor`. Feed UTF-16 boundary offsets into `cursor.boundary`, use `cursor.restart()` if the current utterance needs resubmitting, and call `cursor.complete()` after a chunk finishes.
- `playedReference(text, boundariesJSON, durationSeconds)` returns the phrase text eligible for echo comparison at a playback time. Each boundary pairs a cumulative 24 kHz sample count with a cumulative UTF-16 text offset. The helper includes a short lookback for room echo. Invalid boundaries fall back to the full supplied text.
- `playingVoiceEvidence(previous, startMs, endMs, spans)` compares successive windows that the caller has already checked for independent voice. Supply validated, ordered ranges of 16 kHz samples relative to each window and timestamps on one microphone clock. Feed the returned state into the next positive window. Its `confirmed` flag marks corroboration and its `startMs` retains the first candidate window. Start over when the capture stream or reply changes.

## Run the offline checks

From the repository root, run `node --test web/voice-turn.test.mjs`. The fixtures generate their own waveforms and transcripts in memory. The suite checks the algorithms independently of microphone hardware, live recognition, speech synthesis and the hosted application.
