#!/usr/bin/env python3
"""私聊听写转写（麦克风真机没作用）。

Edge Android 暴露 webkitSpeechRecognition 构造器但背后没有语音
服务：不报错、不出结果，功能探测骗人。降级真通道：浏览器
MediaRecorder 录音上传，后台 faster-whisper（small/int8/CPU）
本地转写，音频不出服务器、不落盘保留（临时文件转完即删）。

依赖隔离 venv（与协议侧车同模式）：镜像 /opt/asr-venv，
过渡部署 /svcdata/asr-venv，start.sh 拼 PYTHONPATH。
模型缓存 /svcdata/asr-models（env MUSEHUB_ASR_DIR 可覆盖），
首次转写自动下载 small 模型，之后常驻内存复用。
缺依赖/模型下载失败抛 AsrUnavailable，前端明说不假装。
"""
import os
import tempfile
import threading

ASR_MAX_BYTES = 25 * 1024 * 1024
_MODEL_NAME = os.environ.get("MUSEHUB_ASR_MODEL", "small")
_MODEL_DIR = os.environ.get("MUSEHUB_ASR_DIR", "/svcdata/asr-models")
_lock = threading.Lock()
_model = None


class AsrUnavailable(RuntimeError):
    pass


def _load_model():
    global _model
    if _model is not None:
        return _model
    try:
        from faster_whisper import WhisperModel
    except Exception as e:  # noqa: BLE001
        raise AsrUnavailable(
            "后台转写组件未安装（faster-whisper 缺失）") from e
    try:
        os.makedirs(_MODEL_DIR, exist_ok=True)
        _model = WhisperModel(
            _MODEL_NAME, device="cpu", compute_type="int8",
            cpu_threads=4, download_root=_MODEL_DIR)
    except Exception as e:  # noqa: BLE001
        raise AsrUnavailable(f"转写模型加载失败：{e}") from e
    return _model


def transcribe_audio(data: bytes, filename: str = "voice.webm") -> str:
    """录音字节 -> 中文文本。空音频/超限抛 ValueError，
    组件不可用抛 AsrUnavailable。串行执行防 CPU 打满。"""
    if not data:
        raise ValueError("录音为空")
    if len(data) > ASR_MAX_BYTES:
        raise ValueError("录音超过 25MB 上限")
    suffix = os.path.splitext(str(filename or ""))[1].lower()
    if suffix not in (".webm", ".ogg", ".mp3", ".m4a", ".wav",
                      ".mp4", ".aac", ".flac"):
        suffix = ".webm"
    with _lock:
        model = _load_model()
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                    suffix=suffix, delete=False) as f:
                f.write(data)
                tmp = f.name
            segments, _info = model.transcribe(
                tmp, language="zh", beam_size=1,
                vad_filter=True)
            text = "".join(s.text for s in segments).strip()
        except AsrUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            raise AsrUnavailable(f"转写失败：{e}") from e
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return text
