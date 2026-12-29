"""Local fastpath for Freefall realtime voice (layer 1).

Rule-based direct execution for high-confidence commands: no Freefall task,
no brain call. Rules aim for precision, not coverage (voxie fastpath idea):
anything not matched returns None and the caller falls through to Freefall.

Reusable interface (also for a future rio-home MCP entry):
    from fastpath import try_fastpath
    result = try_fastpath("打开记事本")
    # {"handled": True, "action": "open_app", "reply": "已打开记事本",
    #  "elapsed_ms": 123}  or None when not matched / dangerous.

Dangerous spoken commands (delete/shutdown/format/taskkill/...) never enter
the local table; they return None like any unmatched text.
"""

import ctypes
import os
import re
import subprocess
import time
from pathlib import Path

# name -> (aliases, launch command, process image for close)
APPS = {
    "记事本": (["记事本", "notepad"], ["notepad.exe"], "notepad.exe"),
    "计算器": (["计算器", "calculator"], ["calc.exe"], "CalculatorApp.exe"),
    "浏览器": (["浏览器", "谷歌浏览器", "chrome", "谷歌"], ["cmd", "/c", "start", "", "chrome"], "chrome.exe"),
    "微信": (
        ["微信", "wechat", "weixin"],
        [r"C:\Program Files\Tencent\WeChat\WeChat.exe"],
        "WeChat.exe",
    ),
    "资源管理器": (["资源管理器", "文件管理器", "我的电脑", "此电脑"], ["explorer.exe"], None),
    "画图": (["画图", "画板"], ["mspaint.exe"], "mspaint.exe"),
    "命令提示符": (["命令提示符", "cmd", "终端"], ["cmd.exe"], None),
}

DANGEROUS = ["删除", "删掉", "关机", "重启", "格式化", "taskkill", "卸载", "清空", "杀掉进程"]

_PUNCT = re.compile(r"[，。！？、,.!?;；:：\s\"'“”‘’]+")


def _norm(text: str) -> str:
    return _PUNCT.sub("", text.strip().lower())


def _key(vk: int, n: int = 1):
    for _ in range(n):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.03)


def _type_text(s: str):
    """Type unicode text via SendInput (no clipboard, no SendKeys escaping)."""
    INPUT_KEYBOARD = 1
    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_KEYUP = 0x0002

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                    ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT)]
        _anonymous_ = ("u",)
        _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

    for ch in s:
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            inp = INPUT(type=INPUT_KEYBOARD,
                        ki=KEYBDINPUT(0, ord(ch), flags, 0, None))
            ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
            time.sleep(0.01)


def _screenshot() -> str:
    from PIL import ImageGrab

    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    name = time.strftime("截图-%Y%m%d-%H%M%S.png")
    ImageGrab.grab().save(desktop / name)
    return name


def _match_app(rest: str):
    for name, (aliases, cmd, proc) in APPS.items():
        if rest in aliases:
            return name, cmd, proc
    return None


def try_fastpath(text: str) -> dict | None:
    """Return a handled-result dict, or None to fall through to Freefall."""
    t0 = time.time()
    raw = text.strip()
    s = _norm(raw)
    if not s or any(d in s for d in DANGEROUS):
        return None

    def done(action, reply):
        return {"handled": True, "action": action, "reply": reply,
                "elapsed_ms": int((time.time() - t0) * 1000)}

    # time / date
    if s in ("现在几点", "几点了", "现在几点钟", "报时间", "现在时间", "时间"):
        return done("time", time.strftime("现在是%H点%M分"))
    if s in ("今天几号", "今天日期", "报日期", "今天星期几", "星期几"):
        wk = "一二三四五六日"[time.localtime().tm_wday]
        return done("date", time.strftime(f"今天是%m月%d日，星期{wk}"))

    # volume
    if s in ("静音", "取消静音"):
        _key(0xAD)
        return done("volume_mute", "已切换静音")
    m = re.fullmatch(r"(音量)?(大一点|大点|调大|加大|提高音量|音量加|大声点)", s)
    if m:
        _key(0xAF, 5)
        return done("volume_up", "音量已调大")
    m = re.fullmatch(r"(音量)?(小一点|小点|调小|减小|降低音量|音量减|小声点)", s)
    if m:
        _key(0xAE, 5)
        return done("volume_down", "音量已调小")

    # screenshot / lock
    if s in ("截图", "截屏", "截个图", "屏幕截图"):
        return done("screenshot", f"已截图，存在桌面{_screenshot()}")
    if s in ("锁屏", "锁定电脑", "锁定屏幕"):
        ctypes.windll.user32.LockWorkStation()
        return done("lock", "已锁屏")

    # typing: 打字<content> / 输入<content> (keep original casing/content)
    m = re.match(r"^(打字|输入|写上|写)\s*[:：]?\s*(.+)$", raw)
    if m and len(m.group(2).strip()) >= 1:
        content = m.group(2).strip()
        _type_text(content)
        return done("type", f"已输入{content}")

    # open / close app (exact alias only: precision over coverage)
    m = re.fullmatch(r"(打开|开启|启动|运行|开一下|打开一下)(.+)", s)
    if m:
        hit = _match_app(m.group(2))
        if hit:
            name, cmd, _ = hit
            if name == "微信" and not Path(cmd[0]).exists():
                alt = Path(r"D:\Program Files\Tencent\WeChat\WeChat.exe")
                if alt.exists():
                    cmd = [str(alt)]
            subprocess.Popen(cmd, close_fds=True)
            return done("open_app", f"已打开{name}")
        return None
    m = re.fullmatch(r"(关闭|关掉|退出)(.+)", s)
    if m:
        hit = _match_app(m.group(2))
        if hit and hit[2]:
            name, _, proc = hit
            subprocess.run(["taskkill", "/IM", proc], capture_output=True)
            return done("close_app", f"已关闭{name}")
        return None

    return None


if __name__ == "__main__":
    import json
    import sys

    print(json.dumps(try_fastpath(" ".join(sys.argv[1:])), ensure_ascii=False))
