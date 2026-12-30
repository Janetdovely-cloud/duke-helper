# -*- coding: utf-8 -*-
"""督課助手 操作視窗（Windows 11）"""
import os
import sys
import queue
import threading
import time
import traceback
import datetime as dt
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("DUKE_HOME") or APP_DIR.parent)
VERSION = "1.1.7"
UPDATE_REPO = "Janetdovely-cloud/duke-helper"
UPDATE_BRANCH = "main"
REPORT_URL = "https://script.google.com/macros/s/AKfycbxu7y6rMm4sOmyj1uNRg5X4NLgzJYJpCz5LEM6cl2OpaGg3qXbr46NZccr8DxviNfdx/exec"

# ───────── 輸出導向視窗（pythonw 沒有黑色視窗）─────────
LOG_Q = queue.Queue()


class QueueWriter:
    def __init__(self, tag):
        self.tag, self.buf = tag, ""

    def write(self, s):
        try:
            if os.environ.get("DUKE_CONSOLE") and sys.__stdout__:
                sys.__stdout__.write(str(s))
        except Exception:
            pass
        self.buf += str(s)
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                LOG_Q.put((self.tag, line))
        return len(s)

    def flush(self):
        pass

    def reconfigure(self, **kw):
        pass


sys.stdout = QueueWriter("out")
sys.stderr = QueueWriter("err")


def crash_log(text):
    try:
        (ROOT / "logs").mkdir(exist_ok=True)
        with open(ROOT / "logs" / "error.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{dt.datetime.now():%Y-%m-%d %H:%M:%S}]\n{text}\n")
    except Exception:
        pass


# 附帶的 Python 執行環境：讓擴充模組找得到 DLL
if os.name == "nt":
    for sub in ("", "Library\\bin", "DLLs"):
        p = Path(sys.base_prefix) / sub
        if p.is_dir():
            try:
                os.add_dll_directory(str(p))
            except Exception:
                pass
    for env, sub in (("TCL_LIBRARY", "Library\\lib\\tcl8.6"), ("TK_LIBRARY", "Library\\lib\\tk8.6")):
        p = Path(sys.base_prefix) / sub
        if p.is_dir() and not os.environ.get(env):
            os.environ[env] = str(p)
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

# ───────── 預設設定檔 ─────────
DEFAULT_CFG = {
    "system": {"schedule_url": "https://student.lccnet.com.tw/Index.aspx",
               "schedule_menu": "線上真人看課", "branches": ["中壢"]},
    "zoom": {"display_name": "督課助理", "teacher_is_host": True,
             "teacher_name_map": {}, "fallback_to_host": True},
    "timing": {"join_before_minutes": 20, "check_interval_seconds": 30, "start_grace_minutes": 5,
               "mute_threshold_minutes": 12, "repeat_minutes": 5, "max_reminders": 3,
               "absent_alert_minutes": 0, "absent_repeat_minutes": 5, "absent_max_alerts": 3,
               "leave_after_end_minutes": 2},
    "share_check": {"enabled": True, "message_teacher": False,
                    "message": "老師您好，提醒您目前沒有分享畫面喔！"},
    "silence_check": {"enabled": True, "silence_minutes": 5, "silence_repeat_minutes": 5,
                      "silence_max_alerts": 3, "message_teacher": False,
                      "message": "老師您好，目前好像沒有聽到聲音，請確認麥克風是否正常喔！"},
    "notify": {"sound": True, "popup": True, "toast": False},
    "reminder": {"message": "老師記得要開麥克風唷~"},
    "browser": {"channel": "msedge"},
}

COMMENTS = {
    "schedule_url": "學管系統網址（看課表在「我的最愛」裡）",
    "schedule_menu": "「我的最愛」選單裡看課表那一項的文字",
    "branches": "只督這些分校的課；[] 代表全部",
    "display_name": "督課助理在 Zoom 裡顯示的名字",
    "teacher_is_host": "主持人就是講師",
    "teacher_name_map": "講師名字對照：看課表老師名稱 → Zoom 裡的名字（有填的老師會優先用這裡的名字找）",
    "fallback_to_host": "找不到老師名字時改看主持人",
    "join_before_minutes": "開課前幾分鐘開始找 ENTER",
    "check_interval_seconds": "每幾秒檢查一次",
    "start_grace_minutes": "上課後前 15 分鐘：靜音／未分享超過幾分鐘就提醒",
    "mute_threshold_minutes": "其他時間：連續靜音／未分享超過幾分鐘就提醒",
    "repeat_minutes": "提醒後仍未改善，隔幾分鐘再提醒",
    "max_reminders": "最多提醒幾次",
    "absent_alert_minutes": "開課後幾分鐘開始檢查老師是否上線",
    "absent_repeat_minutes": "老師未上線，隔幾分鐘再通知",
    "absent_max_alerts": "老師未上線最多通知幾次",
    "leave_after_end_minutes": "下課後幾分鐘離開教室",
    "silence_minutes": "老師麥克風開著，連續幾分鐘沒有聲音就提醒",
    "silence_repeat_minutes": "沒聲音提醒後，隔幾分鐘再提醒",
    "silence_max_alerts": "沒聲音最多提醒幾次",
    "channel": "msedge = Edge；chrome = Chrome",
}


def deep_merge(base, over):
    out = {}
    for k, v in base.items():
        if isinstance(v, dict) and isinstance(over.get(k), dict) and k != "teacher_name_map":
            out[k] = deep_merge(v, over[k])
        elif k in over:
            out[k] = over[k]
        else:
            out[k] = v
    for k, v in over.items():
        if k not in out:
            out[k] = v
    return out


def _q(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_q(x) for x in v) + "]"
    return '"' + str(v).replace('"', "”").replace("\n", " ") + '"'


def dump_config(cfg):
    lines = ["# ===== Zoom 自動督課助手 設定檔 =====",
             "# 建議直接在督課助手視窗的「設定」分頁修改", ""]

    def emit(d, indent):
        for k, v in d.items():
            if str(k).startswith("_"):
                continue
            pad = "  " * indent
            com = COMMENTS.get(k)
            if com and not isinstance(v, dict):
                lines.append(f"{pad}# {com}")
            if isinstance(v, dict):
                if com:
                    lines.append(f"{pad}# {com}")
                lines.append(f"{pad}{k}:")
                emit(v, indent + 1)
            else:
                lines.append(f"{pad}{k}: {_q(v)}")
        if indent == 0:
            lines.append("")

    for top, sect in cfg.items():
        if str(top).startswith("_"):
            continue
        lines.append(f"{top}:")
        emit(sect, 1) if isinstance(sect, dict) else None
        lines.append("")
    return "\n".join(lines)


