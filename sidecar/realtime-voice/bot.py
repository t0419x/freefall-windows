"""Freefall realtime-voice sidecar, step 1.

Pipeline (Pipecat): microphone -> Silero VAD -> SenseVoice (sherpa-onnx,
local) -> Freefall task inbox (127.0.0.1:18765) -> Kokoro (local) -> speaker.

Speak a task, Freefall executes it (approval_mode=auto), the result is
spoken back. Everything runs locally; the only network calls are loopback.

Config via environment:
  FF_VOICE_HOME     install dir (default: this file's folder)
  FF_INBOX_URL      default http://127.0.0.1:18765
  FF_INBOX_TOKEN_FILE  default %APPDATA%/com.freefall.windows/inbox-token.txt
  FF_KOKORO_VOICE   default zf_xiaobei (Chinese female)
  FF_TASK_MODE      Freefall mode: drive (default) / background / guide / dry-run
  FF_TASK_TIMEOUT   seconds to wait for a task (default 180)

Self-tests (no microphone needed):
  python bot.py --selftest-stt <wav>     transcribe a 16kHz wav
  python bot.py --selftest-tts <text>    synthesize to selftest-tts.wav
  python bot.py --selftest-task <text>   submit a task, print events
  python bot.py --health                 inbox health check
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request
import wave
from pathlib import Path

HOME = Path(os.environ.get("FF_VOICE_HOME", Path(__file__).resolve().parent))
MODELS = HOME / "models"
SENSEVOICE_DIR = MODELS / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
INBOX_URL = os.environ.get("FF_INBOX_URL", "http://127.0.0.1:18765").rstrip("/")
TASK_MODE = os.environ.get("FF_TASK_MODE", "drive")
TASK_TIMEOUT = float(os.environ.get("FF_TASK_TIMEOUT", "180"))
KOKORO_VOICE = os.environ.get("FF_KOKORO_VOICE", "zf_xiaobei")


def log(*args):
    line = time.strftime("%H:%M:%S") + " " + " ".join(str(a) for a in args)
    print(line, flush=True)
    try:  # hidden autostart has no console; keep a log file
        with open(HOME / "bot.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- inbox ----
def token_file() -> Path:
    env = os.environ.get("FF_INBOX_TOKEN_FILE")
    if env:
        return Path(env)
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "com.freefall.windows" / "inbox-token.txt"


def inbox(method: str, path: str, payload: dict | None = None, timeout: float = 10) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(INBOX_URL + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        req.add_header("X-Freefall-Token", token_file().read_text(encoding="utf-8").strip())
    except OSError:
        pass
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def submit_task(text: str) -> int:
    out = inbox("POST", "/task", {"text": text, "mode": TASK_MODE})
    if not out.get("ok"):
        raise RuntimeError(out.get("error", "submit failed"))
    return int(out["id"])


async def wait_task(task_id: int) -> str:
    """Poll the inbox until the task finishes; return text to speak."""
    deadline = time.time() + TASK_TIMEOUT
    said: list[str] = []
    while time.time() < deadline:
        try:
            out = await asyncio.to_thread(inbox, "GET", f"/status?id={task_id}")
        except Exception as e:  # inbox hiccup: keep waiting a bit
            log("status poll error:", e)
            await asyncio.sleep(2)
            continue
        for ev in out.get("events", []):
            if ev.get("kind") == "say" and ev.get("text") not in said:
                said.append(ev["text"])
            if ev.get("kind") == "finished":
                reason = ev.get("reason", "")
                parts = [s for s in said if s.strip()]
                if reason and reason not in ("完成",):
                    parts.append(reason)
                return "。".join(parts) if parts else ("好了" if ev.get("ok") else "没做成")
        await asyncio.sleep(1)
    return "任务还没做完，我先不等了，你看一下面板"


# ------------------------------------------------------------ SenseVoice ----
_recognizer = None


def recognizer():
    global _recognizer
    if _recognizer is None:
        import sherpa_onnx

        model = SENSEVOICE_DIR / "model.int8.onnx"
        tokens = SENSEVOICE_DIR / "tokens.txt"
        if not model.exists():
            raise FileNotFoundError(f"SenseVoice model missing: {model} (run install.ps1)")
        _recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model),
            tokens=str(tokens),
            num_threads=4,
            use_itn=True,
            language="zh",
        )
    return _recognizer


_TAG = re.compile(r"<\|[^|]*\|>")


def transcribe_pcm16(audio: bytes, sample_rate: int = 16000) -> str:
    import numpy as np

    samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
    stream = recognizer().create_stream()
    stream.accept_waveform(sample_rate, samples)
    recognizer().decode_stream(stream)
    return _TAG.sub("", stream.result.text).strip()


# ------------------------------------------------------------------ bot ----
async def run_bot():
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.frames.frames import Frame, TextFrame, TranscriptionFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.services.kokoro.tts import KokoroTTSService
    from pipecat.services.stt_service import SegmentedSTTService
    from pipecat.transcriptions.language import Language
    from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
    from pipecat.workers.runner import WorkerRunner

    class SenseVoiceSTT(SegmentedSTTService):
        async def run_stt(self, audio: bytes):
            text = await asyncio.to_thread(transcribe_pcm16, audio, self._sample_rate or 16000)
            log("heard:", text)
            if text:
                yield TranscriptionFrame(text, "", time.strftime("%Y-%m-%dT%H:%M:%S"), Language.ZH)

    class FreefallTask(FrameProcessor):
        async def process_frame(self, frame: Frame, direction: FrameDirection):
            await super().process_frame(frame, direction)
            if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
                text = frame.text.strip()
                if not text:
                    return
                asyncio.create_task(self._run(text))
                return  # consumed: the reply goes to TTS as TextFrame
            await self.push_frame(frame, direction)

        async def _run(self, text: str):
            try:
                from fastpath import try_fastpath

                hit = await asyncio.to_thread(try_fastpath, text)
                if hit:
                    log("fastpath:", hit)
                    await self.push_frame(TextFrame(hit["reply"]))
                    return
                await self.push_frame(TextFrame("收到，我来做"))
                task_id = await asyncio.to_thread(submit_task, text)
                log("task", task_id, text)
                reply = await wait_task(task_id)
            except Exception as e:
                log("task error:", e)
                reply = f"没连上 Freefall，{e}"
            log("speak:", reply)
            await self.push_frame(TextFrame(reply))

    mic_index = None
    try:  # pin the real microphone; never a virtual cable by accident
        import pyaudio

        pa = pyaudio.PyAudio()
        want = os.environ.get("FF_MIC_NAME", "Realtek")
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            if info["maxInputChannels"] > 0 and want in info["name"] and "麦克风" in info["name"]:
                mic_index = i
                break
        log("mic device:", mic_index, pa.get_device_info_by_index(mic_index)["name"] if mic_index is not None else "default")
        pa.terminate()
    except Exception as e:
        log("mic pin failed, using default:", e)
    transport = LocalAudioTransport(
        LocalAudioTransportParams(
            input_device_index=mic_index,
            audio_in_enabled=True,
            audio_out_enabled=True,
            vad_analyzer=SileroVADAnalyzer(),
        )
    )
    stt = SenseVoiceSTT(sample_rate=16000)
    tts = KokoroTTSService(
        model_path=str(MODELS / "kokoro-v1.0.onnx"),
        voices_path=str(MODELS / "voices-v1.0.bin"),
        settings=KokoroTTSService.Settings(voice=KOKORO_VOICE, language=Language.ZH),
    )
    pipeline = Pipeline([transport.input(), stt, FreefallTask(), tts, transport.output()])
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
        idle_timeout_secs=None,
    )
    runner = WorkerRunner()
    await runner.add_workers(worker)
    log("realtime voice ready: speak a task")
    await runner.run()


# ------------------------------------------------------------- selftest ----
def selftest_stt(wav_path: str) -> int:
    with wave.open(wav_path, "rb") as w:
        rate, frames = w.getframerate(), w.readframes(w.getnframes())
        assert w.getnchannels() == 1 and w.getsampwidth() == 2, "need mono 16-bit wav"
    t0 = time.time()
    text = transcribe_pcm16(frames, rate)
    log(f"stt ({time.time()-t0:.2f}s):", text)
    return 0 if text else 1


def selftest_tts(text: str) -> int:
    from kokoro_onnx import Kokoro

    kokoro = Kokoro(str(MODELS / "kokoro-v1.0.onnx"), str(MODELS / "voices-v1.0.bin"))
    t0 = time.time()
    samples, rate = kokoro.create(text, voice=KOKORO_VOICE, lang="cmn")
    out = HOME / "selftest-tts.wav"
    import numpy as np

    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    log(f"tts ({time.time()-t0:.2f}s) -> {out} rate={rate} bytes={len(pcm)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest-stt", metavar="WAV")
    ap.add_argument("--selftest-tts", metavar="TEXT")
    ap.add_argument("--selftest-task", metavar="TEXT")
    ap.add_argument("--health", action="store_true")
    ap.add_argument("--selftest-fastpath", metavar="TEXT")
    args = ap.parse_args()
    if args.selftest_fastpath:
        from fastpath import try_fastpath

        print(try_fastpath(args.selftest_fastpath))
        return 0
    if args.health:
        print(inbox("GET", "/health"))
        return 0
    if args.selftest_stt:
        return selftest_stt(args.selftest_stt)
    if args.selftest_tts:
        return selftest_tts(args.selftest_tts)
    if args.selftest_task:
        task_id = submit_task(args.selftest_task)
        log("task", task_id)
        print(asyncio.run(wait_task(task_id)))
        return 0
    asyncio.run(run_bot())
    return 0


if __name__ == "__main__":
    sys.exit(main())
