"""
JARVIS Voice Interactive — 全程语音交互（类钢铁侠 JARVIS）

已知坑：Windows 下用 `while not _should_exit` 作主循环会在第一次迭代后 SIGKILL。
使用 for _ in range(MAX_TURNS) 替代。无限循环。
"""

import io, os, json, re, tempfile, time, wave, signal, traceback
from datetime import datetime
from threading import Thread

import numpy as np
import sounddevice as sd
import soundfile as sf
import requests
import ChatTTS

# ===== 配置 =====
# 从文件读取 API key（这是 Unicode 字符串，含 \u2026 省略号）
def _load_api_key():
    path = os.path.join(os.path.dirname(__file__), "DEEPSEEK_API_KEY.txt")
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()

DEEPSEEK_API_KEY = _load_api_key()
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-v4-flash"
ASR_MODEL_PATH = r"F:\whisper_models\sensevoice-small"
SAMPLE_RATE = 16000
BLOCK_SIZE = 1600
TTS_VOICE = "zh-CN-YunxiNeural"
MAX_TURNS = 10000000  # 约 10 天连续运行

# ===== VAD 阈值（你的麦克风偏安静，校准结果：最大 RMS ~0.0008）=====
WAKE_THRESHOLD = 0.008   # 唤醒音量（原 0.08→0.008）
VAD_THRESHOLD = 0.003    # 说话持续检测（原 0.015→0.003）
SILENCE_FRAMES = 10      # 沉默判定帧数（原 8 帧，加长避免切太快）

_should_exit = False
_speaking = False  # 播放语音时置 True，屏蔽麦克风

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

# ===== ASR =====
_asr_model = None
_messages = []

def load_asr():
    global _asr_model
    from funasr import AutoModel
    log("加载 SenseVoice...")
    _asr_model = AutoModel(
        model='iic/SenseVoiceSmall', model_dir=ASR_MODEL_PATH,
        device='cpu', disable_update=True, trust_remote_code=True,
    )
    log("ASR 就绪 ✅")