# ───────── 載入督課核心程式 ─────────
CORE_ERR = None
try:
    sys.path.insert(0, str(APP_DIR))
    import duke
    duke.BASE = ROOT
except Exception:
    duke = None
    CORE_ERR = traceback.format_exc()
    crash_log(CORE_ERR)


def ensure_config():
    f = ROOT / "config.yaml"
    if not f.exists():
        f.write_text(dump_config(DEFAULT_CFG), encoding="utf-8")


def load_cfg():
    ensure_config()
    try:
        raw = duke.load_config() if duke else {}
    except Exception as e:
        messagebox.showerror("督課助手", f"設定檔格式有誤，已改用預設值。\n\n{e}")
        raw = {}
    return deep_merge(DEFAULT_CFG, raw or {})


LAST_CLASSES = []
if duke:
    _orig_rows = duke.rows_to_classes

    def _rows_hook(res, use_branch=True):
        out = _orig_rows(res, use_branch)
        if use_branch:
            LAST_CLASSES[:] = [dict(c) for c in out]
        return out

    duke.rows_to_classes = _rows_hook


# ───────── 背景督課工作 ─────────
class Worker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.sessions = {}
        self.error = None
        self.force_refresh = False

    def wait(self, page, seconds):
        end = time.time() + seconds
        while time.time() < end and not self.stop.is_set() and not self.force_refresh:
            try:
                page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1)

    def run(self):
        import re
        from playwright.sync_api import sync_playwright
        captured = []
        last_refresh = 0
        try:
            duke.keep_awake()
            with sync_playwright() as p:
                duke.PW = p  # 每間教室各開獨立瀏覽器視窗用
                ctx = duke.open_browser(p)

                def intercept(route):
                    captured.append(route.request.url)
                    route.abort()

                zoom_re = re.compile(r"https?://[\w.-]*zoom\.us/(j|s|w)/\d+")
                ctx.route(zoom_re, intercept)
                sched = ctx.pages[0] if ctx.pages else ctx.new_page()
                print("督課助手已啟動。開課前會自動點 ENTER 進教室。")
                while not self.stop.is_set():
                    try:
                        # 學管看課表的視窗被關掉（或瀏覽器當掉）：自動重開，不要一直對已關閉的頁面重試
                        if sched.is_closed():
                            try:
                                sched = ctx.new_page()
                                print(f"[{duke.now():%H:%M:%S}] 學管看課表的視窗被關閉，已自動重新開啟")
                            except Exception:  # 整個瀏覽器都關了：重新啟動學管用的瀏覽器
                                try:
                                    ctx.close()
                                except Exception:
                                    pass
                                ctx = duke.open_browser(p)
                                ctx.route(zoom_re, intercept)
                                sched = ctx.pages[0] if ctx.pages else ctx.new_page()
                                print(f"[{duke.now():%H:%M:%S}] 學管瀏覽器被關閉，已自動重新開啟")
                                duke.alert("學管瀏覽器已重新開啟", "請在視窗中重新登入學管系統，登入後會自動繼續")
                            last_refresh = 0  # 馬上重新讀課表
                        duke.keep_awake()
                        flags = duke.CFG.get("_flags", set())
                        waiting_login = duke.on_login_page(sched) if hasattr(duke, "on_login_page") else False
                        if self.force_refresh or time.time() - last_refresh >= 60 or ("login" in flags and not waiting_login):
                            self.force_refresh = False
                            last_refresh = time.time()
                            duke.refresh_schedule(ctx, sched, self.sessions, captured)
                        duke.process_sessions(self.sessions, self.stop.is_set)
                        wait_s = 5 if "login" in duke.CFG.get("_flags", set()) else duke.T("check_interval_seconds", 30)
                        self.wait(sched, wait_s)
                    except Exception as e:
                        if self.stop.is_set():
                            break
                        print(f"[{duke.now():%H:%M:%S}] 發生錯誤（會自動重試）：{e}")
                        crash_log(traceback.format_exc())
                        self.wait(sched, 10)
                try:
                    duke.close_all_rooms(self.sessions)
                    ctx.close()
                except Exception:
                    pass
        except Exception as e:
            self.error = str(e)
            crash_log(traceback.format_exc())
            print(f"✗ 督課助手無法啟動：{e}")
        print("督課已停止。")


