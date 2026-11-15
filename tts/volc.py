"""Volcengine V3 bidirectional TTS provider.

One logical assistant reply owns one server-side Session. Text can be appended
with multiple TaskRequest messages while a receiver coroutine concurrently
forwards AudioOnlyServer payloads to the synchronous TTS worker.

Important production assumptions:
- ``_probe_stream_input.py`` has passed for this account/model/voice.
- audio format is raw PCM16 mono at ``PCM_SR``.
- one active TTS session at a time; a second WebSocket is pre-warmed for the
  next reply because the current deployment historically reconnects after each
  SessionFinished.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import itertools
import json
import os
from pathlib import Path
import queue as thread_queue
import ssl
import sys
import threading
import time
from typing import Iterator
import uuid

import websockets

from config import (
    PCM_SR,
    VOLC_API_KEY,
    VOLC_MODEL,
    VOLC_SPEAKER,
    VOLC_WSS_URL,
)
from tts.provider import TTSStreamSession
from utils.logger import get_logger
from utils.payloads import PCMChunk, Sentence, TTSProviderError, TTSTimeoutError


logger = get_logger("tts.volc")

CONNECT_TIMEOUT_SECONDS = 10.0
SESSION_START_TIMEOUT_SECONDS = 10.0
COMMAND_QUEUE_MAXSIZE = 64
AUDIO_QUEUE_MAXSIZE = 512
LEGACY_FIRST_AUDIO_TIMEOUT_SECONDS = 15.0
LEGACY_SESSION_FINISH_TIMEOUT_SECONDS = 20.0

HEADERS = {
    "X-Api-Key": VOLC_API_KEY,
    "X-Api-Resource-Id": "seed-tts-2.0",
}


def _load_protocols():
    try:
        # 优先包内相对导入：protocols_.py 已正式放在 tts 包内，无需 sys.path。
        from .protocols_ import (  # type: ignore
            EventType,
            Message,
            MsgType,
            MsgTypeFlagBits,
            receive_message,
            start_connection,
            start_session,
        )
    except ModuleNotFoundError as exc:
        # 不是“包内模块缺失”就不能静默回退（可能是它依赖的其他模块缺）；
        # 只有明确缺 tts.protocols_ / protocols_ 才回退到 sys.path 候选。
        if exc.name not in {"tts.protocols_", "protocols_"}:
            raise
        return _load_protocols_fallback()
    except ImportError:
        return _load_protocols_fallback()

    return (
        EventType,
        Message,
        MsgType,
        MsgTypeFlagBits,
        receive_message,
        start_connection,
        start_session,
    )


def _load_protocols_fallback():
    """包内导入失败时的 sys.path 兜底（旧机制保留，兼容非包场景）。"""
    override = os.getenv("JARVIS_TTS_PROTOCOL_PATH", "").strip()
    repo_root = Path(__file__).resolve().parents[1]
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.extend(
        [
            repo_root / "tts",
            repo_root / "tts_ws_doc" / "TTS Websocket Bidirection protocols",
            Path(__file__).resolve().parent
            / "tts_ws_doc"
            / "TTS Websocket Bidirection protocols",
        ]
    )

    for path in candidates:
        if (path / "protocols_.py").is_file():
            sys.path.insert(0, str(path))
            break
    else:
        raise RuntimeError(
            "Cannot find protocols_.py. Set JARVIS_TTS_PROTOCOL_PATH to the "
            "directory containing protocols_.py."
        )

    from protocols_ import (  # type: ignore
        EventType,
        Message,
        MsgType,
        MsgTypeFlagBits,
        receive_message,
        start_connection,
        start_session,
    )

    return (
        EventType,
        Message,
        MsgType,
        MsgTypeFlagBits,
        receive_message,
        start_connection,
        start_session,
    )


EventType = Message = MsgType = MsgTypeFlagBits = None
receive_message = start_connection = start_session = None
_protocols_loaded = False
_protocols_lock = threading.Lock()


def _ensure_protocols():
    """Require the external legacy dependency only when its provider is used.

    Deterministic orchestration and the current SSE companion must not load a
    separately obtained legacy sample merely by importing the provider registry.
    Missing dependencies fail before an engine loop or network activity begins.
    """
    global EventType, Message, MsgType, MsgTypeFlagBits
    global receive_message, start_connection, start_session, _protocols_loaded
    with _protocols_lock:
        if not _protocols_loaded:
            (EventType, Message, MsgType, MsgTypeFlagBits,
             receive_message, start_connection, start_session) = _load_protocols()
            _protocols_loaded = True


@dataclass(frozen=True)
class _SessionFailure:
    error: BaseException


class _SessionEnd:
    pass


_SESSION_END = _SessionEnd()
_FINISH_COMMAND = object()
_CANCEL_COMMAND = object()


def _provider_error(message: str, *, reason: str) -> TTSProviderError:
    try:
        return TTSProviderError(message, reason=reason)
    except TypeError:
        exc = TTSProviderError(message)
        try:
            setattr(exc, "reason", reason)
        except Exception:
            pass
        return exc


def _message(event, session_id: str, payload: dict | bytes) -> bytes:
    if isinstance(payload, dict):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    else:
        raw = payload
    return Message(
        type=MsgType.FullClientRequest,
        flag=MsgTypeFlagBits.WithEvent,
        event=event,
        session_id=session_id,
        payload=raw,
    ).marshal()


def _feed_watchdog(name: str) -> None:
    try:
        from utils.queues import feed_watchdog

        feed_watchdog(name)
    except Exception:
        pass


def _ws_is_closed(ws) -> bool:
    if ws is None:
        return True
    closed = getattr(ws, "closed", None)
    if closed is not None:
        return bool(closed)
    state = getattr(ws, "state", None)
    if state is None:
        return False
    name = getattr(state, "name", str(state)).upper()
    return name in {"CLOSED", "CLOSING"}


class VolcTTSStreamSession(TTSStreamSession):
    """Thread-safe facade for one active bidirectional Volc Session."""

    def __init__(
        self,
        *,
        engine: "VolcTTSEngine",
        ws,
        session_id: str,
        conversation_id: str,
        sentence_id: int,
    ) -> None:
        self._engine = engine
        self._loop = engine.loop
        self._ws = ws
        self._session_id = session_id
        self._conversation_id = conversation_id
        self._sentence_id = sentence_id

        self._audio_queue: thread_queue.Queue[
            bytes | _SessionFailure | _SessionEnd
        ] = thread_queue.Queue(maxsize=AUDIO_QUEUE_MAXSIZE)
        self._command_queue: asyncio.Queue[object] = asyncio.Queue(
            maxsize=COMMAND_QUEUE_MAXSIZE
        )

        self._input_finished = threading.Event()
        self._finished = threading.Event()
        self._cancel_requested = threading.Event()
        self._runner_future = None
        self._text_seq = 0
        self._first_audio_seen = False
        self._started_monotonic = time.monotonic()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def input_finished(self) -> bool:
        return self._input_finished.is_set()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    def _start(self) -> None:
        self._runner_future = asyncio.run_coroutine_threadsafe(
            self._run(), self._loop
        )

    def send_text(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if self._input_finished.is_set():
            raise RuntimeError("send_text() after finish_input()")
        if self._finished.is_set():
            raise RuntimeError("send_text() on finished TTS session")
        future = asyncio.run_coroutine_threadsafe(
            self._command_queue.put(clean), self._loop
        )
        future.result(timeout=2.0)

    def finish_input(self) -> None:
        if self._input_finished.is_set() or self._finished.is_set():
            return
        self._input_finished.set()
        future = asyncio.run_coroutine_threadsafe(
            self._command_queue.put(_FINISH_COMMAND), self._loop
        )
        future.result(timeout=2.0)

    def get_audio(self, timeout: float = 0.0) -> bytes | None:
        try:
            item = self._audio_queue.get(timeout=max(0.0, timeout))
        except thread_queue.Empty:
            return None

        if isinstance(item, _SessionFailure):
            error = item.error
            if isinstance(error, BaseException):
                raise error
            raise RuntimeError(str(error))
        if item is _SESSION_END:
            return None
        return item

    def cancel(self) -> None:
        if self._finished.is_set() or self._cancel_requested.is_set():
            return
        self._cancel_requested.set()

        # Always close the active socket. The sender coroutine may already have
        # returned after FinishSession, so merely enqueueing a cancel command
        # could otherwise leave the receiver streaming old audio until the
        # server naturally finishes. output_epoch is still the final PCM fence.
        try:
            close_future = asyncio.run_coroutine_threadsafe(
                self._ws.close(), self._loop
            )
            close_future.result(timeout=1.0)
        except Exception:
            pass

    async def _run(self) -> None:
        sender = asyncio.create_task(
            self._sender_loop(), name=f"VolcSender-{self._session_id[:8]}"
        )
        receiver = asyncio.create_task(
            self._receiver_loop(), name=f"VolcReceiver-{self._session_id[:8]}"
        )

        error: BaseException | None = None
        try:
            done, pending = await asyncio.wait(
                {sender, receiver},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if sender in done:
                sender_error = sender.exception()
                if sender_error is not None:
                    error = sender_error
                else:
                    # finish_input/cancel was sent; receiver owns the remaining
                    # server lifecycle and audio drain.
                    try:
                        await receiver
                    except BaseException as exc:
                        error = exc
            elif receiver in done:
                receiver_error = receiver.exception()
                if receiver_error is not None:
                    error = receiver_error
                # SessionFinished or receive failure means no further text can
                # be accepted. Do not leave sender blocked on command_queue.
                if not sender.done():
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
        except BaseException as exc:
            error = exc
        finally:
            for task in (sender, receiver):
                if not task.done():
                    task.cancel()
            try:
                await self._ws.close()
            except Exception:
                pass

            if error is not None and not self._cancel_requested.is_set():
                wrapped = error
                if not isinstance(
                    error,
                    (
                        TTSProviderError,
                        TTSTimeoutError,
                        websockets.exceptions.ConnectionClosed,
                    ),
                ):
                    wrapped = _provider_error(
                        f"Volc stream failed: {error}", reason="provider"
                    )
                self._put_audio_control(_SessionFailure(wrapped))

            self._put_audio_control(_SESSION_END)
            self._finished.set()
            self._engine._on_session_finished(self)

    async def _sender_loop(self) -> None:
        while True:
            command = await self._command_queue.get()

            if command is _CANCEL_COMMAND:
                self._cancel_requested.set()
                try:
                    await self._ws.close()
                finally:
                    return

            if command is _FINISH_COMMAND:
                await self._ws.send(
                    _message(EventType.FinishSession, self._session_id, b"{}")
                )
                logger.info(
                    "TTS_STREAM_FINISH_SENT|"
                    f"session={self._session_id}|conv={self._conversation_id}|"
                    f"text_messages={self._text_seq}|"
                    f"ts={time.monotonic():.6f}"
                )
                _feed_watchdog("tts_finish_session")
                return

            text = str(command).strip()
            if not text:
                continue

            self._text_seq += 1
            payload = {
                "event": EventType.TaskRequest,
                "session_id": self._session_id,
                "req_params": {"text": text},
            }
            await self._ws.send(
                _message(EventType.TaskRequest, self._session_id, payload)
            )
            logger.info(
                "TTS_STREAM_TEXT_SENT|"
                f"session={self._session_id}|conv={self._conversation_id}|"
                f"seq={self._text_seq}|chars={len(text)}|"
                f"ts={time.monotonic():.6f}"
            )
            _feed_watchdog("tts_task_request")

    async def _receiver_loop(self) -> None:
        while True:
            response = await receive_message(self._ws)

            if response.type == MsgType.AudioOnlyServer:
                data = bytes(response.payload)
                if not data:
                    continue
                if not self._first_audio_seen:
                    self._first_audio_seen = True
                    logger.info(
                        "TTS_STREAM_FIRST_AUDIO|"
                        f"session={self._session_id}|conv={self._conversation_id}|"
                        f"latency_ms="
                        f"{(time.monotonic() - self._started_monotonic) * 1000:.1f}|"
                        f"bytes={len(data)}"
                    )
                _feed_watchdog("tts_pcm_chunk")
                try:
                    self._audio_queue.put_nowait(data)
                except thread_queue.Full as exc:
                    raise _provider_error(
                        "Volc audio queue full", reason="audio_queue_full"
                    ) from exc
                continue

            if (
                response.type == MsgType.FullServerResponse
                and response.event == EventType.SessionFinished
            ):
                logger.info(
                    "TTS_STREAM_SESSION_FINISHED|"
                    f"session={self._session_id}|conv={self._conversation_id}|"
                    f"ts={time.monotonic():.6f}"
                )
                _feed_watchdog("tts_session_finished")
                return

            if response.type == MsgType.Error:
                raise _provider_error(
                    f"Volc session error: {response.payload!r}",
                    reason="server_error",
                )

    def _put_audio_control(self, item) -> None:
        try:
            self._audio_queue.put_nowait(item)
        except thread_queue.Full:
            # Make room for the terminal/error signal. Dropping one old audio block
            # is preferable to leaving the worker blocked forever.
            try:
                self._audio_queue.get_nowait()
            except thread_queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(item)
            except thread_queue.Full:
                pass


class VolcTTSEngine:
    """Owns the only TTS asyncio loop and warm WebSocket lifecycle."""

    def __init__(self) -> None:
        _ensure_protocols()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="VolcTTSLoop",
            daemon=True,
        )
        self._ready = threading.Event()
        self._closed = threading.Event()

        self._warm_ws = None
        self._warm_lock: asyncio.Lock | None = None
        self._active_lock = threading.Lock()
        self._active_sessions: set[VolcTTSStreamSession] = set()

        self._thread.start()
        if not self._ready.wait(timeout=CONNECT_TIMEOUT_SECONDS + 2.0):
            raise RuntimeError("Volc TTS event loop did not become ready")

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._warm_lock = asyncio.Lock()
        self._loop.create_task(self._initial_warmup())
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.close()
            self._closed.set()

    async def _initial_warmup(self) -> None:
        try:
            await self._ensure_warm_connection()
            _feed_watchdog("tts_connection_started")
        except Exception as exc:
            logger.warning(f"TTS_WARMUP_FAILED|detail={exc}")

    async def _connect(self):
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False

        kwargs = {
            "open_timeout": CONNECT_TIMEOUT_SECONDS,
            "ssl": ssl_ctx,
            "max_size": None,
            # Volc can spend tens of seconds continuously streaming PCM while
            # not servicing a websocket keepalive ping. Application-level
            # session deadlines below are the authoritative liveness checks.
            "ping_interval": None,
        }
        parameters = inspect.signature(websockets.connect).parameters
        if "additional_headers" in parameters:
            kwargs["additional_headers"] = HEADERS
        else:
            kwargs["extra_headers"] = HEADERS

        ws = await websockets.connect(VOLC_WSS_URL, **kwargs)
        await start_connection(ws)
        response = await asyncio.wait_for(
            receive_message(ws), timeout=CONNECT_TIMEOUT_SECONDS
        )
        if response.type == MsgType.Error:
            await ws.close()
            raise _provider_error(
                f"Volc StartConnection failed: {response.payload!r}",
                reason="connection_start",
            )

        logger.info(f"TTS_CONNECTION_READY|ts={time.monotonic():.6f}")
        return ws

    async def _ensure_warm_connection(self) -> None:
        assert self._warm_lock is not None
        async with self._warm_lock:
            if self._warm_ws is not None and not _ws_is_closed(self._warm_ws):
                return
            self._warm_ws = await self._connect()

    async def _take_connection(self):
        assert self._warm_lock is not None
        async with self._warm_lock:
            ws = self._warm_ws
            self._warm_ws = None

        if ws is None or _ws_is_closed(ws):
            ws = await self._connect()

        # Build the next standby connection while the active session is running.
        self._loop.create_task(self._ensure_warm_connection())
        return ws

    def start_stream(
        self,
        *,
        conversation_id: str,
        sentence_id: int,
    ) -> VolcTTSStreamSession:
        future = asyncio.run_coroutine_threadsafe(
            self._start_stream_async(
                conversation_id=conversation_id,
                sentence_id=sentence_id,
            ),
            self._loop,
        )
        session = future.result(timeout=SESSION_START_TIMEOUT_SECONDS + 2.0)
        with self._active_lock:
            self._active_sessions.add(session)
        session._start()
        return session

    async def _start_stream_async(
        self,
        *,
        conversation_id: str,
        sentence_id: int,
    ) -> VolcTTSStreamSession:
        session_id = str(uuid.uuid4())
        payload = json.dumps(
            {
                "event": EventType.StartSession,
                "session_id": session_id,
                "req_params": {
                    "model": VOLC_MODEL,
                    "speaker": VOLC_SPEAKER,
                    "audio_params": {
                        "format": "pcm",
                        "sample_rate": PCM_SR,
                    },
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

        ws = None
        last_error: BaseException | None = None
        for attempt in range(2):
            ws = await self._take_connection() if attempt == 0 else await self._connect()
            try:
                await start_session(ws, payload, session_id)
                _feed_watchdog("tts_start_session")

                while True:
                    response = await asyncio.wait_for(
                        receive_message(ws), timeout=SESSION_START_TIMEOUT_SECONDS
                    )
                    if (
                        response.type == MsgType.FullServerResponse
                        and response.event == EventType.SessionStarted
                    ):
                        break
                    if response.type == MsgType.Error:
                        raise _provider_error(
                            f"Volc StartSession failed: {response.payload!r}",
                            reason="session_start",
                        )
                last_error = None
                break
            except (
                websockets.exceptions.ConnectionClosed,
                asyncio.TimeoutError,
                TTSProviderError,
            ) as exc:
                last_error = exc
                try:
                    await ws.close()
                except Exception:
                    pass
                ws = None
                if attempt == 0:
                    logger.info(
                        "TTS_SESSION_START_RETRY|"
                        f"conv={conversation_id}|detail={exc}"
                    )
                    continue
                raise

        if ws is None:
            if last_error is not None:
                raise last_error
            raise RuntimeError("Volc StartSession produced no WebSocket")

        _feed_watchdog("tts_session_started")
        logger.info(
            "TTS_STREAM_SESSION_STARTED|"
            f"session={session_id}|conv={conversation_id}|sent={sentence_id}|"
            f"ts={time.monotonic():.6f}"
        )
        return VolcTTSStreamSession(
            engine=self,
            ws=ws,
            session_id=session_id,
            conversation_id=conversation_id,
            sentence_id=sentence_id,
        )

    def _on_session_finished(self, session: VolcTTSStreamSession) -> None:
        with self._active_lock:
            self._active_sessions.discard(session)

    def wait_ready(self, timeout: float = 10.0) -> bool:
        if not self._ready.wait(timeout=timeout):
            return False
        future = asyncio.run_coroutine_threadsafe(
            self._ensure_warm_connection(), self._loop
        )
        try:
            future.result(timeout=timeout)
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._closed.is_set():
            return

        with self._active_lock:
            active = list(self._active_sessions)
        for session in active:
            if not session.finished:
                session.cancel()

        async def _close_all() -> None:
            if self._warm_ws is not None:
                try:
                    await self._warm_ws.close()
                except Exception:
                    pass
                self._warm_ws = None

        try:
            future = asyncio.run_coroutine_threadsafe(_close_all(), self._loop)
            future.result(timeout=3.0)
        except Exception:
            pass

        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)


_default_engine: VolcTTSEngine | None = None
_default_engine_lock = threading.Lock()


def get_engine() -> VolcTTSEngine:
    global _default_engine
    with _default_engine_lock:
        if _default_engine is None:
            _default_engine = VolcTTSEngine()
        return _default_engine


def init() -> None:
    engine = get_engine()
    if not engine.wait_ready(timeout=10.0):
        raise RuntimeError("Volc TTS warm connection failed")


def close() -> None:
    global _default_engine
    with _default_engine_lock:
        engine = _default_engine
        _default_engine = None
    if engine is not None:
        engine.close()


class VolcTTSProvider:
    """Production provider with duplex ``start_stream`` and legacy fallback."""

    def __init__(self) -> None:
        self._engine = get_engine()
        self._chunk_counter = itertools.count(1)

    supports_parallel_streams = True

    def start_stream(
        self,
        *,
        conversation_id: str,
        sentence_id: int,
    ) -> VolcTTSStreamSession:
        return self._engine.start_stream(
            conversation_id=conversation_id,
            sentence_id=sentence_id,
        )

    def synthesize_stream(self, sentence: Sentence) -> Iterator[PCMChunk]:
        """Legacy one-shot API, now implemented on top of one duplex Session."""
        text = (sentence.text or "").strip()
        if not text:
            return

        session = self.start_stream(
            conversation_id=sentence.conversation_id,
            sentence_id=sentence.sentence_id,
        )
        session.send_text(text)
        session.finish_input()

        started = time.monotonic()
        first_audio = False
        chunk_index = 0

        while True:
            if not first_audio and time.monotonic() - started > LEGACY_FIRST_AUDIO_TIMEOUT_SECONDS:
                session.cancel()
                raise TTSTimeoutError(
                    f"No first PCM within {LEGACY_FIRST_AUDIO_TIMEOUT_SECONDS}s"
                )

            data = session.get_audio(timeout=0.05)
            if data:
                first_audio = True
                yield PCMChunk(
                    data=data,
                    conversation_id=sentence.conversation_id,
                    sentence_id=sentence.sentence_id,
                    chunk_index=chunk_index,
                    is_last=False,
                )
                chunk_index += 1
                continue

            if session.finished:
                break

            if (
                session.input_finished
                and time.monotonic() - started
                > LEGACY_SESSION_FINISH_TIMEOUT_SECONDS
            ):
                session.cancel()
                raise TTSTimeoutError(
                    "Volc one-shot session did not finish in time"
                )

        yield PCMChunk(
            data=b"",
            conversation_id=sentence.conversation_id,
            sentence_id=sentence.sentence_id,
            chunk_index=chunk_index,
            is_last=True,
        )

    def close(self) -> None:
        self._engine.close()


def _register_provider() -> None:
    """Support both common registry APIs without coupling this module to one."""
    try:
        from tts.registry import TTSProviderRegistry
    except ImportError:
        return

    register = getattr(TTSProviderRegistry, "register", None)
    if register is None:
        return

    try:
        register("volc", VolcTTSProvider)
        return
    except TypeError:
        pass
    except Exception as exc:
        if "already" in str(exc).lower() or "exist" in str(exc).lower():
            return
        logger.warning(f"TTS_PROVIDER_REGISTER_WARNING|detail={exc}")
        return

    try:
        decorator = register("volc")
        decorator(VolcTTSProvider)
    except Exception as exc:
        if "already" not in str(exc).lower() and "exist" not in str(exc).lower():
            logger.warning(f"TTS_PROVIDER_REGISTER_WARNING|detail={exc}")


_register_provider()