def transcribe(wav_bytes):
    if wav_bytes[:4] == b"RIFF":
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            arr = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    else:
        arr = np.frombuffer(wav_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if len(arr) == 0:
        return ""
    r = _asr_model.generate(input=arr, language='zh')
    if r and len(r) > 0:
        if isinstance(r[0], dict):
            return r[0].get('text', '').strip()
        text = str(r[0]).strip()
        # 去掉 SenseVoice 的 tag 前缀：<|zh|><|NEUTRAL|><|Speech|><|woitn|>
        text = re.sub(r'<\|[^|]+\|>', '', text).strip()
        return text
    return ""

# 固定的说话人嵌入字符串（从 sample_17 提取）
_CHATTTS_SPK_STR = (
    "蘁淰敍欀乤櫉炷囿礦狼孴磎甥臮奎緖腔讠浞譝絗瓱蚍瘳完楖蓀禂姶英笆誨斧诳葯敘奻娷掲穹僈牐秦瑔趴庑噠慸莦庺珉茢荠媋摇正舧絍璏原桨緪圝吱愇詆俬卽拈毵湎枕嶄穚榄检开眩皯簵东焂癏摀约怲葭捿欌掰款痜煮溄罻缆蘹瓖炞侠蕒娟牔殄烘箽蒩櫅囱生殔卵抶為贤末绺绅笖捖倨裼贡瞠縐呺秀喱襨炩竽吩爈景欺箊幰瀣禰竊沮滄临煰煝譻瞇诰升晿噬啼擟衣爓氏屰柁凊埭篧袷吼聚歪蘡爏矍囶悟攩睳崓楃嗹綁秉埸燀秏乷埪姷匱棳傽簇岤感柶浪峴暇蕶勪蔷賧極宠猕漽擰滪異蠎殪儗脳皠澐洛抱桓膻嵫兝茾汶棖僄捏襇枮蝉恾境権慊橹猌羟丘葪獉肣盁璾訜慧焅粚艟溯侎儅蒩聨杒弌澞俾彿尰汿縚芅筮舔朊彧儆禴垛矜坹亱堹紀嚛栏婤娘滖娓薶冲譴綡傕撷葛蓌蠄澁璲痋縎膊茘塰旍糅氀桢璮眜絪咻啍檙菥朊樞跣劕噡槷抂濬羻蓑摐瑡玍灢觅砛薰裓裎奩殇亿碈坉帍欍慅傼洢桉崾粋栮埐牉誘嚓揻兌桖蜾縞嘨絢厯佉僕搯脍弹莛诀燡寷恠匷悟瀜擓艒橳寚耮盚嵖叇薩怣桛唕屘妠戽蕵潄住贪勍琔笭礦愤湗砛喞謟橼砧育苿胾琺岴甁璾狼僊裛犚斣硄譌僊翉耪癗狟竡漝僊膝绘嫋怮庀脚睫角弰唣汎狰亁融白曱栨賂廁詈航嫜滋貞虓廢栀瓤竂褿瞊濾蒟惉證腝眕芷泊粝楹嬈嶇訙搊殐詪藟埇哱焘奯塣偗寄葵葴咙宫柣礞羋务涒訥淦硂别緑碇塨渷拘慺毧棕楨枋礟滹疦襝氺泿卲扰央薷葘距呼肸肃療袤徘擹纽倸珟殈缪蜏澷畢唤焪娯槀蜌煱稳纀噡珖蝎勹贑誴謧桋硅兂蝝旂爔挪捙皊譝仝嫣杝侀筁畢永祰瀅剆禸漭婙吗兜墇庘栵栧嶷秹穎經卾問疙崑梆殲徒揜射伄跭睚橂朸溗趆慲杫懮但刊稪犁箭沤璡尶娙弐痎掛燀渿幬撐摵庡萳藐盖暨琸曌萐厤箟諁禢磖扤匔殼徇嫠胂泠弎蔬珇箬菿妠兕刢愿睽蟼洳柈吢玔贻茦墙悭甞丣现堃英詍受叡聒綽熀嶻壾籕芯浹庁艓枉覯峉梮曊塖杉峃甒棠吕灇峴蓭摛旁浽蕍挱珵楇澑狁爳澤娘啠叭坪矄勩琢籴枍婚綄扎狝唼湜娭炑甊勭篋元謫沧挿刹絶唬弚胣埊劰娻档坑绥諃稡拎跋翽祃剗觫贡讯詢筷佒剖貤珋蜞噜冨筶傶芮歲勻喬耖槩窵稼簽淤腊蘈檝歶縮祸楼倝曂笞峭巨蜐萰儑悉朷懏織葹崩当縚剫櫷垗箎繭燉膘搁抲中秦呢旖珝蠌噇皻芻旎獂殯覡埦矜湷堎緦朴檂惠潺谰磍域謰噤恤习篕最譔擟佥帼股曳穇掻蟇疣暩梳虠萂螆糔祉滓旮赊容綹爠纷聃扂帛塡流纱茆磭斐盎活夓溻藰例箳盓曲繴歍嫨一㴁"
)

def load_chattts():
    global _chattts_model
    log("加载 ChatTTS...")
    _chattts_model = ChatTTS.Chat()
    _chattts_model.load(source='local', custom_path=r"F:\chattts_model", compile=False)
    log("ChatTTS 就绪 ✅ (音色: sample_17)")

def _tts_edge(text):
    import asyncio, edge_tts
    com = edge_tts.Communicate(text, "zh-CN-YunxiNeural")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        n = tmp.name
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(com.save(n))
        loop.close()
        with open(n, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(n)
        except:
            pass

# ===== TTS =====
def tts_sync(text):
    if _chattts_model is not None:
        params = _chattts_model.InferCodeParams()
        params.spk_emb = _CHATTTS_SPK_STR  # 固定音色
        wavs = _chattts_model.infer([text], params_infer_code=params)
        arr = wavs[0] if isinstance(wavs[0], np.ndarray) else np.array(wavs[0])
        buf = io.BytesIO()
        sf.write(buf, arr, 24000, format='WAV')
        buf.seek(0)
        return buf.read()
    # fallback to edge-tts
    return _tts_edge(text)

def play_sync(audio_bytes):
    """同步播放 WAV，播放期间屏蔽输入"""
    global _speaking
    _speaking = True
    try:
        import subprocess, tempfile
        try:
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            fname = tmp.name
            tmp.write(audio_bytes)
            tmp.close()
            subprocess.run(["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", fname],
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
            try:
                os.unlink(fname)
            except:
                pass
        except FileNotFoundError:
            try:
                import winsound
                winsound.PlaySound(audio_bytes, winsound.SND_MEMORY)
            except:
                pass
        except Exception as e:
            log(f"播放错误: {e}")
    finally:
        _speaking = False

# ===== DeepSeek =====
# requests 的 header 只支持 latin-1，但 API key 含 \u2026
# 用底层 urllib3 发送 raw bytes header
import urllib.request as _urllib_req

def _req_bytes(url, data_json):
    body = json.dumps(data_json, ensure_ascii=False).encode('utf-8')
    req = _urllib_req.Request(
        url, data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + DEEPSEEK_API_KEY,
        }
    )
    # urllib.request 会自动处理 UTF-8 header
    with _urllib_req.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode('utf-8'))

def chat_sync(text):
    if not text.strip():
        return ""
    _messages.append({"role": "user", "content": text})
    resp_json = _req_bytes(
        f"{DEEPSEEK_BASE_URL}/chat/completions",
        {"model": DEEPSEEK_MODEL, "messages": _messages, "max_tokens": 1024, "temperature": 0.7},
    )
    reply = resp_json["choices"][0]["message"]["content"]
    _messages.append({"role": "assistant", "content": reply})
    return reply

# ===== 入口 =====
def main():
    global _should_exit, _messages, _asr_model

    log("🦞 JARVIS Voice Interactive")
    log("大声说话唤醒 | 说\"退出\"结束 | Ctrl+C 退出")
    log("")

    if _asr_model is None:
        load_asr()
    if _chattts_model is None:
        load_chattts()

    ring = []; max_ring = 800
    state = "idle"; speaking = False; silence = 0; sp_s = 0; sp_e = 0

    def cb(indata, frames, time_info, status):
        if _speaking:
            return  # 播放语音时丢弃全部的麦克风数据
        ring.append(indata.flatten())
        if len(ring) > max_ring:
            ring.pop(0)

    stream = sd.InputStream(
        samplerate=SAMPLE_RATE, channels=1,
        dtype=np.float32, blocksize=BLOCK_SIZE, callback=cb,
    )
    stream.start()
    log("待机中...")

    try:
        for _ in range(MAX_TURNS):
            if _should_exit:
                break
            time.sleep(0.1)
            cur = len(ring)

            try:
                if state == "idle":
                    seg = ring[max(0, cur-5):cur] if cur >= 5 else ring[:cur]
                    if seg:
                        if max(np.sqrt(np.mean(f**2)) for f in seg) > WAKE_THRESHOLD:
                            log("🔊 唤醒")
                            state = "listen"
                            speaking = False
                            silence = 0

                elif state == "listen":
                    if not speaking:
                        log("🎤 请说话...")
                        speaking = True
                        sp_s = max(0, cur - 20)

                    seg = ring[max(0, cur-10):cur] if cur >= 10 else ring[:cur]
                    if seg:
                        has = any(np.sqrt(np.mean(f**2)) > VAD_THRESHOLD for f in seg)
                        if has:
                            sp_e = cur
                            silence = 0
                        else:
                            silence += 1
                        if silence > SILENCE_FRAMES and sp_e > sp_s:
                            state = "process"

                elif state == "process":
                    chunks = ring[sp_s:min(sp_e+5, len(ring))]
                    if not chunks or len(chunks) < 3:
                        state = "idle"
                        speaking = False
                        continue

                    log("识别中...")
                    sp = np.concatenate(chunks)
                    buf = io.BytesIO()
                    with wave.open(buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(SAMPLE_RATE)
                        wf.writeframes((sp * 32767).astype(np.int16).tobytes())

                    text = transcribe(buf.getvalue())
                    log(f"你: {text}")

                    if not text:
                        state = "idle"
                        speaking = False
                        continue

                    if text.strip() in ["退出", "再见", "结束", "拜拜", "goodbye", "stop", "exit", "quit"]:
                        log("👋 再见！")
                        try:
                            play_sync(tts_sync("好的，再见！"))
                        except:
                            pass
                        break

                    log("思考中...")
                    try:
                        reply = chat_sync(text)
                    except Exception as e:
                        reply = f"出错: {e}"
                    log(f"JARVIS: {reply[:120]}")

                    log("合成语音...")
                    try:
                        play_sync(tts_sync(reply))
                    except Exception as e:
                        log(f"TTS: {e}")

                    log("")
                    state = "idle"
                    speaking = False
                    ring = []

            except Exception as e:
                log(f"循环异常: {e}")
                log(traceback.format_exc())
                time.sleep(1)

    except KeyboardInterrupt:
        pass
    finally:
        stream.stop()
        stream.close()

    log("🦞 JARVIS 已关闭")


if __name__ == "__main__":
    main()
