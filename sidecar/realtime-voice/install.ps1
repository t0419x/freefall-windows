# Install the realtime-voice sidecar to D:\tools\freefall-voice (hidden task).
# Usage: powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = "Stop"
$Dest = "D:\tools\freefall-voice"
$Src = Split-Path -Parent $MyInvocation.MyCommand.Path
New-Item -ItemType Directory -Force -Path "$Dest\models" | Out-Null
Copy-Item "$Src\bot.py", "$Src\requirements.txt", "$Src\README.md" $Dest -Force

if (-not (Test-Path "$Dest\.venv\Scripts\python.exe")) {
    python -m venv "$Dest\.venv"
}
& "$Dest\.venv\Scripts\python.exe" -m pip install -q --upgrade pip
& "$Dest\.venv\Scripts\python.exe" -m pip install -q -r "$Dest\requirements.txt"

# SenseVoice int8 (sherpa-onnx packaging, ~230 MB)
$SvDir = "$Dest\models\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
if (-not (Test-Path "$SvDir\model.int8.onnx")) {
    $tar = "$Dest\models\sensevoice.tar.bz2"
    Invoke-WebRequest "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2" -OutFile $tar
    tar -xjf $tar -C "$Dest\models"
    Remove-Item $tar
}
# Kokoro (~340 MB total)
if (-not (Test-Path "$Dest\models\kokoro-v1.0.onnx")) {
    Invoke-WebRequest "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx" -OutFile "$Dest\models\kokoro-v1.0.onnx"
}
if (-not (Test-Path "$Dest\models\voices-v1.0.bin")) {
    Invoke-WebRequest "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin" -OutFile "$Dest\models\voices-v1.0.bin"
}

# Hidden autostart at logon
$action = New-ScheduledTaskAction -Execute "$Dest\.venv\Scripts\pythonw.exe" -Argument "`"$Dest\bot.py`"" -WorkingDirectory $Dest
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Hours 0)
Register-ScheduledTask -TaskName "FreefallRealtimeVoice" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "installed to $Dest; task FreefallRealtimeVoice registered (hidden, at logon)"
