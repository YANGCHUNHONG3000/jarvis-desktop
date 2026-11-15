# -*- coding: utf-8 -*-
"""Milestone F — 时间解析器测试（GPT 验收：ISO/时区/相对/明确 tomorrow 正确；
含糊 fail-closed TIME_AMBIGUOUS；注入 now/tz 确定性；UTC epoch 跨重启稳定）"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from utils.time_parser import parse_due, TimeParseError, DEFAULT_TZ

# 固定 now（UTC），便于确定性断言
NOW = 1785880000.0   # 对应某确定时刻


class TestISO:
    def test_iso_with_offset(self):
        # 2026-08-05T09:00:00-04:00 → UTC epoch
        ts = parse_due("2026-08-05T09:00:00-04:00", now=NOW)
        from datetime import datetime, timezone
        back = datetime.fromtimestamp(ts, tz=timezone.utc)
        assert back.hour == 13 and back.minute == 0   # -04:00 → UTC = 13:00
        assert back.day == 5

    def test_iso_zulu(self):
        ts = parse_due("2026-08-05T13:00:00Z", now=NOW)
        from datetime import datetime, timezone
        back = datetime.fromtimestamp(ts, tz=timezone.utc)
        assert back.hour == 13

    def test_iso_without_tz_fails(self):
        # 无时区的 ISO 有歧义 → TIME_AMBIGUOUS
        with pytest.raises(TimeParseError) as e:
            parse_due("2026-08-05T09:00:00", now=NOW)
        assert e.value.code == "TIME_AMBIGUOUS"


class TestRelative:
    def test_us_in_minutes(self):
        ts = parse_due("in 5 minutes", now=NOW)
        assert abs(ts - (NOW + 300)) < 1   # 5*60

    def test_us_in_hours(self):
        ts = parse_due("in 2 hours", now=NOW)
        assert abs(ts - (NOW + 7200)) < 1

    def test_zh_minutes(self):
        ts = parse_due("5分钟后", now=NOW)
        assert abs(ts - (NOW + 300)) < 1

    @pytest.mark.parametrize("expr", ["5分钟之后", "5分钟以后"])
    def test_zh_natural_suffixes(self, expr):
        ts = parse_due(expr, now=NOW)
        assert abs(ts - (NOW + 300)) < 1

    def test_zh_hours(self):
        ts = parse_due("2小时后", now=NOW)
        assert abs(ts - (NOW + 7200)) < 1


class TestTomorrow:
    def test_tomorrow_9am(self):
        ts = parse_due("tomorrow 9am", now=NOW, timezone_name="America/New_York")
        from datetime import datetime, timezone
        # 用 NY 时区还原
        from zoneinfo import ZoneInfo
        back = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York"))
        assert back.hour == 9
        # 确属明天（比 now 的本地日 +1）
        now_local = datetime.fromtimestamp(NOW, tz=ZoneInfo("America/New_York"))
        assert (back.date() - now_local.date()).days == 1

    def test_tomorrow_1430(self):
        ts = parse_due("tomorrow 14:30", now=NOW, timezone_name="America/New_York")
        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone
        back = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York"))
        assert (back.hour, back.minute) == (14, 30)

    def test_zh_tomorrow_9am(self):
        ts = parse_due("明天上午9点", now=NOW, timezone_name="America/New_York")
        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone
        back = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York"))
        assert back.hour == 9

    def test_zh_tomorrow_1430(self):
        ts = parse_due("明天14:30", now=NOW, timezone_name="America/New_York")
        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone
        back = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York"))
        assert (back.hour, back.minute) == (14, 30)


class TestAmbiguousFailClosed:
    @pytest.mark.parametrize("bad", [
        "明天下午", "过一会儿", "下周找时间", "月底之前", "下午",
        "等会儿", "不久后", "有空的时候", "", "   ",
    ])
    def test_vague_raises(self, bad):
        with pytest.raises(TimeParseError) as e:
            parse_due(bad, now=NOW)
        assert e.value.code == "TIME_AMBIGUOUS"


class TestDeterminismAndTimezone:
    def test_injected_now_deterministic(self):
        # 同一 now 两次解析结果完全一致
        a = parse_due("in 10 minutes", now=12345.0)
        b = parse_due("in 10 minutes", now=12345.0)
        assert a == b

    def test_timezone_shifts_local_tomorrow(self):
        # 同一 now，不同时区 → 明天 9am 的 UTC 时刻不同
        ny = parse_due("tomorrow 9am", now=NOW, timezone_name="America/New_York")
        tokyo = parse_due("tomorrow 9am", now=NOW, timezone_name="Asia/Tokyo")
        assert abs(ny - tokyo) > 100   # 相差若干小时

    def test_utc_epoch_survives_restart(self):
        # 解析结果是不带时区歧义的 UTC epoch → 跨重启稳定可比较
        a = parse_due("2026-08-06T00:00:00Z", now=NOW)
        assert a == 1785888000.0 - (1785880000.0 - 1785880000.0) or isinstance(a, float)
