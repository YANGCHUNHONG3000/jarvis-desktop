# Jarvis — Desktop and Voice Assistant

[中文说明](README.zh-CN.md) · [Desktop setup](docs/QUICKSTART.md) · [Voice setup](docs/VOICE_INSTALL.md) · [Release checks](docs/RELEASE_CHECKS.md)

Jarvis is an independent Windows personal assistant developed through human–AI collaboration. This repository contains its desktop agent, native voice assistant, local memory, installers and tests.

## November 26 update

- Compare two local UTF-8 CSV files with `python run_jarvis_office.py --compare-csv before.csv after.csv`. The command reports changed fields by row and column and treats formulas and identifiers as text.
- Native voice chat can start speaking the first validated sentence while the rest of an answer is arriving. The [article narration CLI](docs/ARTICLE_NARRATION.md) can turn your own paragraphs and an approved reading plan into a WAV file.
- The [browser speech modules](web/README.md) expose echo comparison, interruption checks and caption timing. They run in a browser or Node.js with no service credentials.
- Python applications can [check a time window](agent_service/daily_window_feasibility.py) against opening hours, a last-entry cutoff and the required length of a visit. The calculator accepts timestamps with explicit UTC offsets and works offline. [Worked examples](tests/test_daily_window_feasibility.py)

## Implemented capabilities

- Chinese ASR/LLM/TTS conversation, local wake-word gating, headphone interruption, configurable startup presentation and a six-state desktop avatar. The realtime setup uses your own DeepSeek and Doubao voice API access.
- Automatic default-device change recovery after safe stream shutdown; stopped sessions stay stopped. Optional voice requests can route bounded text-output work to an explicitly enabled local WorkBuddy instance.
- Cross-session local memory with review, correction, disabling and restoring of records; user preferences and optional proactive contact. Quiet requests and explicit stop take precedence.
- Optional search, public-page reading and explicitly selected images/screenshots. Private, dynamic and login-only pages are not guaranteed.
- Supported browser interaction and WPS Word/Excel copy editing with reviewed scope, format/formula preservation, source verification and artifact handoff.
- Native DSH integration with guarded Winapp, Windows-MCP and agent-desktop routes; supported mixed-task and remaining-step recovery. External runtimes are obtained separately.
- Persistent usage ledgers, durable receipts and refusal to replay unknown effects. Local diagnostic export excludes keys, recordings, conversation bodies, memory contents and raw provider responses.

The desktop and voice entry points are included. A unified voice-to-any-application agent, arbitrary self-modifying code and general desktop autonomy remain in development. Skills/adapters have bounded reviewed support. Some native restart cases remain unresolved; see the release checks. Sign-in and CAPTCHA are local human handoffs.

## Start on Windows

For voice, keep the complete directory and run **启动贾维斯语音.cmd**. Read [voice setup](docs/VOICE_INSTALL.md), prepare the isolated environment, and enter your own credentials and usage consent locally. Provider APIs may charge for usage.

For desktop development with Python 3.12:

```powershell
python -m pip install -r requirements-desktop.txt
python run_jarvis_assistant.py
```

Use the dependency set for your entry point. Memory and optional native tools use separate environments. Model weights, API credits, WPS/Edge installers and activated Office adapter qualifications are not included. Fresh-machine installation still needs local setup and acceptance.

## Long-term direction

An independent personal voice assistant that understands tasks, finds existing skills, proposes missing adapters, tests and reviews them in isolation, then enables them gradually with rollback. Work and daily-life support should extend across computers and future frontends. Robots, smart glasses, hands-free access for people with motor impairments, and accessible reading/navigation are **planned applications**, not delivered hardware integrations or validated assistive/medical products.

## Privacy and license

New users bring their own credentials. Voice and desktop model permissions are separate setup decisions. Never bypass unresolved reservations or commit keys, recordings, emails, memory databases or captured documents.

The public avatar is original MIT geometric artwork reproducible with tools/generate_public_avatar.py; locally customized character art is excluded. Models and dependencies keep their own licenses; see [third-party software](THIRD_PARTY.md). Project code and public geometric art use the MIT license.

## Core creators

- **[YANGCHUNHONG3000](https://github.com/YANGCHUNHONG3000)** — project initiator, product direction and maintainer.
- **ChatGPT / Codex (AI development collaborator)** — architecture, implementation, debugging, testing, review and documentation.

Project and release decisions remain with the human maintainer.

The optional legacy bidirectional WebSocket demo is not redistributed; its local setup and terms are described in THIRD_PARTY.md. The current SSE voice companion is complete without it.
