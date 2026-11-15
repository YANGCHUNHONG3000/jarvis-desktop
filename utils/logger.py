"""
utils/logger.py — 简单日志（控制台 + 文本文件双写）

2026-08-05 刀2 验收需要文本日志：日志同时输出到 stdout/stderr 和
logs/jarvis_<时间戳>.log，开箱即用无需手动重定向。
"""
import sys
import os
import threading
import traceback
from datetime import datetime

_lock = threading.Lock()

# 每进程一个文本日志文件（只增不减，不丢现有控制台行为）
_LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
_LOG_DISPATCHED = False
_FILE_HANDLE = None


def _ensure_file():
    """惰性创建 logs/jarvis_<时间戳>.log（进程级唯一，线程安全）"""
    global _LOG_DISPATCHED, _FILE_HANDLE
    if _LOG_DISPATCHED:
        return _FILE_HANDLE
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(_LOG_DIR, f"jarvis_{ts}.log")
        _FILE_HANDLE = open(path, "a", encoding="utf-8")
        print(f"[logger] text log -> {path}", file=sys.stderr, flush=True)
    except Exception as e:  # 文件日志失败不应拖垮主程序
        _FILE_HANDLE = None
        print(f"[logger] file log disabled: {e}", file=sys.stderr, flush=True)
    _LOG_DISPATCHED = True
    return _FILE_HANDLE


def log(msg, stream="stdout"):
    with _lock:
        fp = sys.stderr if stream == "stderr" else sys.stdout
        print(msg, file=fp, flush=True)
        fh = _ensure_file()
        if fh is not None:
            try:
                fh.write(msg + "\n")
                fh.flush()
            except Exception:
                pass


def get_logger(component: str) -> object:
    """§27 Logging：返回一个带组件前缀的简易日志对象"""
    def _format(msg, args):
        text = str(msg)
        if args:
            try:
                text = text % args
            except Exception:
                text = " ".join([text, *(str(arg) for arg in args)])
        return text

    class _Logger:
        def info(self, msg: str, *args, **_kwargs):
            log(f"[{component}] {_format(msg, args)}")

        def error(self, msg: str, *args, exc_info=False, **_kwargs):
            text = _format(msg, args)
            if exc_info:
                trace = traceback.format_exc()
                if trace.strip() != "NoneType: None":
                    text = f"{text}\n{trace.rstrip()}"
            log(f"[{component}] {text}", stream="stderr")

        def warn(self, msg: str, *args, **kwargs):
            self.warning(msg, *args, **kwargs)

        def warning(self, msg: str, *args, **_kwargs):
            log(f"[{component}] WARN: {_format(msg, args)}")

        def debug(self, msg: str, *args, **_kwargs):
            log(f"[{component}] DEBUG: {_format(msg, args)}")

        def exception(self, msg: str, *args, **kwargs):
            kwargs["exc_info"] = True
            self.error(msg, *args, **kwargs)
    return _Logger()
