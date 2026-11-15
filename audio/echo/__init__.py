"""
echo/ — Echo Backend 框架（Step A：EchoProcessor 可插拔 Backend Host）

结构：
    backend.py    EchoBackend Protocol / BaseEchoBackend
    identity.py   IdentityBackend（默认：bit-identical，行为零变化）
    test.py       TestBackend（半音量：验证调用链的可见差异实现）
    null.py       NullBackend（全零：验证 AEC-off / reference=None 路径）
    webrtc.py     WebRTCBackend（Step B2.3，真 WebRTC 集成）
    processor.py  EchoProcessor（Host：持有并委托 Backend，自身无 DSP）

用法：
    from audio.echo.processor import EchoProcessor
    from audio.echo.identity import IdentityBackend
    from audio.echo.test import TestBackend
    from audio.echo.null import NullBackend
    from audio.echo.webrtc import WebRTCBackend

    EchoProcessor(backend=IdentityBackend())   # 默认透传
    EchoProcessor(backend=TestBackend())       # 半音量（验证链路）
    EchoProcessor(backend=NullBackend())       # 全零（AEC-off / ref=None 路径）
    EchoProcessor(backend=WebRTCBackend())    # Step B1 Skeleton（透传，B2 接真实 WebRTC）

红线：本包不写 DSP、不调参数、不引入 Selection/Factory/Registry，
      仅做"Backend 可插拔"这一架构能力（AudioPreprocessor 固定管线不变）。
"""
from audio.echo.backend import EchoBackend, BaseEchoBackend
from audio.echo.identity import IdentityBackend
from audio.echo.test import TestBackend
from audio.echo.null import NullBackend
from audio.echo.webrtc import WebRTCBackend
from audio.echo.processor import EchoProcessor

__all__ = [
    "EchoBackend",
    "BaseEchoBackend",
    "IdentityBackend",
    "TestBackend",
    "NullBackend",
    "WebRTCBackend",
    "EchoProcessor",
]
