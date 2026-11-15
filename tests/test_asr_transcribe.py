import sys
sys.path.insert(0, '.')
from asr.sensevoice import SenseVoiceEngine
import numpy as np
import time

eng = SenseVoiceEngine()
# 先确保加载（如果已加载则无操作）
eng.load(device='cpu')

# 测试静音
silent = (np.zeros(16000, dtype=np.int16)).tobytes()
start = time.monotonic()
result = eng.transcribe(silent)
elapsed = time.monotonic() - start
print(f'SILENT: "{result}" ({elapsed:.2f}s)')

# 测试真实录音（从文件加载已有的16k pcm用作测试）
# 生成一个简单的正弦波模拟语音
import math
samples = (np.sin(np.linspace(0, 200*2*math.pi, 16000)) * 8000).astype(np.int16)
pcm = samples.tobytes()
start = time.monotonic()
result = eng.transcribe(pcm)
elapsed = time.monotonic() - start
print(f'TONE: "{result}" ({elapsed:.2f}s)')

print('Done')
