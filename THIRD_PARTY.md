# Third-party software

## Voice, native DSH and desktop source update

Voice sources are now included. `agent_service/_vendor/NOTICE` and adjacent
complete license texts cover Pipecat feature extraction (BSD-2-Clause, with
Apache-2.0 portions), Open-LLM-VTuber adaptations and WorkBuddy-pet's MIT window
interaction pattern. No upstream character artwork is included.

Voice requirements declare sounddevice, pywebrtc-audio, Silero VAD, sherpa-onnx,
Mem0/Fastembed/Qdrant, APScheduler and their dependencies; each retains its own
distribution license. Models are downloaded separately under the publisher
licenses recorded in setup code and assets/voice_wake/MODEL_CARD.md. Cloud API
implementations do not grant provider accounts, voices or credits.

Native DeepSeek Harness (MIT) and agent-desktop v1.3.1 (Apache-2.0) are separate
installed runtimes called through guarded adapters. Their executable/node
dependency trees are not copied into Git. See integrations/dsh-native/README.md.
The public geometric avatar and its generator are original MIT project assets.

Jarvis is distributed under the MIT License. Third-party dependencies retain their own licenses and notices; they are not relicensed by the project. A small MIT-licensed Windows-Use annotation adaptation is included; its complete notice and the Winapp/MCP notices are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Optional executable runtimes and their dependencies are obtained separately and are not bundled.

The desktop dependency pins currently documented by the project are:

| Package | Version / condition | Use |
| --- | --- | --- |
| Pillow | 11.3.0 (host) | Selected-window annotation |
| requests | 2.34.2 | HTTP requests |
| beautifulsoup4 | 4.15.0 | HTML parsing |
| playwright | 1.61.0 | Browser automation |
| openpyxl | 3.1.5 | Spreadsheet files |
| pywinauto | 0.6.9 (Windows) | Windows UI automation |
| comtypes | 1.4.17 (Windows) | COM automation |
| pywin32 | 312 (Windows) | Windows integration |
| lxml | 6.1.1 | XML processing |
| tzdata | 2026.2 | Time-zone data fallback |

`pytest==8.4.2` is a development/test dependency, not a runtime dependency. The versions above reflect the project environment, not an independent license audit. Consult each package's own distribution metadata and license before redistribution. Python and Microsoft Edge/WPS Office are separately installed software and are not bundled here.
Optional integrations: Microsoft winappCli 0.7.1 (MIT), CursorTouch Windows-MCP at the commit pinned in `requirements-windows-mcp.txt` (MIT), and the isolated OCR dependency set in `requirements-windows-vision.txt`. Each transitive dependency retains its own license. Windows-Use adaptation source and license are recorded in the complete notices. These integrations do not import an upstream agent execution loop.

## Optional legacy Volcengine WebSocket sample

The historical helper tts/protocols_.py came from the provider's bidirectional
WebSocket demo. Its redistribution permission was not established for this
release, so its bytes are not published or included in the public voice bundle.
The current realtime companion uses the SSE implementation in voice_cloud.py
and does not need this helper. To develop the optional legacy tts/volc.py path,
obtain the dependency yourself under the provider's terms from the
[official protocol page](https://www.volcengine.com/docs/6561/2532486) and point
JARVIS_TTS_PROTOCOL_PATH at your local copy. The project MIT grant does not
relicense that external sample. Do not add it to a redistributed bundle.

SoundCard 0.4.6 (BSD-3-Clause) is used only for default endpoint discovery in a separate process. The complete license is in agent_service/_vendor/SOUNDCARD-LICENSE; actual capture/playback still uses sounddevice.

Native voice streaming uses ijson 3.6.0 for incremental JSON parsing. The [upstream notices](agent_service/_vendor/IJSON-LICENSE) cover ijson under BSD 3-Clause and its bundled YAJL under ISC.
