"""通过 import 方式运行 JARVIS 语音交互（绕过 Python 文件运行时的 Windows SIGKILL bug）"""
import sys, os, traceback

os.environ['HTTP_PROXY'] = ''
os.environ['HTTPS_PROXY'] = ''
os.environ['http_proxy'] = ''
os.environ['https_proxy'] = ''
os.environ['MODELSCOPE_DISABLE_UPDATE'] = '1'

sys.path.insert(0, os.path.dirname(__file__))

from jarvis_voice_interactive import load_asr, main

# 先加载模型
load_asr()

# 运行交互
try:
    main()
except KeyboardInterrupt:
    pass
except Exception as e:
    traceback.print_exc()
    print(f"JARVIS 异常退出: {e}")
