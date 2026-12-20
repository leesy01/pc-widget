"""PC 상태 위젯 — CPU · 메모리 · GPU 를 화면 구석에 작게 띄워 두고, 자세히 보기와 최적화 버튼을 둔다."""
import ctypes
import json
import os
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import winreg
from ctypes import wintypes

import psutil

APP_NAME = "PC 상태 위젯"
APP_VERSION = "1.1.0"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PCWidget"
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "PCWidget")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

DEFAULT_CONFIG = {"x": None, "y": None, "alpha": 0.9, "topmost": True, "expanded": False, "locked": False}

# 색
BG = "#1b1d23"
FG = "#e6e6e6"
SUB = "#9aa0a6"
BAR_BG = "#2c2f36"
BTN = "#2c2f36"
BTN_HOVER = "#3a3e47"
OK = "#4caf7a"
WARN = "#e0b84f"
BAD = "#e05d5d"
ACCENT = "#6aa9ff"
FONT = "Malgun Gothic"

W_SMALL = 176    # 기본(간단히) 창 너비
W_BIG = 240      # 자세히 창 너비
PAD = 12
TICK_MS = 1000   # 갱신 간격
MSG_SECONDS = 8  # 최적화 결과 보여주는 시간


# ---------------------------------------------------------------- 설정
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        for k in DEFAULT_CONFIG:
            if k in data:
                cfg[k] = data[k]
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        pass


# ---------------------------------------------------------------- 자동 실행
def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        w = exe[:-10] + "pythonw.exe"
        if os.path.exists(w):
            exe = w
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def set_autostart(on):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass


# ---------------------------------------------------------------- GPU (엔비디아 NVML)
class _Util(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Mem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class NvGpu:
    """엔비디아 드라이버의 nvml.dll 을 직접 불러 쓴다. 없으면 available=False."""

    def __init__(self):
        self.available = False
        try:
            path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvml.dll")
            self.lib = ctypes.CDLL(path)
            if self.lib.nvmlInit_v2() != 0:
                return
            self.handle = ctypes.c_void_p()
            if self.lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.handle)) != 0:
                return
            self.available = True
        except Exception:
            self.available = False

    def read(self):
        """(사용률 %, 온도 °C, VRAM 사용 바이트, VRAM 전체 바이트) — 실패하면 None."""
        if not self.available:
            return None
        try:
            u, m, t = _Util(), _Mem(), ctypes.c_uint()
            if self.lib.nvmlDeviceGetUtilizationRates(self.handle, ctypes.byref(u)) != 0:
                return None
            self.lib.nvmlDeviceGetTemperature(self.handle, 0, ctypes.byref(t))
            self.lib.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(m))
            return u.gpu, t.value, m.used, m.total
        except Exception:
            return None


# ---------------------------------------------------------------- 프로세스 목록 (한 번에 읽기)
# 프로세스를 하나씩 열면 0.35초 걸려서, 커널에서 모든 프로세스 정보를 한 번에 받는다 (~3ms).
# 메모리 값은 작업 관리자 "메모리" 칸과 같은 전용 작업 집합(WorkingSetPrivateSize).
_ntdll = ctypes.WinDLL("ntdll")
_ntdll.NtQuerySystemInformation.restype = ctypes.c_long
_ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                            ctypes.POINTER(ctypes.c_ulong)]
_proc_buf = [ctypes.create_string_buffer(1 << 20)]

# 끌 수 없는 윈도우 시스템 프로세스 — "많이 쓰는 앱" 목록에서 뺀다
HIDE_PROCS = {
    "system", "registry", "memory compression", "svchost", "dwm", "csrss", "lsass", "services",
    "smss", "wininit", "winlogon", "fontdrvhost", "msmpeng", "secure system", "lsaiso",
    "searchindexer", "spoolsv", "audiodg", "wudfhost", "conhost", "sihost", "taskhostw",
    "runtimebroker", "ctfmon", "dllhost", "smartscreen", "searchhost", "startmenuexperiencehost",
    "shellexperiencehost", "textinputhost", "nissrv", "securityhealthservice",
}


