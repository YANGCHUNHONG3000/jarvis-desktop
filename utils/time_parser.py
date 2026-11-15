# -*- coding: utf-8 -*-
"""time_parser.py — 提醒到期时间解析（Milestone F，GPT 裁定范围）

只支持三类【确定】格式，其余一律 TIME_AMBIGUOUS（fail-closed，不猜）：

  ① ISO 8601 / RFC3339:  2026-08-05T09:00:00-04:00 / 2026-08-05T13:00:00Z
  ② 相对时间:             in 5 minutes / in 2 hours / 5分钟后 / 2小时后
  ③ 明天 + 明确时刻:       tomorrow 9am / tomorrow 14:30 / 明天上午9点 / 明天14:30

明确不支持（返回 TIME_AMBIGUOUS）：
  明天下午 / 过一会儿 / 下周找时间 / 月底之前 / 下午 / 等会儿  …

设计（GPT）：
  - 使用配置的 IANA 时区（默认 America/New_York）+ zoneinfo
  - 解析器注入 now 和 timezone，便于确定性测试
  - 返回 UTC epoch 秒（float）—— deadline 用 UTC wall clock，跨重启稳定，
    不能用 monotonic()
"""
from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/New_York"


class TimeParseError(Exception):
    """时间含糊/无法确定 → fail-closed。带类型码供上层判断。"""

    def __init__(self, code: str = "TIME_AMBIGUOUS", message: str = ""):
        super().__init__(message or code)
        self.code = code


def _parse_us_relative(expr: str, now: datetime) -> datetime | None:
    """英语相对时间: in 5 minutes / in 2 hours / in 30 seconds / in 1 day"""
    m = re.fullmatch(r"\s*in\s+(\d+)\s*(second|minute|hour|day)s?\s*", expr.lower())
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    delta = {
        "second": timedelta(seconds=n),
        "minute": timedelta(minutes=n),
        "hour": timedelta(hours=n),
        "day": timedelta(days=n),
    }[unit]
    return now + delta


def _parse_zh_relative(expr: str, now: datetime) -> datetime | None:
    """中文相对时间: 5分钟后/之后/以后、2小时后、30秒后。"""
    m = re.fullmatch(
        r"\s*(\d+)\s*(秒|分钟|小时|天|日)(?:后|之后|以后)\s*", expr
    )
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    delta = {
        "秒": timedelta(seconds=n),
        "分钟": timedelta(minutes=n),
        "小时": timedelta(hours=n),
        "天": timedelta(days=n),
        "日": timedelta(days=n),
    }[unit]
    return now + delta


# 明确时刻(24h / 12h am/pm / 中文 点/时/分) 命名组
# 允许：9、9am、3pm、9:30、9:30am、14:30、下午3点、3点、3点30
_TIME_RE = re.compile(
    r"\s*(?P<ampm>am|pm|上午|下午|晚上|中午)?\s*"
    r"(?P<h>\d{1,2})\s*"
    r"(?P<sep>[:：点时])?\s*"
    r"(?P<m>\d{1,2})?\s*"
    r"(?P<ampm2>am|pm|上午|下午|晚上|中午)?\s*$",
    re.IGNORECASE,
)


def _parse_explicit_clock(text: str) -> tuple[int, int] | None:
    """把 '9am' / '14:30' / '下午3点' / '9点30' 解析成 (hour, minute) 24h。"""
    m = _TIME_RE.match(text.strip())
    if not m:
        return None
    h = int(m.group("h"))
    mm = int(m.group("m") or 0)
    if h > 23 or mm > 59:
        return None
    ampm = (m.group("ampm") or m.group("ampm2") or "").lower()
    if ampm in ("pm", "晚上", "下午"):
        if h < 12:
            h += 12
    elif ampm in ("am", "上午"):
        if h == 12:
            h = 0
    elif ampm == "中午":
        if h < 12:
            h = 12
    return h, mm


def _parse_iso(text: str) -> datetime | None:
    """ISO 8601 / RFC3339（带时区或 Z）。无时区的不算（避免歧义）。"""
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None            # 无时区的 ISO 不算，避免本地时区歧义
    return dt


def _parse_tomorrow(text: str, now: datetime, tz: ZoneInfo) -> datetime | None:
    """明天 + 明确时刻：tomorrow 9am / 明天14:30 / 明天上午9点"""
    low = text.strip().lower()
    # 英语: tomorrow <clock>
    m = re.fullmatch(r"\s*tomorrow\s+(?P<clock>.+?)\s*", low)
    expr = None
    if m:
        expr = m.group("clock")
    else:
        m2 = re.fullmatch(r"\s*明天\s*(?P<clock>上午|下午|晚上|中午)?\s*(?P<h>\d{1,2})\s*"
                          r"(?P<sep>[:：点时])?\s*(?P<m>\d{1,2})?\s*", text.strip())
        if m2:
            ampm = m2.group("clock") or ""
            h = int(m2.group("h"))
            mm = int(m2.group("m") or 0)
            if ampm == "下午" and h < 12:
                h += 12
            if ampm == "晚上" and h < 12:
                h += 12
            if ampm == "上午" and h == 12:
                h = 0
            if h > 23 or mm > 59:
                return None
            tm = datetime(now.year, now.month, now.day, h, mm,
                          tzinfo=tz) + timedelta(days=1)
            return tm
        return None
    # 英语 tomorrow + am/pm/24h
    clock = _parse_explicit_clock(expr)
    if clock is None:
        return None
    h, mm = clock
    tm = datetime(now.year, now.month, now.day, h, mm, tzinfo=tz) + timedelta(days=1)
    return tm


def parse_due(expr: str, now: float | None = None, timezone_name: str = DEFAULT_TZ) -> float:
    """把自然语言时间表达式解析成 UTC epoch 秒。

    Args:
        expr: 用户输入的时间描述
        now: 当前时间戳（epoch 秒）；None → datetime.now(timezone.utc)。注入便于测试。
        timezone_name: IANA 时区名（默认 America/New_York）

    Returns:
        float UTC epoch 秒（确定 deadline，跨重启稳定）

    Raises:
        TimeParseError(TIME_AMBIGUOUS): 表达式含糊/无法确定 → 不猜，fail-closed
    """
    tz = ZoneInfo(timezone_name)
    now_dt = (
        datetime.fromtimestamp(now, tz=timezone.utc).astimezone(tz)
        if now is not None
        else datetime.now(tz)
    )
    expr = expr.strip()
    if not expr:
        raise TimeParseError("TIME_AMBIGUOUS", "缺失时间")

    # ① ISO / RFC3339（带时区）
    iso = _parse_iso(expr)
    if iso is not None:
        return iso.timestamp()

    # ② 相对时间
    for fn in (_parse_us_relative, _parse_zh_relative):
        d = fn(expr, now_dt)
        if d is not None:
            return d.astimezone(timezone.utc).timestamp()

    # ③ 明天 + 明确时刻
    tm = _parse_tomorrow(expr, now_dt, tz)
    if tm is not None:
        return tm.astimezone(timezone.utc).timestamp()

    # 其余一律含糊 → fail-closed
    raise TimeParseError("TIME_AMBIGUOUS", f"时间含糊: {expr!r}")
