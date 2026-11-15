"""
config.py — 全局配置
"""
import os

# ── 音频 ──
SAMPLE_RATE = 16000
PCM_SR = 24000          # 火山 TTS 输出采样率
BLOCK_SIZE = 1600
# ── 输入设备自动选择 ──
# 优先按设备名匹配，其次按 HostAPI 优先级选择匹配的第一个设备
# 如需要强制指定设备编号（调试用），可设 INPUT_DEVICE_INDEX
INPUT_DEVICE_NAME = "UGREEN CM564"
INPUT_DEVICE_INDEX = None       # None = 自动选择；设置整数编号则跳过自动选择

# ── VAD ──
VAD_THRESHOLD = 0.0005
SILENCE_FRAMES = 6
MAX_RECORD_FRAMES = 30
MIN_RECORD_FRAMES = 5   # 最短录音长度（约 0.5s）

# ── RingBuffer ──
RING_MAXLEN = 800

# ── PCM Output ──
PCM_BLOCKSIZE = 1024
PCM_QUEUE_MAXSIZE = 200

# ── Echo ──
PLAYBACK_DELAY_MS = 300  # 播放结束后的等待时间（弥补DAC缓冲）

# ── ASR ──
ASR_MODEL_DIR = r"F:\whisper_models\sensevoice-small"
ASR_MODEL_NAME = "iic/SenseVoiceSmall"

# ── DeepSeek ──
DS_KEY_FILE = os.path.join(os.path.dirname(__file__), "DEEPSEEK_API_KEY.txt")
DS_MODEL = "deepseek-v4-flash"
# 实测(2026-08-05 _probe_rwoa.py)：deepseek-v4-flash 的 max_tokens = 思维链(reasoning_content)
#   + 最终答案(content) 的总量，不是“仅最终答案”。
#   1024 时“背出师表” → reasoning_tokens=1024 占满、reply_len=0 → finish_reason=length
#   → ReasoningWithoutAnswerError → 语音整轮报废（假死感）。
#   4096(官方默认/最高8K)时 reasoning_tokens=2098 + 完整出师表785字 → finish=stop 正常答完。
#   短对话不会用满（上限非实耗），长内容能真答出（作者要求：真 AI 不是被预算卡死的程序）。
DS_MAX_TOKENS = 4096
DS_TIMEOUT = 10
DS_BASE_URL = "https://api.deepseek.com/v1/chat/completions"

# ── 火山 TTS ──
# VOLC key 从本地 untracked 文件 VOLC_API_KEY.txt 读取（与 DeepSeek DS_KEY_FILE 同模式）。
# 环境变量 VOLC_API_KEY 优先（CI/部署）；否则回退到同目录文件。绝不硬编码明文。
VOLC_KEY_FILE = os.path.join(os.path.dirname(__file__), "VOLC_API_KEY.txt")
def _load_volc_key() -> str:
    env = os.environ.get("VOLC_API_KEY")
    if env:
        return env.strip()
    try:
        with open(VOLC_KEY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""

VOLC_API_KEY = _load_volc_key()
VOLC_WSS_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
VOLC_SPEAKER = "zh_female_vv_uranus_bigtts"
VOLC_MODEL = "seed-tts-2.0-standard"

# ── System Prompt ──
SYSTEM_PROMPT = (
    "你是贾维斯语音助手，正在与用户进行自然、连续的实时语音对话。"
    "请优先理解用户当前真正想完成的事情，并根据任务类型自行决定回答长度和细节。"

    "回答原则："
    "1. 日常问候、确认、简单事实和明确短问题，应自然、直接、口语化，避免不必要的铺垫和重复。"
    "2. 用户要求讲故事、背诵全文、详细说明、完整介绍、深入分析、分步骤教学或解释复杂问题时，"
    "必须完整完成任务，不得因为语音场景而擅自缩短、只讲开头、只给摘要或提前停止。"
    "3. 回答长度应由用户意图和任务完整性决定，而不是固定句数或固定字数。"
    "4. 对长内容保持结构清楚、语言自然、适合朗读；可以使用自然段和必要的过渡句，"
    "但不要为了显得简短而删掉关键内容。"
    "5. 用户明确说'完整'、'全文'、'详细'、'继续讲完'、'至少多少字'等要求时，"
    "严格按要求一次性完成；除非受到真实输出限制，否则不要中途询问是否继续。"
    "6. 优先承接最近对话，不要把每一轮当成第一次交流。"
    "7. 已经问候过后，不要重复完整欢迎词；用户重复问候时，简短回应并自然推进话题。"
    "8. 不要播报内部计划、工具开始、工具完成、状态机或实现细节。"
    "9. 工具执行后，直接告诉用户最终结果。"
)