def iter_processes():
    """(pid, 이름(.exe 뺌), 전용 메모리 바이트) 를 모두 돌려준다."""
    ret = ctypes.c_ulong()
    while True:
        buf = _proc_buf[0]
        st = _ntdll.NtQuerySystemInformation(5, buf, len(buf), ctypes.byref(ret))
        if st == -1073741820:   # STATUS_INFO_LENGTH_MISMATCH → 버퍼 키우고 다시
            _proc_buf[0] = ctypes.create_string_buffer(max(ret.value + 65536, len(buf) * 2))
            continue
        if st != 0:
            return []
        break
    raw = buf.raw
    base = ctypes.addressof(buf)
    out = []
    off = 0
    while True:
        nxt = struct.unpack_from("<I", raw, off)[0]
        private = struct.unpack_from("<q", raw, off + 8)[0]
        nlen = struct.unpack_from("<H", raw, off + 56)[0]
        nptr = struct.unpack_from("<Q", raw, off + 64)[0]
        pid = struct.unpack_from("<Q", raw, off + 80)[0]
        if nlen and nptr:
            s = nptr - base
            name = raw[s:s + nlen].decode("utf-16-le", errors="ignore")
            if name.lower().endswith(".exe"):
                name = name[:-4]
            out.append((pid, name, private))
        if not nxt:
            break
        off += nxt
    return out


def process_memory():
    """{앱 이름: 전용 메모리 바이트} — 같은 이름은 합치고 시스템 프로세스는 뺀다."""
    sums = {}
    for _, name, private in iter_processes():
        if name.lower() not in HIDE_PROCS:
            sums[name] = sums.get(name, 0) + private
    return sums


# ---------------------------------------------------------------- 최적화
# 메모리 정리는 이 목록에 있는 앱에만 한다.
# 게임·안티치트(메이플 BlackCipher, 라이엇 뱅가드 등)는 다른 프로그램이 손대는 걸 감시하므로
# "빼는 목록"이 아니라 "넣는 목록"으로 안전한 앱만 고른다.
TRIM_APPS = {
    # 브라우저
    "chrome", "msedge", "msedgewebview2", "firefox", "whale", "opera", "brave",
    # 메신저 · 협업
    "discord", "kakaotalk", "slack", "teams", "ms-teams", "notion", "telegram",
    # 런처의 웹 화면 (게임 본체 아님)
    "steamwebhelper", "epicwebhelper", "epicgameslauncher", "overwolfbrowser",
    # 윈도우 · 기타 상주 앱
    "explorer", "onedrive", "phoneexperiencehost", "widgets", "spotify",
    "razerappengine", "code",
}

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.K32EmptyWorkingSet.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

TEMP_MIN_AGE = 24 * 3600   # 하루 넘은 임시 파일만 지운다
TEMP_SKIP_DIRS = {"claude"}  # Claude 작업 폴더는 건드리지 않음


def trim_memory():
    """TRIM_APPS 의 당장 안 쓰는 메모리를 비운다. (줄어든 바이트, 정리한 앱 수)"""
    me = os.getpid()
    targets = [(pid, private) for pid, name, private in iter_processes()
               if pid != me and name.lower() in TRIM_APPS]
    before = sum(p for _, p in targets)
    done = 0
    for pid, _ in targets:
        h = _k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            if _k32.K32EmptyWorkingSet(h):
                done += 1
        finally:
            _k32.CloseHandle(h)
    time.sleep(0.5)
    pids = {pid for pid, _ in targets}
    after = sum(p for pid, _, p in iter_processes() if pid in pids)
    return max(0, before - after), done


