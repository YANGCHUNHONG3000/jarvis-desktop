"""Step B2.3 — WebRTCBackend Library Integration 验收测试。

范围：验证 WebRTCBackend 作为 EchoBackend 的真实验收（作者 B2.3 四条边界）：
  ✓ 可以 import / 构造
  ✓ process() 可调用（带 ref 与不带 ref 均可）
  ✓ 输出契约正确（int16, (480,)，有限值）
  ✓ 第三方 API 不泄漏出 webrtc.py（AudioProcessor 名字不出现在 EchoBackend 层）
  ✓ dtype 不出 Backend（Host 视角只有 int16 in/out）
  ✓ Regression：第二个实例不继承第一个实例的状态（state 属于实例）
  ✓ 失败降级：库不可用时返回 mic（Identity），绝不 raise

不测（属于 Step C）：delay / echo 抑制效果 / ERLE / barge-in。
"""
import numpy as np
import pytest

from audio.echo import WebRTCBackend
from audio.echo import IdentityBackend
from audio.echo.backend import BaseEchoBackend
from audio.echo.processor import EchoProcessor


def _frame_mic(n=480):
    """int16 麦克风帧（capture 原生 dtype），带非平凡值。"""
    x = np.arange(n, dtype=np.int16) % 1000 - 500
    return x


def _frame_ref(n=480):
    """float32 参考帧（ReferenceStream 归一化 [-1,1]）。"""
    return np.linspace(-0.8, 0.8, n, dtype=np.float32)


# ---------- 边界 1：API 不得泄漏出 webrtc.py ----------
def test_no_thirdparty_api_leak():
    """✓ pywebrtc_audio 的名字只允许出现在 webrtc.py 内部。"""
    import inspect
    import audio.echo.webrtc as w
    src = inspect.getsource(w)
    # webrtc.py 内部允许出现（这是唯一允许地）。
    assert "_WebRTCAudioProcessor" in src
    # EchoBackend 契约层（backend.py / processor.py / identity.py / test.py）不得出现第三方名字。
    from audio.echo import backend, processor, identity, test as test_mod
    for mod in (backend, processor, identity, test_mod):
        m_src = inspect.getsource(mod)
        assert "AudioProcessor" not in m_src
        assert "echo_cancellation" not in m_src
        assert "stream_delay_ms" not in m_src


# ---------- 边界 2：dtype 不出 Backend（Host 只有 int16） ----------
def test_host_never_sees_float_dtype():
    """✓ process 对外只暴露 int16；float32 只存在于 Backend 内部。"""
    b = WebRTCBackend()
    mic = _frame_mic()
    out = b.process(mic, _frame_ref())
    assert out.dtype == np.int16  # Host 看到的永远是 int16


# ---------- 基本验收 ----------
def test_import():
    """✓ 从包根可导入 WebRTCBackend。"""
    from audio.echo import WebRTCBackend as Alias
    assert Alias is WebRTCBackend


def test_construct():
    """✓ 可构造（仍是 EchoBackend 子类）。"""
    b = WebRTCBackend()
    assert isinstance(b, BaseEchoBackend)


def test_process_callable():
    """✓ process 可调用（带 ref 与不带 ref 均可）。"""
    b = WebRTCBackend()
    mic = _frame_mic()
    assert b.process(mic, _frame_ref()) is not None
    assert b.process(mic) is not None


def test_output_contract():
    """✓ 输出契约：int16 (480,)，有限值，无空数组。"""
    b = WebRTCBackend()
    mic = _frame_mic()
    for out in (b.process(mic, _frame_ref()), b.process(mic)):
        assert out.shape == (480,)
        assert out.dtype == np.int16
        assert np.all(np.isfinite(out))
        assert out.size == 480


def test_destroy_and_reuse():
    """✓ destroy 后仍可再次构造/处理（资源释放不破坏实例可用性）。"""
    b = WebRTCBackend()
    b.process(_frame_mic(), _frame_ref())
    b.destroy()
    b.process(_frame_mic())  # destroy 后再 process 应正常


