# Article narration

Read a Chinese article aloud as a 24 kHz mono WAV using your existing Doubao TTS 2.0 voice profile. You provide the paragraphs and approve the reading plan. Each section pairs the original words with separate directions for pace and expression.

## Prepare a plan offline

Use Python 3.12 with the dependencies in `requirements-voice-cloud.txt`. Run from the project root. Save your own paragraphs in `article.json` as a UTF-8 JSON array. For example,

```json
["合唱团上午九点开始排练。", "最后一排的同学听到指挥说：“我们再来一次！”"]
```

```powershell
python -m tools.article_reading prepare article.json director-request.json
```

The new file contains numbered source units, available styles and the response schema. You can write the plan yourself or use the request with a compatible model you choose. The prepare command runs locally. Sending the request to a model shares the article with that provider.

Save the approved plan as `plan.json`. Each section covers consecutive units and the full set of sections must cover every unit in order exactly once. For the two-unit example above,

```json
{
  "overall_style": "像在排练室里给朋友讲一件小事。",
  "sections": [
    {"start": 1, "end": 2, "style": "storytelling", "speech_rate": -5, "direction": "前一句平稳，读到指挥的引语时稍微提起声音。"}
  ]
}
```

## Render and verify

Complete the voice setup using your own credentials and usage authorization. In a new shell, point `JARVIS_VOICE_HOME` at the same local profile used during setup. A project-root voice profile uses the default when this variable is unset. [Voice installation](VOICE_INSTALL.md)

```powershell
$env:JARVIS_VOICE_HOME = Read-Host "Absolute path to your configured voice profile"
python -m tools.article_reading render article.json plan.json reading-output --max-cny 1.00
```

Rendering sends the article sections and their directions to the configured speech provider. The example authorizes a reservation ceiling of CNY 1.00 for this reading. The tool computes the ceiling needed across all sections before dispatch and also enforces the profile's ledger and pending-reservation checks. Service availability and charges depend on your account. The default stock voice is `zh_female_vv_uranus_bigtts`. To select the supported male voice, add `--speaker zh_male_m191_uranus_bigtts`.

Choose an empty output directory for a new reading. A successful run yields `reading.wav` after checking its PCM against the settled section receipts. To resume, repeat the same command with the same paragraphs, plan, voice, ceiling and directory. A matching, settled section is reused. An unknown request or an audio hash mismatch stops the render for review. Keep the output directory private: it contains the source article, plan, audio and local receipts.