def clean_temp():
    """%TEMP% 의 하루 넘은 파일을 지운다 (쓰는 중인 파일은 건너뜀). (지운 바이트, 파일 수)"""
    root = os.environ.get("TEMP") or os.environ.get("TMP")
    if not root or not os.path.isdir(root):
        return 0, 0
    cutoff = time.time() - TEMP_MIN_AGE
    freed = files = 0

    def rm_file(p):
        nonlocal freed, files
        try:
            st = os.stat(p)
            if st.st_mtime < cutoff:
                os.remove(p)
                freed += st.st_size
                files += 1
        except OSError:
            pass

    for entry in os.scandir(root):
        if entry.name.lower() in TEMP_SKIP_DIRS:
            continue
        try:
            if entry.is_symlink():
                continue
            if entry.is_file():
                rm_file(entry.path)
            elif entry.is_dir():
                for d, subdirs, names in os.walk(entry.path, topdown=False):
                    for n in names:
                        rm_file(os.path.join(d, n))
                    try:
                        os.rmdir(d)          # 비었으면 지워짐, 아니면 그냥 실패
                    except OSError:
                        pass
        except OSError:
            pass
    return freed, files


def optimize():
    trimmed, apps = trim_memory()
    temp_bytes, temp_files = clean_temp()
    return {"trimmed": trimmed, "apps": apps, "temp": temp_bytes, "temp_files": temp_files}


# ---------------------------------------------------------------- 모니터 (여러 대 지원)
class _MonInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


_u32 = ctypes.WinDLL("user32")
_u32.MonitorFromPoint.restype = wintypes.HANDLE
_u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
_u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonInfo)]


def monitor_rect(x, y, nearest=True):
    """(x, y) 가 있는 모니터의 (왼, 위, 오른, 아래). nearest=False 면 어느 모니터에도 없을 때 None."""
    h = _u32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2 if nearest else 0)
    if not h:
        return None
    mi = _MonInfo()
    mi.cbSize = ctypes.sizeof(_MonInfo)
    if not _u32.GetMonitorInfoW(h, ctypes.byref(mi)):
        return None
    r = mi.rcMonitor
    return r.left, r.top, r.right, r.bottom


# ---------------------------------------------------------------- 숫자 꾸미기
def level_color(pct, warn=70, bad=90):
    if pct >= bad:
        return BAD
    if pct >= warn:
        return WARN
    return OK


def fmt_rate(bps):
    if bps >= 1024 ** 2:
        return f"{bps / 1024 ** 2:.1f}MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f}KB/s"
    return f"{bps:.0f}B/s"


def fmt_gb(b):
    gb = b / 1024 ** 3
    return f"{gb:,.0f}GB" if gb >= 100 else f"{gb:.1f}GB"


def fmt_size(b):
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.1f}GB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:.0f}MB"
    return f"{b / 1024:.0f}KB"