# ---------- 边界 3/4：Identity 可切换 + 不调参 ----------
def test_identity_switchable():
    """✓ IdentityBackend 永远可用（EchoProcessor 可切回 Identity）。"""
    proc = EchoProcessor(backend=IdentityBackend())
    mic = _frame_mic()
    out = proc.process(mic, _frame_ref())
    assert np.array_equal(out, mic)  # Identity 透传仍 bit-identical


def test_no_delay_tuning():
    """✓ 不调 AEC 参数：webrtc.py 不出现任何硬编码 delay/aggressiveness 调参。"""
    import inspect
    import audio.echo.webrtc as w
    src = inspect.getsource(w)
    # 允许结构性 sample_rate 契约，但不得出现"研究性"调参赋值。
    # 这里断言我们没写 stream_delay_ms=xxx / delay=xxx / aggressiveness=xxx 硬编码。
    for banned in ("stream_delay_ms=", "delay=", "aggressiveness="):
        assert banned not in src, f"webrtc.py 不应出现 {banned}（红色3：不调参）"


# ---------- Regression：第二个实例不继承第一个实例状态 ----------
def test_instance_state_not_inherited():
    """✓ 第二个 WebRTCBackend 不继承第一个实例的跨帧状态（state 属于实例）。

    B2.2 Probe 证明该库"有跨帧状态但状态属于实例"——两个实例处理相同输入，
    首帧输出应一致（无跨对象状态继承）。
    """
    mic = (np.random.default_rng(3).standard_normal(480) * 2500).astype(np.int16)
    ref = (np.random.default_rng(4).standard_normal(480) * 2500).astype(np.int16)

    b1 = WebRTCBackend()
    b2 = WebRTCBackend()
    # 各自"预热第一帧"（AEC 内部状态初始化），然后比较后续相同输入。
    o1 = b1.process(mic, ref)
    o2 = b2.process(mic, ref)
    # 两个全新实例处理相同首帧：输出应一致（状态不跨实例）。
    assert np.array_equal(o1, o2), "第二个实例不应继承第一个实例的状态"


# ---------- 失败降级：库不可用时返回 mic，绝不 raise ----------
def test_degrade_on_lib_unavailable(monkeypatch):
    """✓ 若库不可用，process 返回 mic（Identity 降级），绝不 raise。

    通过 monkeypatch 把库可用性置 False 模拟"库缺失/导入失败"。
    """
    import audio.echo.webrtc as w
    monkeypatch.setattr(w, "_LIB_AVAILABLE", False)
    monkeypatch.setattr(w, "_WebRTCAudioProcessor", None)
    b = WebRTCBackend()
    mic = _frame_mic()
    out = b.process(mic, _frame_ref())
    assert np.array_equal(out, mic)  # 降级 = 透传


# ---------- Regression：2-D mic（真实 sounddevice 回调 (480,1)）不降级 ----------
def test_2d_mic_input_no_degrade():
    """✓ 2-D mic ((480,1)，真实 sounddevice 单声道回调形状) 不触发降级。

    C1.2 Live 暴露的 B2.3 集成 bug：真实采集喂 (480,1)，no-aec 分支
    (reference=None) 会对 2-D near 报 "near must be a 1-D array" → 降级 Identity
    → AEC 静默失效。修复：Backend 内压平 mic 到 1-D，AEC-on/off 都拿到平坦输入。
    """
    b = WebRTCBackend()
    mic_2d = np.zeros((480, 1), dtype=np.int16)
    ref = _frame_ref()
    for i in range(6):
        r = ref if i < 3 else None  # 交替 ref，触发 AEC-on 与 AEC-off 两分支
        try:
            out = b.process(mic_2d, r)
            assert out.shape == (480,), f"输出应 1-D (480,)，实际 {out.shape}"
            assert out.dtype == np.int16
        except Exception as e:
            pytest.fail(f"2-D mic 不应抛错/降级: {e}")
    assert not b._degraded, "2-D mic 不应触发降级（AEC 必须持续工作）"


def test_mixed_ref_presence_no_degrade():
    """✓ 交替 ref 存在/缺失（真实参考流时序）不降级——回归 AEC 静默失效。"""
    b = WebRTCBackend()
    mic_2d = np.zeros((480, 1), dtype=np.int16)
    ref = _frame_ref()
    for i in range(20):
        r = ref if (i < 8 or i >= 15) else None
        b.process(mic_2d, r)
    assert not b._degraded
