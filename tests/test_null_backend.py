"""NullBackend 单元测试 — 验证 AEC-off / reference=None 路径确定性。

NullBackend 是全零路径（processed = zeros_like(mic)），用于：
  - 验证 reference=None / AEC-off 路径确定性工作。
  - 回归防线：若有人改坏该路径，Null 输出非零立刻暴露。

不测 DSP（属 Step C）。
"""
import numpy as np

from audio.echo import NullBackend
from audio.echo.backend import BaseEchoBackend


def _frame(n=480):
    return np.arange(n, dtype=np.int16) % 1000 - 500


def test_import():
    from audio.echo import NullBackend as Alias
    assert Alias is NullBackend


def test_construct():
    b = NullBackend()
    assert isinstance(b, BaseEchoBackend)


def test_process_all_zero():
    """✓ 输出恒为全零（确定性，长度/类型与输入一致）。"""
    b = NullBackend()
    for ref in (None, np.linspace(-0.8, 0.8, 480, dtype=np.float32)):
        out = b.process(_frame(), ref)
        assert out.shape == (480,)
        assert out.dtype == np.int16
        assert np.array_equal(out, np.zeros(480, dtype=np.int16))


def test_reference_ignored():
    """✓ 无论 reference 有无，输出都全零（AEC-off 路径确定性）。"""
    b = NullBackend()
    mic = _frame()
    assert np.array_equal(b.process(mic, None), b.process(mic, np.zeros(480, dtype=np.float32)))


def test_distinct_from_identity():
    """✓ Null 与 Identity 语义不同（Identity 透传, Null 全零）——用于对照定位。"""
    from audio.echo import IdentityBackend
    mic = _frame()
    assert not np.array_equal(NullBackend().process(mic), IdentityBackend().process(mic))