# ---------------------------------------------------------------- 위젯
class Widget:
    def __init__(self):
        self.cfg = load_config()
        self.gpu = NvGpu()
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)          # 테두리·작업 표시줄 없음
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", bool(self.cfg["topmost"]))
        self.root.attributes("-alpha", float(self.cfg["alpha"]))

        self.cv = tk.Canvas(self.root, width=W_SMALL, height=10, bg=BG, highlightthickness=0, bd=0)
        self.cv.pack()
        self._last = {}            # 캔버스 항목별 마지막 값 (바뀔 때만 다시 그림)
        self._drag = None
        self.optimizing = False
        self._opt_result = None    # 작업 스레드가 넣고, tick 이 꺼내 씀
        self.msg = None            # (줄1, 줄2) 최적화 결과
        self.msg_until = 0.0

        self.build()
        self.place_window(first=True)

        self.cv.bind("<ButtonPress-1>", self.drag_start)
        self.cv.bind("<B1-Motion>", self.drag_move)
        self.cv.bind("<ButtonRelease-1>", self.drag_end)
        self.cv.bind("<Button-3>", self.show_menu)

        psutil.cpu_percent(None)
        self.net_prev = psutil.net_io_counters()
        self.net_t = time.monotonic()
        self.tick_n = 0
        self.root.after(300, self.tick)

    @property
    def W(self):
        return W_BIG if self.cfg["expanded"] else W_SMALL

    # ---------- 그리기 틀
    def build(self):
        cv = self.cv
        W = self.W
        cv.delete("all")
        self._last.clear()
        big = self.cfg["expanded"]
        y = PAD
        cv.create_text(PAD, y, text="PC 상태", fill=SUB, font=(FONT, 9, "bold"), anchor="nw")
        self.draw_lock(W - PAD - 12, y + 1)
        y += 22

        self.bars = {}
        rows = [("cpu", "CPU"), ("ram", "메모리"), ("gpu", "GPU"), ("vram", "VRAM")]
        if not self.gpu.available:
            rows = rows[:2]
        for key, label in rows:
            cv.create_text(PAD, y, text=label, fill=FG, font=(FONT, 10), anchor="nw")
            val = cv.create_text(W - PAD, y, text="-", fill=FG, font=(FONT, 10, "bold"), anchor="ne")
            y += 21
            cv.create_rectangle(PAD, y, W - PAD, y + 5, fill=BAR_BG, width=0)
            bar = cv.create_rectangle(PAD, y, PAD, y + 5, fill=OK, width=0)
            self.bars[key] = (val, bar, y)
            y += 13

        self.disk_txt = self.net_txt = None
        self.proc_items = []
        if big:
            y += 2
            cv.create_line(PAD, y, W - PAD, y, fill=BAR_BG)
            y += 8
            cv.create_text(PAD, y, text="디스크", fill=SUB, font=(FONT, 9), anchor="nw")
            self.disk_txt = cv.create_text(W - PAD, y, text="-", fill=FG, font=(FONT, 9), anchor="ne")
            y += 20
            cv.create_text(PAD, y, text="네트워크", fill=SUB, font=(FONT, 9), anchor="nw")
            self.net_txt = cv.create_text(W - PAD, y, text="-", fill=FG, font=(FONT, 9), anchor="ne")
            y += 22
            cv.create_line(PAD, y, W - PAD, y, fill=BAR_BG)
            y += 8
            cv.create_text(PAD, y, text="메모리 많이 쓰는 앱", fill=SUB, font=(FONT, 9), anchor="nw")
            y += 20
            for _ in range(3):
                n = cv.create_text(PAD, y, text="", fill=FG, font=(FONT, 9), anchor="nw")
                v = cv.create_text(W - PAD, y, text="", fill=FG, font=(FONT, 9), anchor="ne")
                self.proc_items.append((n, v))
                y += 19

        # 버튼 줄
        y += 6
        gap = 6
        bw = (W - 2 * PAD - gap) // 2
        self.btn_more = self.make_button(PAD, y, PAD + bw, "간단히 ▴" if big else "자세히 ▾",
                                         "btn_more", self.toggle_expanded)
        self.btn_opt = self.make_button(W - PAD - bw, y, W - PAD,
                                        "정리 중…" if self.optimizing else "⚡ 최적화",
                                        "btn_opt", self.start_optimize)
        y += 28

        # 최적화 결과 (몇 초 동안만)
        if self.msg:
            y += 6
            l1, l2 = self.msg
            cv.create_text(PAD, y, text=l1, fill=ACCENT, font=(FONT, 9), anchor="nw")
            y += 18
            cv.create_text(PAD, y, text=l2, fill=ACCENT, font=(FONT, 9), anchor="nw")
            y += 18

        y += PAD - 2
        cv.configure(width=W, height=y)
        self.height = y

    def draw_lock(self, x, y):
        """오른쪽 위 자물쇠 (12x14). 잠금 = 닫힌 고리·파랑, 풀림 = 열린 고리·회색."""
        cv = self.cv
        locked = self.cfg["locked"]
        col = ACCENT if locked else SUB
        tags = ("lock", "button")
        # 클릭하기 쉽게 투명한 넓은 영역
        cv.create_rectangle(x - 6, y - 5, x + 18, y + 19, fill=BG, outline="", tags=tags)
        if locked:
            cv.create_arc(x + 2, y, x + 10, y + 10, start=0, extent=180, style="arc",
                          outline=col, width=2, tags=tags)
            cv.create_line(x + 2, y + 5, x + 2, y + 7, fill=col, width=2, tags=tags)
            cv.create_line(x + 10, y + 5, x + 10, y + 7, fill=col, width=2, tags=tags)
        else:
            # 고리가 위로 들리고 왼쪽 다리가 떨어진 모양
            cv.create_arc(x + 2, y - 3, x + 10, y + 7, start=0, extent=180, style="arc",
                          outline=col, width=2, tags=tags)
            cv.create_line(x + 10, y + 2, x + 10, y + 7, fill=col, width=2, tags=tags)
            cv.create_line(x + 2, y + 2, x + 2, y + 3, fill=col, width=2, tags=tags)
        cv.create_rectangle(x, y + 6, x + 12, y + 14, fill=col, outline="", tags=tags)
        cv.create_rectangle(x + 5, y + 9, x + 7, y + 11, fill=BG, outline="", tags=tags)  # 열쇠 구멍
        cv.tag_bind("lock", "<Enter>", lambda e: cv.configure(cursor="hand2"))
        cv.tag_bind("lock", "<Leave>", lambda e: cv.configure(cursor=""))
        cv.tag_bind("lock", "<ButtonRelease-1>", lambda e: self.toggle_lock())

    def toggle_lock(self):
        self.cfg["locked"] = not self.cfg["locked"]
        save_config(self.cfg)
        self.rebuild()

    def make_button(self, x1, y, x2, label, tag, cmd):
        cv = self.cv
        rect = cv.create_rectangle(x1, y, x2, y + 26, fill=BTN, width=0, tags=(tag, "button"))
        txt = cv.create_text((x1 + x2) // 2, y + 13, text=label, fill=FG, font=(FONT, 9),
                             tags=(tag, "button"))
        cv.tag_bind(tag, "<Enter>", lambda e: (cv.itemconfigure(rect, fill=BTN_HOVER),
                                               cv.configure(cursor="hand2")))
        cv.tag_bind(tag, "<Leave>", lambda e: (cv.itemconfigure(rect, fill=BTN), cv.configure(cursor="")))
        cv.tag_bind(tag, "<ButtonRelease-1>", lambda e: cmd())
        return rect, txt

    def set_text(self, item, text, color=None):
        if item is None:
            return
        key = (item, "t")
        if self._last.get(key) != (text, color):
            self._last[key] = (text, color)
            if color:
                self.cv.itemconfigure(item, text=text, fill=color)
            else:
                self.cv.itemconfigure(item, text=text)

    def set_bar(self, key, pct, text, color):
        if key not in self.bars:
            return
        val, bar, y = self.bars[key]
        self.set_text(val, text, color)
        W = self.W
        x2 = PAD + round((W - 2 * PAD) * max(0.0, min(100.0, pct)) / 100)
        if self._last.get((bar, "b")) != (x2, color):
            self._last[(bar, "b")] = (x2, color)
            self.cv.coords(bar, PAD, y, x2, y + 5)
            self.cv.itemconfigure(bar, fill=color)

    def rebuild(self, keep_right=None):
        self.build()
        self.place_window(keep_right=keep_right)
        self.refresh_all()

    def refresh_all(self):
        try:
            self.update_fast()
            if self.cfg["expanded"]:
                self.update_disk()
                self.update_procs()
        except Exception:
            pass

    # ---------- 갱신
    def tick(self):
        try:
            if self._opt_result is not None:
                self.finish_optimize(self._opt_result)
                self._opt_result = None
            if self.msg and time.monotonic() > self.msg_until:
                self.msg = None
                self.rebuild()
            self.update_fast()
            if self.cfg["expanded"]:
                if self.tick_n % 10 == 0:
                    self.update_disk()
                if self.tick_n % 3 == 0:
                    self.update_procs()
        except Exception:
            pass
        self.tick_n += 1
        self.root.after(TICK_MS, self.tick)

    def update_fast(self):
        # 화면을 다시 그린 직후처럼 너무 짧은 간격이면 CPU 값이 튀므로 지난 값을 쓴다
        now = time.monotonic()
        if now - getattr(self, "_cpu_t", 0) >= 0.5:
            self._cpu = psutil.cpu_percent(None)
            self._cpu_t = now
        cpu = self._cpu
        self.set_bar("cpu", cpu, f"{cpu:.0f}%", level_color(cpu))

        vm = psutil.virtual_memory()
        used = vm.total - vm.available
        self.set_bar("ram", vm.percent,
                     f"{used / 1024 ** 3:.1f} / {vm.total / 1024 ** 3:.0f}GB",
                     level_color(vm.percent, 80, 90))

        if self.gpu.available:
            g = self.gpu.read()
            if g:
                util, temp, vu, vt = g
                tcol = level_color(temp, 75, 85)
                col = BAD if (util >= 90 or tcol == BAD) else (WARN if (util >= 70 or tcol == WARN) else OK)
                self.set_bar("gpu", util, f"{util}% · {temp}°C", col)
                vp = vu / vt * 100 if vt else 0
                self.set_bar("vram", vp, f"{vu / 1024 ** 3:.1f} / {vt / 1024 ** 3:.0f}GB", level_color(vp, 80, 92))

        now = time.monotonic()
        net = psutil.net_io_counters()
        dt = max(0.001, now - self.net_t)
        down = (net.bytes_recv - self.net_prev.bytes_recv) / dt
        up = (net.bytes_sent - self.net_prev.bytes_sent) / dt
        self.net_prev, self.net_t = net, now
        self.set_text(self.net_txt, f"↓ {fmt_rate(down)}   ↑ {fmt_rate(up)}")

    def update_disk(self):
        parts = []
        for d in ("C:\\", "D:\\"):
            try:
                parts.append((d[0], psutil.disk_usage(d)))
            except Exception:
                pass
        text = "   ".join(f"{n} {fmt_gb(u.free)} 남음" for n, u in parts)
        worst = max((u.percent for _, u in parts), default=0)
        self.set_text(self.disk_txt, text, level_color(worst, 85, 95))

    def update_procs(self):
        top = sorted(process_memory().items(), key=lambda kv: kv[1], reverse=True)[:3]
        for i, (n_item, v_item) in enumerate(self.proc_items):
            if i < len(top):
                name, b = top[i]
                if len(name) > 20:
                    name = name[:19] + "…"
                self.set_text(n_item, name)
                self.set_text(v_item, fmt_size(b))
            else:
                self.set_text(n_item, "")
                self.set_text(v_item, "")

    # ---------- 버튼 동작
    def toggle_expanded(self):
        right = self.root.winfo_x() + self.W     # 오른쪽 끝을 기준으로 넓히고 줄임
        self.cfg["expanded"] = not self.cfg["expanded"]
        save_config(self.cfg)
        self.rebuild(keep_right=right)

    def start_optimize(self):
        if self.optimizing:
            return
        self.optimizing = True
        self.msg = None
        self.rebuild()

        def work():
            try:
                res = optimize()
            except Exception:
                res = {"error": True}
            self._opt_result = res

        threading.Thread(target=work, daemon=True).start()

    def finish_optimize(self, res):
        self.optimizing = False
        if res.get("error"):
            self.msg = ("최적화 중 문제가 생겼어요", "")
        else:
            t = res["trimmed"]
            l1 = f"메모리 {fmt_size(t)} 정리" if t >= 20 * 1024 ** 2 else "메모리는 이미 정리돼 있어요"
            l2 = f"임시 파일 {fmt_size(res['temp'])} 삭제" if res["temp_files"] else "지울 임시 파일 없음"
            self.msg = (l1, l2)
        self.msg_until = time.monotonic() + MSG_SECONDS
        self.rebuild()

    # ---------- 창 위치
    def place_window(self, first=False, keep_right=None):
        self.root.update_idletasks()
        W = self.W
        if first:
            x, y = self.cfg.get("x"), self.cfg.get("y")
            # 저장된 자리가 지금 연결된 모니터 어디에도 없으면 (모니터를 뺐을 때 등) 주 모니터 오른쪽 위
            if x is None or y is None or monitor_rect(x + 20, y + 20, nearest=False) is None:
                sw = self.root.winfo_screenwidth()
                x, y = sw - W - 20, 20
        else:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            if keep_right is not None:
                x = keep_right - W
        # 창이 놓인 모니터 안으로만 맞춘다 (두 번째 모니터도 그대로 둠)
        ml, mt, mr, mb = monitor_rect(x + W // 2, y + 20)
        x = max(ml, min(int(x), mr - W))
        y = max(mt, min(int(y), mb - 40))
        self.root.geometry(f"{W}x{self.height}+{x}+{y}")
        if not first:
            self.cfg["x"], self.cfg["y"] = x, y
            save_config(self.cfg)

    def drag_start(self, e):
        cur = self.cv.find_withtag("current")
        if self.cfg["locked"] or (cur and "button" in self.cv.gettags(cur[0])):
            self._drag = None          # 잠겨 있거나 버튼 누를 땐 창을 끌지 않음
            return
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def drag_move(self, e):
        if self._drag:
            dx, dy = self._drag
            self.root.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def drag_end(self, e):
        if self._drag:
            self._drag = None
            self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
            save_config(self.cfg)

    # ---------- 메뉴
    def show_menu(self, e):
        m = tk.Menu(self.root, tearoff=0)
        am = tk.Menu(m, tearoff=0)
        for a in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5):
            mark = "● " if abs(self.cfg["alpha"] - a) < 0.01 else "   "
            am.add_command(label=f"{mark}{int(a * 100)}%", command=lambda a=a: self.set_alpha(a))
        m.add_cascade(label="투명도", menu=am)
        m.add_command(label=("✔ " if self.cfg["locked"] else "   ") + "위치 고정", command=self.toggle_lock)
        m.add_command(label=("✔ " if self.cfg["topmost"] else "   ") + "항상 위에", command=self.toggle_topmost)
        m.add_command(label=("✔ " if autostart_enabled() else "   ") + "윈도우 시작할 때 실행",
                      command=self.toggle_autostart)
        m.add_separator()
        m.add_command(label="작업 관리자 열기", command=self.open_taskmgr)
        m.add_command(label="닫기", command=self.root.destroy)
        m.tk_popup(e.x_root, e.y_root)

    def set_alpha(self, a):
        self.cfg["alpha"] = a
        self.root.attributes("-alpha", a)
        save_config(self.cfg)

    def toggle_topmost(self):
        self.cfg["topmost"] = not self.cfg["topmost"]
        self.root.attributes("-topmost", self.cfg["topmost"])
        save_config(self.cfg)

    def toggle_autostart(self):
        try:
            set_autostart(not autostart_enabled())
        except Exception:
            pass

    def open_taskmgr(self):
        try:
            subprocess.Popen(["taskmgr.exe"], creationflags=0x08000000)
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


def single_instance():
    _k32.CreateMutexW.restype = wintypes.HANDLE
    h = _k32.CreateMutexW(None, False, "PCWidget_singleton_mutex")
    if ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS
        return None
    return h


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    mutex = single_instance()
    if mutex is None:
        return
    Widget().run()


if __name__ == "__main__":
    main()