# ───────── 視窗 ─────────
FONT = ("Microsoft JhengHei UI", 10)
FONT_B = ("Microsoft JhengHei UI", 10, "bold")
FONT_T = ("Microsoft JhengHei UI", 16, "bold")
BLUE, GREEN, RED, GRAY = "#1f6feb", "#1a7f37", "#cf222e", "#57606a"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("督課助手")
        self.geometry("1100x720")
        self.minsize(900, 600)
        try:
            self.iconbitmap(str(APP_DIR / "duke.ico"))
        except Exception:
            pass
        self.worker = None
        self.vars = {}
        self.cfg = load_cfg() if duke else DEFAULT_CFG
        if duke:
            duke.CFG = deep_merge(self.cfg, {})
        self._style()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(500, self.tick)
        self.after(2000, lambda: threading.Thread(target=self.check_update, args=(True,), daemon=True).start())
        if CORE_ERR:
            messagebox.showerror("督課助手", "督課程式載入失敗，請把 logs\\error.log 交給維護人員。\n\n" + CORE_ERR[-600:])
        elif not str(self.cfg["system"].get("schedule_url", "")).startswith("http"):
            self.nb.select(self.tab_set)

    # 外觀
    def _style(self):
        st = ttk.Style(self)
        for th in ("vista", "winnative", "clam"):
            if th in st.theme_names():
                st.theme_use(th)
                break
        self.option_add("*Font", FONT)
        st.configure(".", font=FONT)
        st.configure("Treeview", rowheight=30, font=FONT)
        st.configure("Treeview.Heading", font=FONT_B)
        st.configure("TNotebook.Tab", padding=(16, 6), font=FONT)
        st.configure("Accent.TButton", font=FONT_B, padding=(14, 6))
        st.configure("TButton", padding=(10, 5))
        st.configure("Sec.TLabelframe.Label", font=FONT_B, foreground=BLUE)

    def _build(self):
        head = tk.Frame(self, bg="white")
        head.pack(fill="x")
        tk.Label(head, text="督課助手", font=FONT_T, bg="white", fg="#1f2328").pack(side="left", padx=(18, 8), pady=12)
        self.state_lbl = tk.Label(head, text="● 未啟動", font=FONT_B, bg="white", fg=GRAY)
        self.state_lbl.pack(side="left", pady=12)
        bar = tk.Frame(head, bg="white")
        bar.pack(side="right", padx=14)
        self.btn_start = ttk.Button(bar, text="▶ 開始督課", style="Accent.TButton", command=self.start)
        self.btn_stop = ttk.Button(bar, text="■ 停止督課", command=self.stop, state="disabled")
        self.btn_start.pack(side="left", padx=4)
        self.btn_stop.pack(side="left", padx=4)
        ttk.Button(bar, text="重新整理課表", command=self.force_refresh_schedule).pack(side="left", padx=4)
        ttk.Button(bar, text="檢查更新", command=self.check_update).pack(side="left", padx=4)
        ttk.Button(bar, text="回報問題", command=self.open_report_dialog).pack(side="left", padx=4)
        ttk.Button(bar, text="測試通知", command=self.test_alert).pack(side="left", padx=4)
        ttk.Button(bar, text="開啟紀錄資料夾", command=self.open_logs).pack(side="left", padx=4)
        ttk.Separator(self).pack(fill="x")

        foot = tk.Frame(self)
        foot.pack(side="bottom", fill="x", padx=14, pady=(0, 6))
        self.foot_lbl = tk.Label(foot, text=f"版本 {VERSION}　資料夾：{ROOT}", fg=GRAY, font=("Microsoft JhengHei UI", 9))
        self.foot_lbl.pack(side="left")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=12, pady=10)
        self.tab_mon = ttk.Frame(self.nb, padding=8)
        self.tab_set = ttk.Frame(self.nb, padding=8)
        self.tab_help = ttk.Frame(self.nb, padding=16)
        self.nb.add(self.tab_mon, text="督課狀態")
        self.nb.add(self.tab_set, text="設定")
        self.nb.add(self.tab_help, text="使用說明")
        self._build_monitor()
        self._build_settings()
        self._build_help()


    def _build_monitor(self):
        f = self.tab_mon
        self.status_lbl = tk.Label(f, text="按「開始督課」後，督課助手會打開瀏覽器；出現學管系統登入畫面時，請在那個瀏覽器登入。",
                                   anchor="w", justify="left", fg="#1f2328", wraplength=1000)
        self.status_lbl.pack(fill="x", pady=(0, 8))
        ttk.Label(f, text="今日課程", font=FONT_B).pack(anchor="w")
        cols = ("start", "end", "teacher", "title", "state", "mic", "share", "remind")
        heads = ("開始", "結束", "老師", "班級", "狀態", "麥克風", "分享畫面", "提醒次數")
        widths = (60, 60, 110, 330, 140, 90, 90, 120)
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=cols, show="headings", height=7)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w" if c in ("teacher", "title", "state") else "center",
                             stretch=(c == "title"))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.row_keys = []
        self.tree.bind("<Double-1>", self.pick_teacher)
        self.tree.bind("<Button-3>", self.show_row_menu)
        ttk.Label(f, text="提示：按兩下可人工指定講師（★）；按右鍵可「忽略／恢復督課」（僅限今天有效）",
                  foreground=GRAY).pack(anchor="w")
        self.tree.tag_configure("live", foreground=GREEN)
        self.tree.tag_configure("warn", foreground=RED)
        self.tree.tag_configure("done", foreground=GRAY)

        ttk.Label(f, text="事件紀錄", font=FONT_B).pack(anchor="w", pady=(10, 0))
        self.logbox = ScrolledText(f, height=12, font=("Microsoft JhengHei UI", 10), state="disabled",
                                   relief="flat", background="#f6f8fa", wrap="word")
        self.logbox.pack(fill="both", expand=True)
        self.logbox.tag_configure("alert", foreground=RED, font=("Microsoft JhengHei UI", 10, "bold"))
        self.logbox.tag_configure("ok", foreground=GREEN)
        self.logbox.tag_configure("err", foreground=GRAY)

    def _field(self, parent, row, label, key, kind="entry", width=50, values=None, hint=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(4, 10), pady=5)
        if kind == "check":
            v = tk.BooleanVar()
            ttk.Checkbutton(parent, variable=v).grid(row=row, column=1, sticky="w")
        elif kind == "spin":
            v = tk.StringVar()
            ttk.Spinbox(parent, from_=0, to=600, textvariable=v, width=8).grid(row=row, column=1, sticky="w")
        elif kind == "combo":
            v = tk.StringVar()
            ttk.Combobox(parent, values=values, textvariable=v, width=12, state="readonly").grid(row=row, column=1, sticky="w")
        else:
            v = tk.StringVar()
            ttk.Entry(parent, textvariable=v, width=width).grid(row=row, column=1, sticky="we")
        if hint:
            ttk.Label(parent, text=hint, foreground=GRAY).grid(row=row, column=2, sticky="w", padx=8)
        self.vars[key] = (v, kind)

    def _build_settings(self):
        outer = self.tab_set
        canvas = tk.Canvas(outer, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        f = ttk.Frame(canvas)
        f.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=f, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units")
                        if self.nb.select() == str(self.tab_set) else None)

        g1 = ttk.Labelframe(f, text="學管系統", style="Sec.TLabelframe", padding=10)
        g1.pack(fill="x", pady=6, padx=2)
        self._field(g1, 0, "網址", "system.schedule_url", width=60)
        self._field(g1, 1, "看課表選單文字", "system.schedule_menu", width=30, hint="「我的最愛」裡的項目")
        self._field(g1, 2, "督課分校", "system.branches", width=30, hint="多個用逗號分開；空白＝全部")

        g2 = ttk.Labelframe(f, text="Zoom", style="Sec.TLabelframe", padding=10)
        g2.pack(fill="x", pady=6, padx=2)
        self._field(g2, 0, "督課助理名稱", "zoom.display_name", width=20)
        self._field(g2, 1, "主持人就是講師", "zoom.teacher_is_host", "check")
        self._field(g2, 2, "瀏覽器", "browser.channel", "combo", values=["msedge", "chrome"], hint="msedge＝Edge")
        self._field(g2, 3, "找不到講師時改看主持人", "zoom.fallback_to_host", "check", hint="沒勾「主持人就是講師」時才有作用")
        ttk.Label(g2, text="講師名字對照").grid(row=4, column=0, sticky="nw", padx=(4, 10), pady=5)
        tb = tk.Text(g2, width=50, height=5, font=("Microsoft JhengHei UI", 10), relief="solid", borderwidth=1)
        tb.grid(row=4, column=1, sticky="we", pady=5)
        ttk.Label(g2, foreground=GRAY, justify="left", text=(
            "一行一位：看課表名字 = Zoom 名字\n例：胡景文 = 胡景文-老師\n"
            "Zoom 名字有好幾個可用逗號分開\n有填的老師會優先用這裡的名字找")).grid(row=4, column=2, sticky="nw", padx=8, pady=5)
        self.vars["zoom.teacher_name_map"] = (tb, "map")

        g3 = ttk.Labelframe(f, text="提醒時間（分鐘）", style="Sec.TLabelframe", padding=10)
        g3.pack(fill="x", pady=6, padx=2)
        self._field(g3, 0, "開課前幾分鐘進教室", "timing.join_before_minutes", "spin")
        self._field(g3, 1, "上課後前 15 分鐘：靜音／未分享", "timing.start_grace_minutes", "spin", hint="超過就提醒")
        self._field(g3, 2, "其他時間（含休息後）：連續靜音／未分享", "timing.mute_threshold_minutes", "spin", hint="超過就提醒")
        self._field(g3, 3, "再次提醒間隔", "timing.repeat_minutes", "spin")
        self._field(g3, 4, "最多提醒次數", "timing.max_reminders", "spin", hint="次")
        self._field(g3, 5, "開課後幾分鐘檢查老師上線", "timing.absent_alert_minutes", "spin", hint="0＝時間一到就檢查")
        self._field(g3, 6, "每幾秒檢查一次", "timing.check_interval_seconds", "spin", hint="秒")
        self._field(g3, 7, "下課後幾分鐘離開教室", "timing.leave_after_end_minutes", "spin")

        g4 = ttk.Labelframe(f, text="提醒內容", style="Sec.TLabelframe", padding=10)
        g4.pack(fill="x", pady=6, padx=2)
        self._field(g4, 0, "麥克風提醒（私訊老師）", "reminder.message", width=50)
        self._field(g4, 1, "檢查分享畫面", "share_check.enabled", "check")
        self._field(g4, 2, "未分享時也私訊老師", "share_check.message_teacher", "check")
        self._field(g4, 3, "分享畫面提醒內容", "share_check.message", width=50)

        g4b = ttk.Labelframe(f, text="麥克風開著但沒有聲音", style="Sec.TLabelframe", padding=10)
        g4b.pack(fill="x", pady=6, padx=2)
        self._field(g4b, 0, "檢查沒有聲音", "silence_check.enabled", "check")
        self._field(g4b, 1, "連續幾分鐘沒聲音就提醒", "silence_check.silence_minutes", "spin", hint="分鐘（自己決定）")
        self._field(g4b, 2, "再次提醒間隔", "silence_check.silence_repeat_minutes", "spin", hint="分鐘")
        self._field(g4b, 3, "最多提醒次數", "silence_check.silence_max_alerts", "spin", hint="次")
        self._field(g4b, 4, "同時私訊老師", "silence_check.message_teacher", "check", hint="建議確認偵測準確後再開")
        self._field(g4b, 5, "私訊內容", "silence_check.message", width=50)

        g5 = ttk.Labelframe(f, text="通知督課人員", style="Sec.TLabelframe", padding=10)
        g5.pack(fill="x", pady=6, padx=2)
        self._field(g5, 0, "提示音", "notify.sound", "check")
        self._field(g5, 1, "跳出提醒視窗", "notify.popup", "check")
        self._field(g5, 2, "Windows 右下角通知", "notify.toast", "check")

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=10)
        ttk.Button(btns, text="儲存設定", style="Accent.TButton", command=self.save_settings).pack(side="left", padx=2)
        ttk.Button(btns, text="還原為目前設定", command=self.load_into_form).pack(side="left", padx=8)
        self.save_lbl = ttk.Label(btns, text="", foreground=GREEN)
        self.save_lbl.pack(side="left", padx=8)
        self.load_into_form()

    def _build_help(self):
        txt = (
            "【每天使用】\n"
            "1. 第一堂課開始前 20 分鐘以上，按「▶ 開始督課」。\n"
            "2. 督課助手會打開一個瀏覽器。出現學管系統登入畫面時，請在那個瀏覽器登入，登入後會自動繼續。\n"
            "3. 開課前 20 分鐘，督課助手會自動點 ENTER 進入 Zoom 教室，名稱為「督課助理」，不開麥克風和鏡頭。\n"
            "   每一班的 Zoom 開在自己獨立的瀏覽器視窗，同時督 3 班就會看到 3 個 Zoom 視窗，這是正常的。\n"
            "4. 讓這個視窗和所有瀏覽器視窗一直開著（可以縮小），不要點選或關閉 Zoom 視窗；不小心關掉約 20 秒後會自動重進。\n"
            "5. 全部課程結束後，按「■ 停止督課」或直接關閉視窗。\n"
            "• 同一台電腦只開一個督課助手，也不要同時執行「測試多教室.bat」，否則 Zoom 會把其中一個踢出教室。\n\n"
            "【人工指定講師】\n"
            "• 在「督課狀態」的課程上按兩下，從教室名單點選講師（或直接輸入 Zoom 名字），按「確定」。\n"
            "• 老師欄出現 ★ 代表已指定；只對當天有效。適合代課、主持人不是講師、跳出「辨識不出老師」時。\n"
            "• 長期固定的對照，請到「設定」→ Zoom →「講師名字對照」填寫（一行一位：看課表名字 = Zoom 名字）。\n\n"
            "【收到通知時】\n"
            "• 需要登入學管系統：在督課助手開啟的瀏覽器登入\n"
            "• 老師未上線：聯絡老師上線\n"
            "• 辨識不出老師：確認主持人是不是講師；不是的話在課程上按兩下指定講師\n"
            "• 老師麥克風未開（已私訊提醒）：留意老師是否開麥\n"
            "• 私訊失敗、老師仍未開麥：人工提醒老師開麥\n"
            "• 老師麥克風沒有聲音：麥克風開著但一段時間沒聲音，確認老師是否在講課、是否選錯麥克風\n"
            "• 老師未分享畫面：聯絡老師分享畫面\n"
            "• 督課助手一直被踢出教室：關掉多餘的督課助手或測試視窗，再按「停止督課」→「開始督課」\n"
            "• 無法進入教室：確認看課表有 ENTER，或請老師讓督課助理從等候室進入\n\n"
            "【提醒規則】\n"
            "• 怎麼認出講師（依序）：人工指定 → 講師名字對照 → 有勾「主持人就是講師」就看主持人 → 看課表上的老師名字。\n"
            "• 上課後前 15 分鐘，靜音或未分享超過 5 分鐘就提醒；其他時間連續超過 12 分鐘才提醒（避開休息時間）。\n"
            "• 麥克風開著但連續沒有聲音（預設 5 分鐘，可在設定調整）就通知督課人員；可設定是否也私訊老師。\n"
            "• 提醒後仍未改善，每 5 分鐘再提醒，最多 3 次，之後只通知督課人員。\n"
            "• 私訊選不到老師時不會傳給全班，會請你手動提醒。\n"
            "• 時間和提醒內容都可以在「設定」分頁修改。\n\n"
            "【忽略／恢復課程（多台電腦分工督課）】\n"
            "• 在「督課狀態」的課程上按滑鼠右鍵 →「忽略這堂課（今天不督／關閉 Zoom）」。\n"
            "• 如果該堂 Zoom 還開著，會順便幫你關掉；狀態欄會顯示「已忽略」，不會再自動點 ENTER 或重開。\n"
            "• 規則只限當天有效，隔天重新啟動就自動恢復。想改回這台電腦督，按右鍵 →「恢復督課這堂課」。\n\n"
            "【重新整理課表／找不到看課表】\n"
            "• 停在學管首頁找不到看課表時，程式會自動重新嘗試從選單進入看課表。\n"
            "• 也能直接按頂部的「重新整理課表」按鈕，不用停止督課就能立刻重讀課表。\n\n"
            "【暫停提醒（練習／休息時間）】\n"
            "• 老師帶實作練習或休息時，可在課程上按右鍵 →「暫停提醒（練習／休息中）…」，自行輸入要暫停幾分鐘（預設 30 分鐘）。\n"
            "• 暫停期間不會關掉 Zoom，也不會發出無聲、靜音、未分享或未上線提醒；時間到自動恢復。\n\n"
            "【主持人／聯席主持人辨識】\n"
            "• 判讀講師時會優先找主持人（Host），找不到時再找聯席主持人（Co-host），並自動排除「督課助理」自己。\n"
            "• 進入教室後若目前尚無主持人（Host），會自動以看課表的主持人密碼領取主持人權限；若已有主持人則自動略過，不搶老師權限（預設開啟；如需關閉可在 config.yaml 設 zoom.auto_claim_host: false）。\n\n"
            "【檢查更新與回報問題】\n"
            "• 按頂部「檢查更新」，程式會自動比對 GitHub 最新版本；有新版會先備份舊版再自動更新（不會動到設定與紀錄）。\n"
            "• 遇到問題時，按頂部「回報問題」，填寫狀況並可選擇附上截圖，程式會自動帶入今天的錯誤紀錄送出。\n\n"
            "【穩定性與誤報修正】\n"
            "• 學管瀏覽器加入穩定啟動參數，閃退重開或需要重新登入時會跳出提醒並將瀏覽器帶到最前面。\n"
            "• 讀取 Zoom 參與者名單時會自動捲動合併完整名單，且「老師未上線」改為連續 3 次檢查找不到才提醒，減少誤報。\n\n"
            "【遇到問題】\n"
            "可優先按頂部的「回報問題」一鍵送出狀況、截圖與今日紀錄。\n"
            "或按「開啟紀錄資料夾」，把 logs 資料夾裡的檔案交給維護人員。\n"
            "完整說明請看資料夾裡的「督課助手_使用說明書_v1.0.5.pdf」。"
        )
        t = ScrolledText(self.tab_help, wrap="word", relief="flat", font=("Microsoft JhengHei UI", 11),
                         background=self.cget("bg"), height=30)
        t.insert("1.0", txt)
        t.configure(state="disabled")
        t.pack(fill="both", expand=True)

    # 設定
    def _get(self, key):
        a, b = key.split(".")
        return self.cfg.get(a, {}).get(b)

    def load_into_form(self):
        for key, (v, kind) in self.vars.items():
            val = self._get(key)
            if kind == "map":  # 講師名字對照：{看課表名字: Zoom 名字或清單} → 一行一位
                v.delete("1.0", "end")
                lines = []
                for k, z in (val or {}).items() if isinstance(val, dict) else []:
                    z = "、".join(str(x) for x in z) if isinstance(z, list) else str(z or "")
                    lines.append(f"{k} = {z}")
                v.insert("1.0", "\n".join(lines))
            elif key == "system.branches":
                v.set("、".join(val or []))
            elif kind == "check":
                v.set(bool(val))
            else:
                v.set("" if val is None else str(val))
        if hasattr(self, "save_lbl"):
            self.save_lbl.configure(text="")

    def save_settings(self):
        import re
        new = deep_merge(self.cfg, {})
        for key, (v, kind) in self.vars.items():
            a, b = key.split(".")
            if kind == "map":
                val = {}
                for n, ln in enumerate(v.get("1.0", "end").splitlines(), 1):
                    ln = ln.strip()
                    if not ln:
                        continue
                    if "=" not in ln:
                        messagebox.showerror("督課助手", f"講師名字對照第 {n} 行要用「=」分開：\n{ln}")
                        return
                    k, z = (x.strip() for x in ln.split("=", 1))
                    k = re.sub(r"[:#\"]", "", k)
                    zs = [re.sub(r"[#\"]", "", x).strip() for x in re.split(r"[,，、]", z) if x.strip()]
                    if k and zs:
                        val[k] = zs if len(zs) > 1 else zs[0]
                new.setdefault(a, {})[b] = val
                continue
            raw = v.get()
            if key == "system.branches":
                val = [x.strip() for x in re.split(r"[,，、;\s]+", raw) if x.strip()]
            elif kind == "check":
                val = bool(raw)
            elif kind == "spin":
                try:
                    val = int(float(raw))
                except ValueError:
                    messagebox.showerror("督課助手", f"「{key}」要填數字。")
                    return
            else:
                val = raw.strip()
            new.setdefault(a, {})[b] = val
        if not str(new["system"]["schedule_url"]).startswith("http"):
            messagebox.showerror("督課助手", "學管系統網址要以 http 開頭。")
            return
        try:
            (ROOT / "config.yaml").write_text(dump_config(new), encoding="utf-8")
        except Exception as e:
            messagebox.showerror("督課助手", f"無法儲存設定：{e}")
            return
        self.cfg = new
        if duke:
            keep = {k: v for k, v in duke.CFG.items() if str(k).startswith("_")}
            duke.CFG = deep_merge(new, {})
            duke.CFG.update(keep)
        self.save_lbl.configure(text=f"✓ 已儲存（{dt.datetime.now():%H:%M:%S}），立即生效")

    # 動作
    def start(self):
        if not duke:
            messagebox.showerror("督課助手", "督課程式載入失敗，無法開始。")
            return
        if self.worker and self.worker.is_alive():
            return
        duke.CFG.setdefault("_flags", set())
        self.worker = Worker()
        self.worker.start()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.state_lbl.configure(text="● 督課中", fg=GREEN)

    def stop(self):
        if self.worker:
            self.worker.stop.set()
            self.btn_stop.configure(state="disabled")
            self.state_lbl.configure(text="● 停止中…", fg=GRAY)

    def test_alert(self):
        if duke:
            threading.Thread(target=lambda: duke.alert("測試通知", "這是督課助手的測試通知，看到這個視窗代表通知功能正常。"),
                             daemon=True).start()

    def open_logs(self):
        d = ROOT / "logs"
        d.mkdir(exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception:
            messagebox.showinfo("督課助手", str(d))

    def on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("督課助手", "督課進行中，確定要停止督課並關閉嗎？"):
                return
            self.worker.stop.set()
            self.state_lbl.configure(text="● 正在關閉…", fg=GRAY)
            self.update()
            self.worker.join(timeout=15)
        self.destroy()

    # 定時更新畫面
    def append_log(self, tag, line):
        self.logbox.configure(state="normal")
        t = "alert" if "⚠" in line or line.startswith("✗") else ("ok" if line.startswith("✓") else
                                                                    ("err" if tag == "err" else None))
        self.logbox.insert("end", line + "\n", t)
        if int(self.logbox.index("end-1c").split(".")[0]) > 2000:
            self.logbox.delete("1.0", "200.0")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def tick(self):
        try:
            while True:
                tag, line = LOG_Q.get_nowait()
                if tag == "err":
                    crash_log(line)
                    if "Traceback" in line or "Error" in line:
                        self.append_log(tag, line)
                    continue
                self.append_log(tag, line)
        except queue.Empty:
            pass
        if duke:
            st = duke.CFG.get("_status")
            if st:
                self.status_lbl.configure(text=st)
        self.refresh_table()
        if self.worker and not self.worker.is_alive():
            self.btn_start.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.state_lbl.configure(text="● 未啟動", fg=GRAY)
            self.worker = None
        self.after(1000, self.tick)

    def pick_teacher(self, event=None):
        """在課程上按兩下：從教室目前的參與者名單選出講師（也可以自己輸入名字）"""
        import re
        sel = self.tree.selection()
        if not sel or not duke:
            return
        idx = self.tree.index(sel[0])
        if idx >= len(self.row_keys):
            return
        key = self.row_keys[idx]
        s = (self.worker.sessions if self.worker else {}).get(key)
        vals = self.tree.item(sel[0], "values")
        names = []
        for it in list(getattr(s, "last_items", None) or []):
            if duke.ME_RE.search(it["label"] + " " + it["text"]):
                continue  # 督課助理自己不能當講師
            n = duke.zoom_name_of(it)
            if n:
                host = bool(duke.find_host([it]))
                names.append((n, f"{n}　（主持人）" if host else n))
        cur = duke.get_teacher_override(key) or ""

        win = tk.Toplevel(self)
        win.title("指定這堂課的講師")
        win.transient(self)
        win.grab_set()
        tk.Label(win, text=f"{vals[0]} {vals[3]}", font=FONT_B, wraplength=420, justify="left").pack(
            anchor="w", padx=14, pady=(12, 2))
        tk.Label(win, text="看課表上的老師：" + (s.teacher if s else vals[2].lstrip("★ ")), fg=GRAY).pack(anchor="w", padx=14)
        if names:
            tk.Label(win, text="教室裡目前的人（點選講師）：").pack(anchor="w", padx=14, pady=(10, 2))
        else:
            tk.Label(win, text="教室還沒進入或讀不到名單，可以直接輸入講師在 Zoom 裡顯示的名字：",
                     wraplength=420, justify="left").pack(anchor="w", padx=14, pady=(10, 2))
        lb = tk.Listbox(win, height=min(max(len(names), 1), 10), width=50, exportselection=False)
        for _, shown in names:
            lb.insert("end", shown)
        if names:
            lb.pack(padx=14, fill="x")
        var = tk.StringVar(value=cur)

        def on_pick(_e=None):
            if lb.curselection():
                var.set(names[lb.curselection()[0]][0])
        lb.bind("<<ListboxSelect>>", on_pick)
        tk.Label(win, text="講師名字（Zoom 顯示的名字）：").pack(anchor="w", padx=14, pady=(10, 2))
        ttk.Entry(win, textvariable=var, width=46).pack(padx=14, fill="x")
        tk.Label(win, text="指定後只會監看這個人的麥克風與分享畫面，也只會私訊這個人。", fg=GRAY).pack(
            anchor="w", padx=14, pady=(6, 0))

        def save(clear=False):
            name = "" if clear else var.get().strip()
            if s:
                duke.assign_teacher(s, name)
            else:
                duke.set_teacher_override(key, name)
            win.destroy()

        bar = tk.Frame(win)
        bar.pack(fill="x", padx=14, pady=12)
        ttk.Button(bar, text="確定", command=save).pack(side="right")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right", padx=6)
        ttk.Button(bar, text="清除指定（改回自動判斷）", command=lambda: save(True)).pack(side="left")

    def refresh_table(self):
        if not duke:
            return
        sessions = self.worker.sessions if self.worker else {}
        now = duke.now()
        before = dt.timedelta(minutes=duke.T("join_before_minutes", 20))
        rows = []
        self.row_keys = []
        for c in LAST_CLASSES:
            key = f"{c['start']}|{c['teacher']}|{c['title'][:40]}"
            s = sessions.get(key)
            try:
                st_t, en_t = duke.to_dt(c["start"]), duke.to_dt(c["end"])
            except Exception:
                continue
            mic = share = remind = "—"
            tag = ""
            if duke.is_ignored(key):
                state, tag = "已忽略", "done"
            elif s:
                if "done" in s.flags:
                    state, tag = "已下課", "done"
                elif getattr(s, "pause_until", None) and now < s.pause_until:
                    state, tag = f"暫停提醒至 {s.pause_until:%H:%M}", "done"
                elif s.page and not s.joined_at:
                    state = "進入教室中"
                elif s.joined_at:
                    state, tag = "督課中", "live"
                else:
                    state = "—"
                mic = getattr(s, "last_state", None) or "—"
                sh = getattr(s, "last_share", None)
                share = "分享中" if sh is True else ("未分享" if sh is False else "—")
                if getattr(s, "absent_alerts", 0):
                    state, tag = "老師未上線", "warn"
                r1, r2 = getattr(s, "reminders", 0), getattr(s, "share_alerts", 0)
                remind = f"麥克風 {r1}／分享 {r2}"
                if s.joined_at and (mic == "靜音" and r1 or share == "未分享" and r2):
                    tag = "warn"
            elif now >= en_t:
                state, tag = "已結束", "done"
            elif now < st_t - before:
                state = f"等待（{(st_t - before):%H:%M} 進教室）"
            else:
                state = "等待 ENTER"
            ov = duke.get_teacher_override(key)
            rows.append((c["start"], c["end"], f"★ {ov}" if ov else c["teacher"], c["title"], state, mic, share, remind, tag))
            self.row_keys.append(key)
        cur = self.tree.get_children()
        for i, r in enumerate(rows):
            vals, tag = r[:8], (r[8],) if r[8] else ()
            if i < len(cur):
                self.tree.item(cur[i], values=vals, tags=tag)
            else:
                self.tree.insert("", "end", values=vals, tags=tag)
        for extra in cur[len(rows):]:
            self.tree.delete(extra)


    def check_update(self, silent=False):
        import json, urllib.request, shutil
        base = f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}"
        ts = int(time.time())
        try:
            req = urllib.request.Request(f"{base}/version.json?t={ts}", headers={"User-Agent": "duke-helper"})
            with urllib.request.urlopen(req, timeout=10) as r:
                info = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if not silent:
                messagebox.showerror("檢查更新", f"無法連線到更新伺服器，請確認網路或 GitHub 尚未上傳檔案。\n\n{e}")
            return
        remote_v = str(info.get("version", "")).strip()
        if not remote_v:
            if not silent:
                messagebox.showerror("檢查更新", "遠端 version.json 格式有誤。")
            return

        def _ver(v):
            try:
                return tuple(int(x) for x in v.split("."))
            except Exception:
                return (0,)

        if _ver(remote_v) <= _ver(VERSION):
            if not silent:
                messagebox.showinfo("檢查更新", f"目前已經是最新版本（v{VERSION}）。")
            return
        if silent:
            self.after(0, lambda: self._prompt_update(base, ts, remote_v, info))
        else:
            self._prompt_update(base, ts, remote_v, info)

    def _prompt_update(self, base, ts, remote_v, info):
        import urllib.request, shutil
        notes = str(info.get("notes", "")).strip()
        msg = f"發現新版本：v{remote_v}（目前為 v{VERSION}）"
        if notes:
            msg += f"\n\n更新內容：\n{notes}"
        msg += "\n\n是否立即下載並更新？（會先自動備份舊版程式，不會動到你的設定與紀錄）"
        if not messagebox.askyesno("發現新版本", msg):
            return
        files = info.get("files") or ["app/duke.py", "app/duke_gui.pyw"]
        try:
            bak = ROOT / f"app_backup_{time.strftime('%Y%m%d_%H%M%S')}"
            shutil.copytree(APP_DIR, bak, dirs_exist_ok=True)
            tmp_files = []
            for rel in files:
                rel_norm = rel.replace("\\", "/").lstrip("/")
                if not rel_norm.startswith("app/"):
                    continue
                req_f = urllib.request.Request(f"{base}/{rel_norm}?t={ts}", headers={"User-Agent": "duke-helper"})
                with urllib.request.urlopen(req_f, timeout=20) as rf:
                    data = rf.read()
                if len(data) < 200:
                    raise RuntimeError(f"{rel_norm} 下載內容異常（過小）")
                tmp_files.append((ROOT / rel_norm, data))
            for dst, data in tmp_files:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
            messagebox.showinfo("更新完成", f"已成功更新至 v{remote_v}！\n舊版已備份至：\n{bak.name}\n\n請關閉並重新開啟「督課助手」以套用新版本。")
        except Exception as e:
            messagebox.showerror("更新失敗", f"下載或覆蓋檔案時發生錯誤（原本的程式未被損壞）：\n\n{e}")

    def open_report_dialog(self):
        import base64, json, urllib.request
        from tkinter import filedialog
        win = tk.Toplevel(self)
        win.title("回報問題")
        win.geometry("500x430")
        win.transient(self)
        win.grab_set()

        tk.Label(win, text="回報人／分校（選填）：").pack(anchor="w", padx=14, pady=(12, 2))
        var_who = tk.StringVar()
        ttk.Entry(win, textvariable=var_who, width=48).pack(padx=14, fill="x")

        tk.Label(win, text="遇到什麼問題？").pack(anchor="w", padx=14, pady=(10, 2))
        txt_msg = ScrolledText(win, height=7, font=("Microsoft JhengHei UI", 10), wrap="word")
        txt_msg.pack(padx=14, fill="both", expand=True)

        var_img = tk.StringVar()
        row_img = tk.Frame(win)
        row_img.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(row_img, text="附圖（選填）：").pack(side="left")
        ttk.Entry(row_img, textvariable=var_img, width=32).pack(side="left", padx=4, fill="x", expand=True)

        def pick_img():
            p = filedialog.askopenfilename(
                parent=win,
                title="選擇截圖檔案",
                filetypes=[("圖片檔", "*.png;*.jpg;*.jpeg"), ("所有檔案", "*.*")],
            )
            if p:
                var_img.set(p)

        ttk.Button(row_img, text="選擇圖片", command=pick_img).pack(side="left")

        var_logs = tk.BooleanVar(value=True)
        ttk.Checkbutton(win, text="自動附上今天的錯誤紀錄（幫助排查原因）", variable=var_logs).pack(anchor="w", padx=14, pady=(4, 8))

        def send():
            msg = txt_msg.get("1.0", "end").strip()
            if not msg:
                messagebox.showwarning("回報問題", "請簡單填寫遇到的問題。", parent=win)
                return
            report_url = ((self.cfg.get("report") or {}).get("url") or "").strip() if hasattr(self, "cfg") and isinstance(self.cfg, dict) else ""
            if not report_url:
                try:
                    raw = duke.load_config() if duke else {}
                    report_url = ((raw.get("report") or {}).get("url") or "").strip()
                except Exception:
                    report_url = ""
            if not report_url:
                report_url = REPORT_URL
            if not report_url:
                messagebox.showinfo("尚未設定回報網址", "目前還沒設定 Google Drive 回報網址（config.yaml 的 report.url）。\n請先聯絡 Janet 取得設定。", parent=win)
                return
            payload = {
                "reporter": var_who.get().strip(),
                "version": VERSION,
                "message": msg,
            }
            img_path = var_img.get().strip()
            if img_path and Path(img_path).exists():
                payload["screenshot_name"] = Path(img_path).name
                payload["screenshot_b64"] = base64.b64encode(Path(img_path).read_bytes()).decode("ascii")
            if var_logs.get():
                err_f = ROOT / "logs" / "error.log"
                if err_f.exists():
                    try:
                        lines = err_f.read_text(encoding="utf-8", errors="ignore").splitlines()
                        payload["error_log"] = "\n".join(lines[-200:])
                    except Exception:
                        pass
                csv_f = ROOT / "logs" / f"督課紀錄_{time.strftime('%Y%m%d')}.csv"
                if csv_f.exists():
                    try:
                        payload["csv_log"] = csv_f.read_text(encoding="utf-8-sig", errors="ignore")
                    except Exception:
                        pass
            try:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(report_url, data=body, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=20) as r:
                    res = json.loads(r.read().decode("utf-8"))
                if res.get("ok"):
                    messagebox.showinfo("回報成功", "問題已成功送到 Google Drive，感謝你的回報！", parent=win)
                    win.destroy()
                else:
                    messagebox.showerror("回報失敗", f"伺服器回傳錯誤：{res.get('error')}", parent=win)
            except Exception as e:
                messagebox.showerror("回報失敗", f"送出時發生錯誤，請檢查網路連線：\n\n{e}", parent=win)

        bar = tk.Frame(win)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(bar, text="送出回報", style="Accent.TButton", command=send).pack(side="right")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right", padx=6)

    def force_refresh_schedule(self):
        if self.worker and self.worker.is_alive():
            self.worker.force_refresh = True
            print(f"[{duke.now():%H:%M:%S}] 已要求立即重新整理課表…", flush=True)
        else:
            messagebox.showinfo("督課助手", "目前尚未開始督課，請先按「▶ 開始督課」。")

    def show_row_menu(self, event):
        if not duke:
            return
        item = self.tree.identify_row(event.y)
        if not item:
            return
        self.tree.selection_set(item)
        idx = self.tree.index(item)
        if idx >= len(self.row_keys):
            return
        key = self.row_keys[idx]
        ignored = duke.is_ignored(key)
        menu = tk.Menu(self, tearoff=0)
        if ignored:
            menu.add_command(label="恢復督課這堂課", command=lambda: self._toggle_ignore(key, False))
        else:
            menu.add_command(label="忽略這堂課（今天不督／關閉 Zoom）", command=lambda: self._toggle_ignore(key, True))
        sessions = self.worker.sessions if self.worker else None
        s = sessions.get(key) if sessions else None
        if s:
            paused = getattr(s, "pause_until", None) and duke.now() < s.pause_until
            if paused:
                menu.add_command(label="取消暫停提醒（立即恢復監控）", command=lambda: self._set_pause(s, 0))
            else:
                menu.add_command(label="暫停提醒（練習／休息中）…", command=lambda: self._ask_pause(s))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _ask_pause(self, s):
        from tkinter import simpledialog
        mins = simpledialog.askinteger(
            "暫停提醒",
            "請輸入要暫停提醒幾分鐘（例如 15、30、45）：",
            initialvalue=30,
            minvalue=1,
            maxvalue=240,
            parent=self,
        )
        if mins:
            self._set_pause(s, mins)

    def _set_pause(self, s, minutes):
        import datetime as _dt
        if minutes > 0:
            s.pause_until = duke.now() + _dt.timedelta(minutes=minutes)
            print(f"[{duke.now():%H:%M:%S}] 已暫停提醒 {minutes} 分鐘（至 {s.pause_until:%H:%M}）｜{s.label}", flush=True)
        else:
            s.pause_until = None
            print(f"[{duke.now():%H:%M:%S}] 已取消暫停提醒，恢復監控｜{s.label}", flush=True)
        self.refresh_table()

    def _toggle_ignore(self, key, ignore):
        sessions = self.worker.sessions if self.worker else None
        duke.set_ignored(key, ignore=ignore, sessions=sessions)
        action = "已忽略（今天不督）" if ignore else "已恢復督課"
        print(f"[{duke.now():%H:%M:%S}] 課程 {action}｜{key}", flush=True)
        if not ignore and self.worker and self.worker.is_alive():
            self.worker.force_refresh = True
        self.refresh_table()


def single_instance():
    if os.name != "nt":
        return True
    try:
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "Lccnet.DukeAssistant.SingleInstance")
        return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def main():
    if not single_instance():
        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo("督課助手", "督課助手已經開啟了，請在工作列找到它的視窗。")
        return
    try:
        App().mainloop()
    except Exception:
        crash_log(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
