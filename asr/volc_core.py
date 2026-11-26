"""
volc_core.py — 火山流式语音识别大模型（sauc/bigmodel WSS）核心实现

协议（sauc V1, 权威，见 https://www.volcengine.com/docs/6561/1354869）:
  header = 4B: [version(4)|header_size(4)] [mtype(4)|flags(4)] [ser(4)|comp(4)] [reserved(8)]
    version=0b0001, header_size=0b0001(4B)
    mtype: 0b0001=full, 0b0010=audio, 0b1001=server_resp, 0b1111=error
    flags: 0b0000=无seq, 0b0001=带seq正, 0b0010=最后一包(无seq), 0b0011=带seq负最后一包
    ser: 0b0000=none/raw, 0b0001=JSON
    comp: 0b0000=none, 0b0001=Gzip
  帧 = header + [seq(4B) 若 flags带seq] + size(4B big-endian) + payload(gzip)
  响应也是 gzip，flags=0b0001 时带 seq(4B)。
"""
import asyncio
import gzip
import json
import ssl
import struct
import uuid

import websockets

from utils.logger import get_logger

logger = get_logger("asr")

# 本账号开通的是"流式语音识别大模型 1.0"（volc.bigasr），非 2.0（volc.seedasr）
RESOURCE_ID = "volc.bigasr.sauc.duration"
WSS = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
# 火山 ASR 超时/重试：单次 8s 超时，重试 1 次（不要自动回退本地 95s ASR）
TIMEOUT_S = 8
RETRIES = 1

def _legacy_key():
    # The binary protocol helpers are also used by the independent DPAPI/BYOK
    # voice provider. Only the legacy transport requires the legacy config key.
    from config import VOLC_API_KEY
    if not VOLC_API_KEY or len(str(VOLC_API_KEY).strip()) < 20:
        raise RuntimeError("VOLC_API_KEY 未正确配置（旧ASR传输需要本地配置）")
    return VOLC_API_KEY


def _hdr(mtype, flags, ser, comp):
    return bytes([0x11, (mtype << 4) | flags, (ser << 4) | comp, 0x00])


def _frame(header, payload_gz):
    return header + struct.pack(">I", len(payload_gz)) + payload_gz


def _full_request() -> bytes:
    req = {
        "user": {"uid": "388808088185088"},
        "audio": {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1, "language": "zh-CN"},
        "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True},
    }
    gz = gzip.compress(json.dumps(req).encode("utf-8"))
    return _frame(_hdr(0x01, 0b0000, 0b0001, 0b0001), gz)  # full, flags=0, JSON, Gzip


def _audio_frame(pcm: bytes, last: bool = False) -> bytes:
    gz = gzip.compress(pcm)
    if last:
        hdr = _hdr(0x02, 0b0010, 0b0000, 0b0001)  # 最后一包, 无seq, raw, Gzip
    else:
        hdr = _hdr(0x02, 0b0000, 0b0000, 0b0001)  # audio, 无seq, raw, Gzip
    return _frame(hdr, gz)


def _parse_server(blob: bytes):
    """返回 (mtype, flags, data)。data 为 dict(JSON) 或 tuple(错误描述)。"""
    if isinstance(blob, str):
        return None, None, ("TEXT", blob[:200])
    if len(blob) < 8:
        return None, None, ("SHORT", blob)
    b1 = blob[1]
    b2 = blob[2]
    mtype = b1 >> 4
    flags = b1 & 0x0F
    ser = b2 >> 4
    comp = b2 & 0x0F
    idx = 4
    if flags in (0b0001, 0b0011):
        idx += 4  # 跳过 4B sequence
    try:
        size = struct.unpack(">I", blob[idx:idx + 4])[0]
        idx += 4
    except Exception:
        return mtype, flags, ("PARSE_ERR", blob[:60])
    payload = blob[idx:idx + size]
    if comp == 0b0001:
        try:
            payload = gzip.decompress(payload)
        except Exception as e:
            return mtype, flags, ("GZIP_ERR", str(e)[:80])
    if ser == 0b0001:
        try:
            return mtype, flags, json.loads(payload.decode("utf-8", errors="ignore"))
        except Exception:
            return mtype, flags, ("JSON_RAW", payload[:200])
    return mtype, flags, ("RAW", payload[:100])


async def _transcribe_once(pcm16: bytes) -> str:
    key = _legacy_key()
    headers = {
        "X-Api-Key": key,
        "X-Api-Resource-Id": RESOURCE_ID,
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Api-Connect-Id": str(uuid.uuid4()),
    }
    ssl_ctx = ssl._create_unverified_context()
    async with websockets.connect(WSS, additional_headers=headers, ssl=ssl_ctx,
                                  open_timeout=10, max_size=None) as ws:
        await asyncio.wait_for(ws.send(_full_request()), timeout=TIMEOUT_S)
        chunk = 6400  # 200ms @16k
        n = len(pcm16)
        i = 0
        send_tasks = []
        while i < n:
            piece = pcm16[i:i + chunk]
            last = (i + chunk >= n)
            await asyncio.wait_for(ws.send(_audio_frame(piece, last=last)), timeout=TIMEOUT_S)
            i += chunk
        # 读响应（只消费最终结果；0x09 是“当前识别快照”非 delta，不可累加）
        latest_text = ""
        final_text = ""
        end = asyncio.get_event_loop().time() + TIMEOUT_S + 7
        while asyncio.get_event_loop().time() < end:
            try:
                blob = await asyncio.wait_for(ws.recv(), timeout=TIMEOUT_S)
            except Exception:
                break
            mtype, flags, data = _parse_server(blob)
            if isinstance(data, tuple):
                t, d = data
                if t in ("TEXT", "GZIP_ERR", "PARSE_ERR"):
                    logger.info(f"volc asr resp {t}: {d}")
                continue
            if mtype == 0x09:  # full server response
                if not isinstance(data, dict):
                    continue
                result = data.get("result")
                if not isinstance(result, dict):
                    continue
                txt = result.get("text") or ""
                # 关键：0x09 结果是当前识别快照（cumulative），不是可追加的 delta
                # 错误做法：full_text += txt（会把“你/你好/你好/你好”拼成“你好你好你好”）
                # 正确做法：latest_text = txt（快照覆盖，等最后一包取最终值）
                if txt:
                    latest_text = txt
                    logger.info(
                        f"ASR_RX mtype=0x{mtype:02x} flags=0x{flags:x} last={bool(flags & 0b0010)} text={txt!r}"
                    )
                # 0b0010 和 0b0011 都表达“最后一包”，0b0011 只是额外带 sequence
                if flags & 0b0010:
                    final_text = txt or latest_text
                    if data.get("code") and data["code"] != 0:
                        logger.info(f"volc asr code={data.get('code')} msg={data.get('message')}")
                    break
            elif mtype == 0x0F:  # error
                logger.info(f"volc asr error: {data}")
                break
        return final_text or latest_text


async def transcribe_pcm(pcm16: bytes) -> str:
    """火山 ASR 识别裸 PCM16 mono/16k。超时 8s，重试 1 次。失败抛异常。"""
    last_exc = None
    for attempt in range(RETRIES + 1):
        try:
            return await _transcribe_once(pcm16)
        except Exception as e:
            last_exc = e
            logger.info(f"volc asr attempt {attempt + 1}/{RETRIES + 1} failed: {type(e).__name__}: {e}")
            await asyncio.sleep(0.3)
    raise last_exc


def transcribe_pcm_sync(pcm16: bytes) -> str:
    """同步入口（供 Provider/worker 使用）。"""
    return asyncio.run(transcribe_pcm(pcm16))
