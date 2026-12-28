# Freefall 实时语音 sidecar（第一步）

说话 → SenseVoice 本地转文字 → Freefall 任务收件箱执行 → Kokoro 本地语音回复。
Pipecat 串流，Silero VAD 断句。全部本地，唯一网络是 127.0.0.1 回环。

## 组成

- `bot.py`：Pipecat 管线。麦克风 → VAD → SenseVoiceSTT（sherpa-onnx）→
  FreefallTask（投任务、轮询结果）→ KokoroTTS（中文女声 zf_xiaobei）→ 扬声器。
- Freefall 本体新增 `inbox` 模块：`127.0.0.1:18765`，token 文件
  `%APPDATA%\com.freefall.windows\inbox-token.txt`，接口 `/health` `/task`
  `/status?id=` `/stop`。只监听回环，局域网进不来。

## 安装（家 PC，D 盘）

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

装到 `D:\tools\freefall-voice`，模型 SenseVoice int8 约 230MB +
Kokoro 约 340MB，注册隐藏计划任务 `FreefallRealtimeVoice`（登录自启、崩溃重启）。

## 自测（不用麦克风）

```powershell
D:\tools\freefall-voice\.venv\Scripts\python.exe bot.py --health
D:\tools\freefall-voice\.venv\Scripts\python.exe bot.py --selftest-tts "你好，我是 Freefall"
D:\tools\freefall-voice\.venv\Scripts\python.exe bot.py --selftest-stt selftest-tts.wav
D:\tools\freefall-voice\.venv\Scripts\python.exe bot.py --selftest-task "打开记事本"
```

## 待验收 / 下一步

- 真人对麦克风说话全链路（延迟、断句、回声自触发）需真机验收。
- 现在是常开监听（VAD 断句），没有唤醒词；下一步加唤醒词/按键说话防误触发。
- 任务执行中插话打断（barge-in）未做；回复是整段合成后播放。
