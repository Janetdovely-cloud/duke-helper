# -*- coding: utf-8 -*-
"""
Zoom 自動督課助手
- 定時讀取學管系統「線上真人看課表」
- 開課前 20 分鐘出現 ENTER 後，自動取得 Zoom 連結，以 Zoom「網頁版」進入教室
  （網頁版可以同時開好幾個分頁，多堂課一起督）
- 每隔幾十秒檢查老師麥克風是否開啟，靜音太久就私訊提醒老師並通知督課人員

指令：
  python duke.py login                       第一次使用：手動登入學管系統，之後沿用登入狀態
  python duke.py run                         開始自動督課（整晚掛著即可）
  python duke.py inspect                     檢查看課表是否讀得到、ENTER 是否找得到
  python duke.py test-zoom "<Zoom連結>" [老師名] [--chat]
                                             用測試會議確認麥克風偵測與私訊是否正常
"""
import csv
import ctypes
import datetime as dt
import re
import sys
import subprocess
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
import os as _os  # noqa: E402
if _os.environ.get("DUKE_HOME"):  # 用 bat 從命令列執行時，設定檔與 logs 在上一層的根資料夾
    BASE = Path(_os.environ["DUKE_HOME"]).resolve()
elif not (BASE / "config.yaml").exists() and (BASE.parent / "config.yaml").exists():
    BASE = BASE.parent  # 沒設定 DUKE_HOME 也能找到根資料夾的設定檔
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def ensure_packages():
    """缺少需要的元件時自動安裝（裝在執行這支程式的同一個 Python 裡）"""
    def missing(mods):
        out = []
        for mod, pkg in mods:
            try:
                __import__(mod)
            except ImportError:
                out.append(pkg)
        return out

    need = missing([("playwright", "playwright")])
    if not need:
        return
    print("第一次執行：正在自動安裝需要的元件（" + "、".join(need) + "），請稍候幾分鐘…\n", flush=True)
    py = sys.executable
    subprocess.call([py, "-m", "ensurepip", "--upgrade"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.call([py, "-m", "pip", "install", "--upgrade", "pip"])
    code = subprocess.call([py, "-m", "pip", "install", *need])
    subprocess.call([py, "-m", "pip", "install", "win11toast"])  # Windows 通知，裝不起來也不影響督課
    if "playwright" in need:
        subprocess.call([py, "-m", "playwright", "install", "chromium"])
    import importlib
    importlib.invalidate_caches()
    still = missing([("playwright", "playwright")])
    if code != 0 or still:
        print("\n✗ 元件安裝失敗：" + "、".join(still or need))
        print("  常見原因：電腦沒有網路、公司網路擋住下載，或沒有安裝權限。")
        if sys.version_info >= (3, 14):
            print(f"  另外，這台電腦的 Python 是 {sys.version_info.major}.{sys.version_info.minor} 版，可能太新。")
            print("  可以改裝 Python 3.13：https://www.python.org/downloads/windows/ 選 3.13 的 Windows installer (64-bit)。")
        print("  請把這個視窗截圖交給維護人員。")
        try:
            input("按 Enter 關閉…")
        except Exception:
            pass
        sys.exit(1)
    print("\n✓ 元件安裝完成，繼續執行。\n", flush=True)


ensure_packages()

from playwright.sync_api import sync_playwright  # noqa: E402

import json  # noqa: E402
import shutil  # noqa: E402

CFG = {}
PW = None          # playwright 實例（每間教室各開一個獨立瀏覽器視窗用）
ROOM_SLOTS = {}    # 教室視窗編號 -> 課程 key
MISSED = set()
ENTER_TRIES = {}  # 每堂課點 ENTER 但抓不到連結的次數  # 上課時間到仍進不了教室、已通知過的課程

ON, MUTED, UNKNOWN = "已開麥", "靜音", "無法判斷"


# ───────────────────────── 共用工具 ─────────────────────────
def load_config():
    with open(BASE / "config.yaml", encoding="utf-8-sig") as f:
        return parse_config(f.read())


def _strip_comment(line):
    out, q = [], None
    for ch in line:
        if q:
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).rstrip()


def _scalar(v):
    v = v.strip()
    if v == "":
        return None
    if v[0] in "\"'" and v[-1] == v[0] and len(v) >= 2:
        return v[1:-1]
    if v.startswith("[") and v.endswith("]"):
        inner, items, cur, q = v[1:-1], [], "", None
        for ch in inner:
            if q:
                cur += ch
                if ch == q:
                    q = None
            elif ch in "\"'":
                q = ch
                cur += ch
            elif ch == ",":
                items.append(cur)
                cur = ""
            else:
                cur += ch
        if cur.strip():
            items.append(cur)
        return [_scalar(x) for x in items if x.strip()]
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "none", "~"):
        return None
    for conv in (int, float):
        try:
            return conv(v)
        except ValueError:
            pass
    return v


def parse_config(text):
    """讀取 config.yaml（簡易版 YAML：縮排的設定、文字、數字、true/false、[清單]），不需要額外安裝元件"""
    root = {}
    stack = [(-1, root)]
    for n, raw in enumerate(text.replace("\t", "  ").splitlines(), 1):
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if ":" not in body:
            raise ValueError(f"config.yaml 第 {n} 行格式不對（缺少冒號）：{raw.strip()}")
        key, val = body.split(":", 1)
        key = _scalar(key)
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if val.strip() == "":
            parent[key] = {}
            stack.append((indent, parent[key]))
        else:
            parent[key] = _scalar(val)
    return root


def T(key, default):
    return (CFG.get("timing") or {}).get(key, default)


def now():
    return dt.datetime.now()


def log(event, sess=None, detail=""):
    d = BASE / "logs"
    d.mkdir(exist_ok=True)
    f = d / f"督課紀錄_{now():%Y%m%d}.csv"
    new = not f.exists()
    with open(f, "a", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["時間", "事件", "開始時間", "老師", "班級", "說明"])
        w.writerow([f"{now():%H:%M:%S}", event,
                    sess.start_str if sess else "", sess.teacher if sess else "",
                    sess.title[:60] if sess else "", detail])
    tag = f"｜{sess.label}" if sess else ""
    print(f"[{now():%H:%M:%S}] {event}{tag} {detail}", flush=True)


_TOAST_ERR = []


def _popup(title, body):
    """跳出一個置頂的提醒視窗（不會卡住督課程式）"""
    import threading

    def show():
        try:
            # 0x30 警告圖示、0x40000 置頂、0x1000 系統層級
            ctypes.windll.user32.MessageBoxW(None, body, "督課助手：" + title, 0x30 | 0x40000 | 0x1000)
        except Exception:
            pass
    threading.Thread(target=show, daemon=True).start()


def alert(title, body):
    """通知督課人員：提示音 + 置頂提醒視窗 + Windows 通知 + 黑色視窗訊息"""
    nc = CFG.get("notify") or {}
    print(f"\n  ⚠ [{now():%H:%M:%S}] {title}：{body}\n", flush=True)
    if nc.get("sound", True):
        try:
            import winsound
            for _ in range(3):
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                time.sleep(0.35)
        except Exception:
            pass
    if nc.get("popup", True):
        _popup(title, body)
    if nc.get("toast", True):
        try:
            from win11toast import notify
            notify("督課助手：" + title, body)
        except Exception as e:
            if not _TOAST_ERR:
                _TOAST_ERR.append(e)
                print(f"  （Windows 右下角通知無法顯示：{e}；已改用提醒視窗）", flush=True)


def keep_awake():
    """防止電腦在督課期間休眠"""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
    except Exception:
        pass


def handle_dialogs(ctx):
    """網頁跳出的確認視窗（alert / confirm）一律自動按「確定」。
    沒有處理的話，網頁會卡在看不到的對話框，整個畫面像當機一樣"""
    def on_dialog(d):
        try:
            print(f"[{now():%H:%M:%S}] 網頁訊息：{d.message[:80]}（已自動按確定）", flush=True)
            d.accept()
        except Exception:
            pass

    def watch(pg):
        pg.on("dialog", on_dialog)

    for pg in ctx.pages:
        watch(pg)
    ctx.on("page", watch)
    return ctx


def wait_input(ctx, prompt):
    """等使用者在黑色視窗輸入，同時讓瀏覽器保持正常運作（不會卡住）"""
    import threading
    box = {}
    def ask():
        try:
            box["v"] = input(prompt)
        except Exception:
            box["v"] = ""

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    while t.is_alive():
        pgs = [pg for pg in ctx.pages if not pg.is_closed()]
        if pgs:
            try:
                pgs[0].wait_for_timeout(300)
                continue
            except Exception:
                pass
        time.sleep(0.3)
    return box.get("v", "")


def open_browser(p, profile_dir=None, offset=0):
    args = ["--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-session-crashed-bubble",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,TranslateUI,CalculateNativeWinOcclusion"]
    if offset:
        args.append(f"--window-position={40 * offset},{40 * offset}")
    kw = dict(user_data_dir=str(profile_dir or (BASE / "browser_profile")), headless=False,
              chromium_sandbox=(sys.platform == "win32"),
              locale="en-US", args=args, no_viewport=True)
    channel = (CFG.get("browser") or {}).get("channel", "msedge")
    try:
        return handle_dialogs(p.chromium.launch_persistent_context(channel=channel, **kw))
    except Exception as e:
        print(f"無法用 {channel} 開啟，改用內建 Chromium（{e}）")
        return handle_dialogs(p.chromium.launch_persistent_context(**kw))


def frames(page):
    try:
        return list(page.frames)
    except Exception:
        return []


def click_button(page, patterns):
    """在所有 frame 裡找名稱符合的按鈕並點擊，成功回傳 True"""
    for fr in frames(page):
        for pat in patterns:
            try:
                loc = fr.get_by_role("button", name=re.compile(pat, re.I))
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=3000)
                        return True
            except Exception:
                continue
    return False


def click_button_if_text(page, text, patterns):
    """畫面上出現某段文字（例如對話框訊息）時，才去按指定的按鈕；有按到回傳 True"""
    try:
        if not any(fr.get_by_text(text, exact=False).count() for fr in frames(page)):
            return False
    except Exception:
        return False
    return click_button(page, patterns)


def wake_toolbar(page):
    """Zoom 網頁版的工具列一段時間沒動會隱藏，移一下滑鼠把它叫出來"""
    try:
        page.mouse.move(400, 300)
        page.mouse.move(420, 600)
    except Exception:
        pass


# ───────────────────────── 教室視窗（每堂課獨立一個瀏覽器） ─────────────────────────
# 為什麼要分開：Zoom 網頁版用瀏覽器裡的資料辨識「同一個裝置」，同一個瀏覽器開第二間教室，
# 會把第一間踢出去（"You have joined this meeting on another platform"）；
# 另外同一視窗的分頁一旦在背景，Zoom 畫面不更新，讀不到名單、聊天也點不到。
# 所以每間教室用自己的瀏覽器視窗＋自己的暫存資料夾。
def open_room(sess):
    """為這堂課開一個獨立的瀏覽器視窗，回傳 (context, page)"""
    slot = next(i for i in range(1, 60) if i not in ROOM_SLOTS)
    ROOM_SLOTS[slot] = sess.key
    sess.slot = slot
    d = BASE / "browser_profile_zoom" / f"room{slot}"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    try:
        c = open_browser(PW, profile_dir=d, offset=slot)
    except Exception:
        ROOM_SLOTS.pop(slot, None)
        sess.slot = None
        raise
    pg = c.pages[0] if c.pages else c.new_page()
    return c, pg


def close_room(sess):
    """關掉這堂課的瀏覽器視窗並釋放編號"""
    c, sess.ctx = getattr(sess, "ctx", None), None
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
    slot = getattr(sess, "slot", None)
    if slot is not None:
        ROOM_SLOTS.pop(slot, None)
        sess.slot = None
    sess.page = None


def _link_file():
    return BASE / "logs" / f"meetings_{now():%Y%m%d}.json"


def load_link(key):
    try:
        v = json.loads(_link_file().read_text(encoding="utf-8")).get(key)
        return (v[0], v[1]) if v else None
    except Exception:
        return None


def save_link(key, z):
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        f = _link_file()
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if z:
            data[key] = [z[0], z[1]]
        else:
            data.pop(key, None)
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# ───────────────────────── 看課表 ─────────────────────────
JS_PARSE = r"""() => {
  const tables = [...document.querySelectorAll('table')]
    .filter(t => t.innerText.includes('開始時間') && t.innerText.includes('結束時間'));
  if (!tables.length) return null;
  tables.sort((a, b) => a.innerText.length - b.innerText.length);
  const t = tables[0];
  const rows = [...t.rows];
  const hi = rows.findIndex(r => r.innerText.includes('開始時間'));
  if (hi < 0) return null;
  const headers = [...rows[hi].cells].map(c => c.innerText.trim());
  const out = [];
  rows.slice(hi + 1).forEach((r, k) => {
    r.setAttribute('data-duke-row', String(k));
    out.push({idx: k, cells: [...r.cells].map(c => c.innerText.trim()), html: r.outerHTML});
  });
  return {headers, rows: out};
}"""

JS_MARK_ENTER = r"""r => {
  const els = [...r.querySelectorAll('a,button,input,img,[onclick]')];
  const e = els.find(x => /enter/i.test(
     (x.innerText||'')+' '+(x.value||'')+' '+(x.alt||'')+' '+(x.title||'')+' '+(x.getAttribute('src')||'')));
  if (!e) return false;
  e.setAttribute('data-duke-enter', '1');
  return true;
}"""

ZOOM_URL_RE = re.compile(r"(?:https?://[\w.-]*zoom\.us/[^\s'\"<>]+|zoommtg://[^\s'\"<>]+)", re.I)


def parse_zoom(url):
    """從 Zoom 連結取出 (會議ID, 密碼)"""
    if not url:
        return None
    url = url.replace("&amp;", "&")
    m = re.search(r"(?:/j/|/s/|/w/|/wc/join/|/wc/|confno=)(\d{9,12})", url)
    if not m:
        return None
    pm = re.search(r"pwd=([^&\s'\"<>]+)", url)
    return m.group(1), (pm.group(1) if pm else "")


JS_MARK_MENU = r"""(kw) => {
  document.querySelectorAll('[data-duke-menu],[data-duke-go]').forEach(e => {
    e.removeAttribute('data-duke-menu'); e.removeAttribute('data-duke-go'); });
  for (const s of document.querySelectorAll('select')) {
    const i = [...s.options].findIndex(o => o.text.includes(kw));
    if (i < 0) continue;
    s.setAttribute('data-duke-menu', '1');
    // 選單後面的 GO 按鈕（略過文字輸入框）
    const all = [...document.querySelectorAll('body *')];
    const at = all.indexOf(s);
    for (const e of all.slice(at + 1, at + 25)) {
      if (e.tagName === 'SELECT') break;
      const clickable = e.matches('img, input[type=image], input[type=button], input[type=submit], button, a');
      if (clickable && e.offsetWidth > 0) { e.setAttribute('data-duke-go', '1'); break; }
    }
    return i;
  }
  return -1;
}"""


def parse_page(page):
    for fr in frames(page):
        try:
            res = fr.evaluate(JS_PARSE)
        except Exception:
            continue
        if res:
            return fr, res
    return None, None


def open_schedule_via_menu(page):
    """看課表沒有自己的網址時：從「我的最愛」選「線上真人看課」再按 GO"""
    kw = (CFG.get("system") or {}).get("schedule_menu", "線上真人看課")
    ctx = page.context
    for fr in frames(page):
        try:
            idx = fr.evaluate(JS_MARK_MENU, kw)
        except Exception:
            continue
        if idx is None or idx < 0:
            continue
        before = set(ctx.pages)
        try:
            fr.locator("select[data-duke-menu='1']").first.select_option(index=idx)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        if parse_page(page)[1]:
            return True
        try:
            go = fr.locator("[data-duke-go='1']")
            if go.count():
                go.first.click(timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        # 若看課表開在新分頁，把它移到督課助手的頁面
        for np in [x for x in ctx.pages if x not in before]:
            try:
                np.wait_for_load_state("domcontentloaded", timeout=15000)
                if parse_page(np)[1]:
                    page.goto(np.url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(2000)
                np.close()
            except Exception:
                pass
        return bool(parse_page(page)[1])
    return False


def read_schedule(page):
    url = (CFG.get("system") or {}).get("schedule_url", "")
    direct = CFG.get("_direct_url")
    page.goto(direct or url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    fr, res = parse_page(page)
    if res:
        return fr, res
    if on_login_page(page):
        return None, None
    if direct:  # 記住的網址失效了，改回從選單進入
        CFG.pop("_direct_url", None)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
    home = page.url
    if open_schedule_via_menu(page):
        if page.url.split("#")[0].lower() != home.split("#")[0].lower():
            CFG["_direct_url"] = page.url  # 看課表有自己的網址，下次直接開
        return parse_page(page)
    # 找不到看課表時，自動重新導回首頁再試一次選單
    if url:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
            fr, res = parse_page(page)
            if res:
                return fr, res
            if open_schedule_via_menu(page):
                if page.url.split("#")[0].lower() != home.split("#")[0].lower():
                    CFG["_direct_url"] = page.url
                return parse_page(page)
        except Exception:
            pass
    return None, None


def rows_to_classes(res, use_branch=True):
    h = res["headers"]

    def col(name):
        return next((i for i, x in enumerate(h) if name in x), None)

    ci = {k: col(k) for k in ["開始時間", "結束時間", "老師", "班級名稱", "開課分校", "類型"]}
    out = []
    for r in res["rows"]:
        c = r["cells"]

        def get(k):
            i = ci[k]
            return c[i] if i is not None and i < len(c) else ""

        s, e = get("開始時間"), get("結束時間")
        if not re.match(r"^\d{1,2}:\d{2}$", s) or not re.match(r"^\d{1,2}:\d{2}$", e):
            continue
        plain = re.sub(r"<[^>]+>|&nbsp;", " ", r["html"] + " " + " ".join(c))
        hk_m = re.search(r"主持人密碼\D{0,10}(\d{4,10})", plain)
        out.append(dict(idx=r["idx"], start=s, end=e, teacher=get("老師"),
                        title=get("班級名稱"), branch=get("開課分校"), html=r["html"],
                        host_key=hk_m.group(1) if hk_m else ""))
    branches = (CFG.get("system") or {}).get("branches") or []
    if branches and use_branch:
        out = [x for x in out if any(b in x["branch"] for b in branches)]
    return out


def to_dt(hhmm, base=None):
    base = base or now()
    hh, mm = map(int, hhmm.split(":"))
    return base.replace(hour=hh, minute=mm, second=0, microsecond=0)


JS_HOOK_OPEN = r"""() => {
  window.__dukeUrls = [];
  if (!window.__dukeHooked) {
    window.__dukeHooked = true;
    const o = window.open;
    window.open = function (u, ...a) { try { window.__dukeUrls.push(String(u)); } catch (e) {} return o.call(this, u, ...a); };
  }
}"""

NO_LINK = "NO_LINK"


def zoom_join_url(mid, pwd):
    return f"https://zoom.us/wc/join/{mid}" + (f"?pwd={pwd}" if pwd else "")


def get_zoom_link(ctx, fr, row_idx, captured):
    """找到該列的 ENTER；若連結直接寫在網頁上就直接讀，否則點下去攔截 Zoom 連結。
    回傳 (會議ID, 密碼)；ENTER 還沒出現回傳 None；點了 ENTER 卻抓不到連結回傳 NO_LINK"""
    row = fr.locator(f"[data-duke-row='{row_idx}']")
    try:
        html = row.inner_html()
    except Exception:
        return None
    if not re.search("enter", html, re.I):
        return None  # ENTER 還沒出現
    for m in ZOOM_URL_RE.finditer(html):
        z = parse_zoom(m.group(0))
        if z:
            return z
    if not row.evaluate(JS_MARK_ENTER):
        return None
    seen = []
    others = [pg for pg in ctx.pages if pg != fr.page]  # 已在督課的 Zoom 分頁，不能算進來

    def on_request(req):
        try:
            if req.frame.page in others:
                return
        except Exception:
            pass
        seen.append(req.url)

    def on_page(pg):
        seen.append("新視窗：" + pg.url)

    captured.clear()
    before = set(ctx.pages)
    ctx.on("request", on_request)
    ctx.on("page", on_page)
    for f in frames(fr.page):
        try:
            f.evaluate(JS_HOOK_OPEN)
        except Exception:
            pass
    print(f"[{now():%H:%M:%S}] 點擊 ENTER…", flush=True)
    try:
        row.locator("[data-duke-enter='1']").first.click(timeout=5000)
    except Exception as e:
        print(f"點 ENTER 失敗：{e}")
    deadline = time.time() + 20
    found = None
    opened = []
    while time.time() < deadline and not found:
        for f in frames(fr.page):
            try:
                opened = f.evaluate("() => window.__dukeUrls || []") or opened
            except Exception:
                pass
        new_pages = [pg for pg in ctx.pages if pg not in before]
        cands = list(captured) + list(seen) + list(opened) + [pg.url for pg in new_pages]
        for pg in new_pages:
            for f in frames(pg):
                try:
                    cands += ZOOM_URL_RE.findall(f.content())
                except Exception:
                    pass
        for u in cands:
            found = found or parse_zoom(u)
        if not found:
            fr.page.wait_for_timeout(700)
    try:
        ctx.remove_listener("request", on_request)
        ctx.remove_listener("page", on_page)
    except Exception:
        pass
    # 除錯紀錄：點 ENTER 之後發生了什麼
    try:
        d = BASE / "logs"
        d.mkdir(exist_ok=True)
        (d / f"enter_debug_{now():%Y%m%d_%H%M%S}.txt").write_text(
            "【ENTER 那一列的原始碼】\n" + html +
            "\n\n【點擊後的網址】\n" + "\n".join(dict.fromkeys(seen + opened + captured)) +
            "\n\n【目前所有分頁】\n" + "\n".join(pg.url for pg in ctx.pages) +
            f"\n\n【結果】{'抓到會議 ' + found[0] if found else '沒有抓到 Zoom 連結'}\n",
            encoding="utf-8")
    except Exception:
        pass
    for pg in ctx.pages:  # 關掉點 ENTER 時跳出來的中繼頁面
        if pg not in before:
            try:
                pg.close()
            except Exception:
                pass
    return found or NO_LINK


# ───────────────────────── Zoom 網頁版 ─────────────────────────
JS_JOIN_FORM = r"""(args) => {
  const [name, pwd] = args;
  const vis = e => e && e.offsetWidth > 0 && e.offsetHeight > 0 && !e.disabled;
  const setVal = (el, v) => {               // 讓 Zoom 的網頁程式（React）也收到輸入
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, v); else el.value = v;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const labelOf = el => {
    let t = (el.getAttribute('aria-label') || '') + ' ' + (el.placeholder || '') + ' ' + (el.id || '') + ' ' + (el.name || '');
    if (el.id) { const l = document.querySelector(`label[for="${el.id}"]`); if (l) t += ' ' + l.innerText; }
    const p = el.closest('div'); if (p && p.parentElement) t += ' ' + (p.parentElement.innerText || '').slice(0, 60);
    return t.toLowerCase();
  };
  const inputs = [...document.querySelectorAll('input')].filter(e =>
    vis(e) && ['text', 'password', ''].includes((e.type || '').toLowerCase()));
  let filled = [];
  for (const el of inputs) {
    const lab = labelOf(el);
    const isPwd = el.type === 'password' || /passcode|password|密碼/.test(lab);
    if (isPwd) { if (pwd && !el.value) { setVal(el, pwd); filled.push('pwd'); } continue; }
    if (/name|名字|姓名/.test(lab) || inputs.length === 1) {
      if (!el.value) { setVal(el, name); filled.push('name'); }
    }
  }
  return {filled, inputs: inputs.length};
}"""


JS_MEETING_STATE = r"""() => {
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0 && getComputedStyle(e).visibility !== 'hidden';
  const els = [...document.querySelectorAll('button, [role=button], a')];
  const txt = e => ((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')).trim().toLowerCase();
  // 看得見的加入表單（Join 按鈕或填名字欄）→ 還沒進會議
  const joinBtn = els.some(e => vis(e) && /^(join|join meeting|加入|加入會議)$/.test((e.innerText || '').trim().toLowerCase()));
  const nameBox = [...document.querySelectorAll('input[type=text], input:not([type])')].some(e => vis(e) && !e.value
                   && /name|名字|姓名/i.test((e.getAttribute('aria-label') || '') + (e.placeholder || '') + (e.id || '')));
  if (joinBtn || nameBox) return 'join';
  if (/waiting room|host will let you in|meeting host will admit|等候室|主持人.{0,8}(讓|允許)您/i.test(document.body ? document.body.innerText : '')) return 'join';
  // 會議中才有的東西：離開、參與者、邀請、靜音按鈕，或參與者名單
  const meet = els.some(e => /leave|participants|離開|參與者|invite|邀請|unmute|mute|解除靜音/.test(txt(e)))
            || document.querySelector('.footer__leave-btn, [class*="participants-list"], [class*="participants-section"], .participants-li');
  return meet ? 'meeting' : 'unknown';
}"""


def in_meeting(page):
    """已在會議中：有會議中才有的按鈕或參與者名單，而且畫面上看不到加入表單"""
    wake_toolbar(page)
    found = False
    for fr in frames(page):
        try:
            st = fr.evaluate(JS_MEETING_STATE)
        except Exception:
            continue
        if st == "join":
            return False
        if st == "meeting":
            found = True
    return found


SKIP_AV = re.compile(r"continue without (microphone|audio|camera)|join without (audio|video)|"
                     r"不使用(麥克風|音訊|攝影機)|不開啟(麥克風|音訊|攝影機)", re.I)


def click_text(page, pattern):
    """點擊畫面上符合文字的元素（按鈕、連結、純文字都可以）"""
    for fr in frames(page):
        for loc in (fr.get_by_role("button", name=pattern), fr.get_by_role("link", name=pattern),
                    fr.get_by_text(pattern)):
            try:
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=3000)
                        return True
            except Exception:
                continue
    return False


def fill_first(fr, locs, value):
    for loc in locs:
        try:
            for i in range(min(loc.count(), 3)):
                el = loc.nth(i)
                if el.is_visible() and el.is_editable():
                    if not el.input_value():
                        el.fill(value)
                    return True
        except Exception:
            continue
    return False


def advance_join(page, pwd):
    """進入 Zoom 網頁版的每一步：略過麥克風/鏡頭詢問、填名字、填密碼、按加入"""
    name = (CFG.get("zoom") or {}).get("display_name", "督課助理")
    # 1. 「要不要讓大家聽到你？」→ 不開麥克風和鏡頭（可能連續出現兩次）
    for _ in range(2):
        if click_text(page, SKIP_AV):
            page.wait_for_timeout(1000)
    # 2. 名字與會議密碼
    name_re = re.compile(r"your name|^name$|名字|姓名", re.I)
    pwd_re = re.compile(r"passcode|password|密碼", re.I)
    for fr in frames(page):
        fill_first(fr, [fr.locator("#input-for-name"), fr.get_by_label(name_re),
                        fr.get_by_role("textbox", name=name_re),
                        fr.get_by_placeholder(name_re)], name)
        if pwd:
            fill_first(fr, [fr.locator("#input-for-pwd"), fr.get_by_label(pwd_re),
                            fr.get_by_role("textbox", name=pwd_re), fr.get_by_placeholder(pwd_re)], pwd)
        try:
            fr.evaluate(JS_JOIN_FORM, [name, pwd or ""])  # 備用：上面找不到時依欄位位置判斷
        except Exception:
            pass
    page.wait_for_timeout(500)
    # 3. 按加入；加入後若又問麥克風，同樣略過
    click_button(page, [r"^join$", r"^join meeting$", r"^加入$", r"^加入會議$", r"^got it$", r"^continue$", r"^繼續$"])
    page.wait_for_timeout(1000)
    click_text(page, SKIP_AV)


def save_join_debug(page, sess_key):
    """卡在加入畫面時，存一張截圖給維護人員看"""
    try:
        d = BASE / "logs"
        d.mkdir(exist_ok=True)
        f = d / f"zoom_join_{now():%H%M%S}.png"
        page.screenshot(path=str(f))
        return f.name
    except Exception:
        return ""


JS_PARTICIPANTS = r"""() => {
  const sel = '.participants-li, [class*="participants-item-position"], ' +
              '[class*="participants-item__item-layout"], [role="listitem"]';
  // 同一個人在名單裡有好幾層外框都符合條件；每個人只取一筆（優先取有 aria-label 的那層）
  const all = [...document.querySelectorAll(sel)];
  const tops = all.filter(e => !all.some(o => o !== e && o.contains(e)));
  return tops.map(top => {
    const best = all.find(e => top.contains(e) && (e.getAttribute('aria-label') || '').length) || top;
    return {label: best.getAttribute('aria-label') || '', text: (best.innerText || '').trim(),
            html: best.innerHTML.slice(0, 4000)};
  }).filter(x => x.text || x.label);
}"""


JS_PARTICIPANTS_WIDE = r"""() => {
  // 備用：用 aria-label 找參與者（名單樣式改變時，例如老師分享畫面後）
  let rows = [...document.querySelectorAll('[aria-label]')].filter(e => {
    const l = e.getAttribute('aria-label') || '';
    return !['BUTTON', 'INPUT', 'SVG', 'svg'].includes(e.tagName)
        && /(computer audio|audio (muted|unmuted)|\b(un)?muted\b|\(host\)|\(me\)|主持人|靜音)/i.test(l)
        && l.length < 200;
  });
  rows = rows.filter(e => !rows.some(o => o !== e && o.contains(e)));  // 同一個人只算一次
  return rows.map(e => ({label: e.getAttribute('aria-label') || '', text: (e.innerText || '').trim(),
                         html: e.innerHTML.slice(0, 4000)}));
}"""

JS_PANEL_OPEN = r"""() => {
  const vis = e => e.offsetWidth > 80 && e.offsetHeight > 80;
  return [...document.querySelectorAll('[class*="participants-section"], [class*="participants-wrapper"], ' +
          '[class*="participants-list"], [aria-label*="participants" i][role]')].some(vis);
}"""


JOINING_RE = re.compile(r"joining\.\.\.|connecting\.\.\.|正在加入|加入中|連線中", re.I)


def read_participants_count(page):
    """直接從 Zoom 面板標題『Participants (14)』抓取真實總人數，避免虛擬捲動只顯示 8 人"""
    for fr in frames(page):
        try:
            n = fr.evaluate("""() => {
                const els = document.querySelectorAll('[class*="participants"] *, h1, h2, h3, span, div, button');
                for (const el of els) {
                    const t = (el.textContent || "").trim();
                    if (t.length > 30) continue;
                    const m = t.match(/^(?:Participants|參與者)\\s*\\((\\d+)\\)$/i);
                    if (m) return parseInt(m[1], 10);
                }
                return 0;
            }""")
            if n and n > 0:
                return n
        except Exception:
            continue
    return 0


def read_participants(page):
    for attempt in range(3):
        for js in (JS_PARTICIPANTS, JS_PARTICIPANTS_WIDE):
            for fr in frames(page):
                try:
                    items = fr.evaluate(js)
                except Exception:
                    continue
                # 「Joining...」的人還沒真正進來（常是督課助手重開前留下的殘影），不算人數、也不當成老師
                real = [x for x in (items or []) if not JOINING_RE.search(x.get("text", ""))]
                if real:
                    # 主持人／聯席主持人固定在與會者最上方前 5 位：
                    # 若目前畫面沒有看到任何 Host/Co-host，先把清單捲回最頂部再抓一次
                    if not any(re.search(r"host|主持人", x.get("text", ""), re.I) for x in real[:5]):
                        try:
                            fr.evaluate("""() => {
                                const list = document.querySelector('[class*="participants-section"] [style*="overflow"], [class*="participants-list"], .participants-ul, [role="list"]');
                                if (!list) return;
                                let el = list;
                                while (el && el.scrollHeight <= el.clientHeight + 20 && el.parentElement) el = el.parentElement;
                                if (el) el.scrollTop = 0;
                            }""")
                            page.wait_for_timeout(150)
                            top_items = fr.evaluate(js) or []
                            top_real = [x for x in top_items if not JOINING_RE.search(x.get("text", ""))]
                            if top_real:
                                real = top_real
                        except Exception:
                            pass
                    # 若前 5 位已有主持人／聯席主持人，直接採用、不用捲動，避免名單亂跳
                    if any(re.search(r"host|主持人", x.get("text", ""), re.I) for x in real[:5]):
                        return real
                    # 前 5 位仍找不到時，才捲動並合併完整名單
                    try:
                        seen = {x.get("text", ""): x for x in real}
                        info = fr.evaluate("""() => {
                            const list = document.querySelector('[class*="participants-section"] [style*="overflow"], [class*="participants-list"], .participants-ul, [role="list"]');
                            if (!list) return null;
                            let el = list;
                            while (el && el.scrollHeight <= el.clientHeight + 20 && el.parentElement) el = el.parentElement;
                            if (!el || el.scrollHeight <= el.clientHeight + 20) return null;
                            const max = el.scrollHeight - el.clientHeight;
                            const steps = [];
                            for (let y = el.clientHeight; y < max; y += Math.max(200, el.clientHeight - 60)) steps.push(y);
                            steps.push(max);
                            el.scrollTop = 0;
                            return {max, steps: steps.slice(0, 8)};
                        }""")
                        if info and info.get("steps"):
                            for y in info["steps"]:
                                fr.evaluate("""(pos) => {
                                    const list = document.querySelector('[class*="participants-section"] [style*="overflow"], [class*="participants-list"], .participants-ul, [role="list"]');
                                    if (!list) return;
                                    let el = list;
                                    while (el && el.scrollHeight <= el.clientHeight + 20 && el.parentElement) el = el.parentElement;
                                    if (el) el.scrollTop = pos;
                                }""", y)
                                page.wait_for_timeout(150)
                                more = fr.evaluate(js) or []
                                for m in more:
                                    tx = m.get("text", "")
                                    if tx and not JOINING_RE.search(tx) and tx not in seen:
                                        seen[tx] = m
                            fr.evaluate("""() => {
                                const list = document.querySelector('[class*="participants-section"] [style*="overflow"], [class*="participants-list"], .participants-ul, [role="list"]');
                                if (!list) return;
                                let el = list;
                                while (el && el.scrollHeight <= el.clientHeight + 20 && el.parentElement) el = el.parentElement;
                                if (el) el.scrollTop = 0;
                            }""")
                            real = list(seen.values())
                    except Exception:
                        pass
                    return real
        if attempt < 2:
            wake_toolbar(page)
            panel_open = False
            for fr in frames(page):
                try:
                    panel_open = panel_open or fr.evaluate(JS_PANEL_OPEN)
                except Exception:
                    pass
            if not panel_open:  # 面板沒開才按「參與者」，避免把已開的面板關掉
                # 按鈕的無障礙名稱常是 "open the participants list pane"，所以不能用 ^ 開頭比對
                if not click_button(page, [r"participants", r"參與者", r"participant"]):
                    for fr in frames(page):  # 備用：直接找工具列上的參與者圖示
                        try:
                            b = fr.locator("[class*='footer'] [class*='participants'], "
                                           "[class*='footer-button'][class*='participants'], "
                                           "button[aria-label*='articipants' i]")
                            if b.count() and b.first.is_visible():
                                b.first.click(timeout=3000)
                                break
                        except Exception:
                            continue
                page.wait_for_timeout(1500)
    return []


def save_page_debug(page, tag):
    """存下目前畫面與網頁原始碼，讓維護人員判斷 Zoom 畫面變成什麼樣子"""
    try:
        d = BASE / "logs"
        d.mkdir(exist_ok=True)
        stamp = f"{now():%H%M%S}"
        page.screenshot(path=str(d / f"{tag}_{stamp}.png"))
        (d / f"{tag}_{stamp}.html").write_text(page.content(), encoding="utf-8")
        return f"{tag}_{stamp}"
    except Exception:
        return ""


TALKING_RE = re.compile(r"talking|speaking|說話|講話|發言中", re.I)


def mic_state(item):
    lab = item["label"].lower()
    if "unmuted" in lab or "audio on" in lab or TALKING_RE.search(lab):
        return ON
    if "muted" in lab or "no audio" in lab or "not connected" in lab:
        return MUTED
    h = item["html"].lower()
    if "participants-unmute" in h or "audio-unmute" in h or re.search(r"talking|speaking|audio-volume|voice-level", h):
        return ON
    if "participants-mute" in h or "audio-muted" in h or "audio-mute" in h:
        return MUTED
    return UNKNOWN


# 督課助理自己：Zoom 標示為 "(me)"，若同時是主持人則是 "(Host, me)"
ME_RE = re.compile(r"\((?:[^)]*,\s*)?me\)|（我）|\(我\)", re.I)
HOST_RE = re.compile(r"\bhost\b|主持人", re.I)
COHOST_RE = re.compile(r"co-?host|聯合主持人|共同主持人", re.I)


def claim_host(page, host_key):
    """使用學管看課表上的主持人密碼自動領取主持人（Claim Host）。絕不記錄密碼內容。"""
    if not host_key:
        return False
    try:
        read_participants(page)
        if not click_button(page, [r"claim host", r"領取主持人", r"取得主持人"]):
            return False
        page.wait_for_timeout(800)
        for fr in frames(page):
            try:
                inp = fr.locator("input[type='text'], input[type='password'], input:not([type])")
                if inp.count():
                    inp.first.fill(str(host_key))
                    page.wait_for_timeout(300)
                    if click_button(page, [r"^claim$", r"^claim host$", r"^確定$", r"^領取"]):
                        return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def find_host(items):
    """先找 Host（排除自己）；若找不到再找 Co-host 聯席主持人（排除自己）"""
    for it in items:
        s = it["label"] + " " + it["text"]
        if HOST_RE.search(s) and not COHOST_RE.search(s) and not ME_RE.search(s):
            return it
    for it in items:
        s = it["label"] + " " + it["text"]
        if COHOST_RE.search(s) and not ME_RE.search(s):
            return it
    return None


TEACHER_OVERRIDE = {}   # 課程 key -> 人工指定的講師 Zoom 名字（督課人員在視窗裡指定）
_OVERRIDE_LOADED = [None]


def _override_file():
    return BASE / "logs" / f"teacher_{now():%Y%m%d}.json"


def get_teacher_override(key):
    day = f"{now():%Y%m%d}"
    if _OVERRIDE_LOADED[0] != day:  # 每天一份；程式重開也會沿用今天已指定的
        _OVERRIDE_LOADED[0] = day
        TEACHER_OVERRIDE.clear()
        try:
            TEACHER_OVERRIDE.update(json.loads(_override_file().read_text(encoding="utf-8")))
        except Exception:
            pass
    return TEACHER_OVERRIDE.get(key)


def set_teacher_override(key, name):
    get_teacher_override(key)
    if name:
        TEACHER_OVERRIDE[key] = name
    else:
        TEACHER_OVERRIDE.pop(key, None)
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        _override_file().write_text(json.dumps(TEACHER_OVERRIDE, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def find_override(items, name):
    """依人工指定的名字找老師：先完全相同，再包含（忽略大小寫與空白）；不會選到督課助理自己"""
    norm = lambda s: re.sub(r"\s+", "", s or "").lower()
    want = norm(name)
    cands = [it for it in items if not ME_RE.search(it["label"] + " " + it["text"])]
    for it in cands:
        if norm(zoom_name_of(it)) == want:
            return it
    for it in cands:
        if want and want in norm(zoom_name_of(it)):
            return it
    return None


def find_teacher(items, teacher, override=None):
    """回傳 (參與者, 辨識方式)：
    "name" = 確定是老師（人工指定、主持人即講師，或名字比對到）；"host" = 名字對不到，暫時改看主持人；None = 找不到
    override：督課人員在視窗裡人工指定的講師名字，有指定就只認這個人"""
    if override:
        it = find_override(items, override)
        return (it, "name") if it else (None, None)
    zc = CFG.get("zoom") or {}
    teacher = str(teacher or "")

    def match(keys):
        keys = keys if isinstance(keys, list) else [keys]
        keys = [str(k).strip().lower() for k in keys if k and str(k).strip()]
        for it in items:
            s = (it["label"] + " " + it["text"]).lower()
            if ME_RE.search(s):
                continue
            if keys and any(k in s for k in keys):
                return it
        return None

    # 1. 設定裡有填「講師名字對照」的老師：優先用對照的 Zoom 名字找（不管有沒有勾「主持人就是講師」）
    names = zc.get("teacher_name_map") or {}
    mapped = names.get(teacher) or next((v for k, v in names.items()
                                         if k and (str(k) in teacher or teacher in str(k))), None)
    if mapped:
        it = match(mapped)
        if it:
            return it, "name"
    # 2. 主持人就是講師
    if zc.get("teacher_is_host", True):
        h = find_host(items)
        if h:
            return h, "name"
    # 3. 用看課表上的老師名字找（「胡景文/胖虎」這種會拆開分別找）
    it = match([teacher] + [x for x in re.split(r"[/／、,，\s]+", teacher) if len(x) >= 2])
    if it:
        return it, "name"
    if zc.get("fallback_to_host", True) and not zc.get("teacher_is_host", True):
        h = find_host(items)
        if h:
            return h, "host"
    return None, None


JS_SHARE = r"""() => {
  const sel = '.sharee-container, [class*="sharee-container"], #sharee-container, ' +
              '[class*="sharing-layout"], [class*="share-view"], #sharee-container-canvas';
  const el = [...document.querySelectorAll(sel)].find(e => e.offsetWidth > 50 && e.offsetHeight > 50);
  const lines = (document.body ? document.body.innerText : '').split('\n').map(x => x.trim());
  const pats = [/viewing\s+(.+?)['’]s\s+screen/i, /^(.+?)\s+is sharing/i,
                /(.+?)\s*正在共享/, /正在檢視\s*(.+?)\s*的(?:螢幕|畫面)/];
  for (const ln of lines) for (const p of pats) { const m = ln.match(p); if (m && ln.length < 120) return {found: true, who: m[1].trim().slice(0, 60)}; }
  return {found: !!el, who: ''};
}"""


def share_state(page):
    """回傳 (是否有人分享畫面, 分享者名字)"""
    wake_toolbar(page)
    for fr in frames(page):
        try:
            r = fr.evaluate(JS_SHARE)
        except Exception:
            continue
        if r and r.get("found"):
            return True, r.get("who", "")
    return False, ""


def zoom_name_of(item):
    """取出參與者的 Zoom 顯示名稱。
    注意：沒有大頭照的人，innerText 第一行是頭像字（例如「胡」），不是名字，
    以前直接取第一行，私訊時就拿「胡」去搜尋，找不到老師。"""
    lab = re.sub(r"\s*\((?:host|co-?host|me|guest|主持人|我)[^)]*\)", "", item.get("label") or "", flags=re.I)
    name = lab.split(",")[0].strip()
    if name:
        return name
    m = re.search(r'participants-item__display-name">([^<]+)<', item.get("html", "") or "")
    if m:
        return m.group(1).strip()
    lines = [x.strip() for x in (item.get("text") or "").split("\n") if x.strip()]
    if len(lines) > 1 and len(lines[0]) == 1 and lines[1].startswith(lines[0]):
        lines = lines[1:]  # 第一行只是頭像字
    return re.sub(r"\s*\((?:host|co-?host|me|guest|主持人|我)[^)]*\)\s*$", "", lines[0], flags=re.I).strip() if lines else ""


def _chat_old_ui(page, who, message):
    """用 Zoom 聊天私訊指定的人；選不到私訊對象就放棄（不會誤傳給全體學員）"""
    try:
        wake_toolbar(page)
        has_box = any(fr.locator(".chat-box__chat-textarea, [class*='chat-box'] textarea, "
                                 "[class*='chat-box'] [contenteditable='true']").count()
                      for fr in frames(page))
        if not has_box:
            click_button(page, [r"chat"])
            page.wait_for_timeout(1500)
        for fr in frames(page):
            recv = fr.locator(".chat-receiver-list__receiver, [class*='chat-receiver'] button, "
                              "button:has-text('Everyone')")
            if not recv.count():
                continue
            recv.first.click(timeout=3000)
            page.wait_for_timeout(800)
            search = fr.locator("[class*='chat-receiver'] input, input[placeholder*='search' i]")
            if search.count() and search.first.is_visible():
                search.first.fill(who)
                page.wait_for_timeout(600)
            opt = fr.locator("[class*='chat-receiver-list'] li, [role='menuitem'], [role='option']") \
                    .filter(has_text=re.compile(re.escape(who), re.I))
            if not opt.count():
                page.keyboard.press("Escape")
                return False
            opt.first.click(timeout=3000)
            page.wait_for_timeout(600)
            if who.lower() not in recv.first.inner_text().lower():
                return False  # 沒選到老師，避免傳給全體
            box = fr.locator(".chat-box__chat-textarea, [class*='chat-box'] textarea, "
                             "[class*='chat-box'] [contenteditable='true'], textarea").last
            box.click(timeout=3000)
            page.keyboard.type(message, delay=10)
            page.keyboard.press("Enter")
            return True
    except Exception as e:
        print(f"私訊失敗：{e}")
    return False


CHAT_BOX_SEL = (".chat-box__chat-textarea, [class*='chat-box'] textarea, [class*='chat-box'] [contenteditable='true'], "
                "[class*='chat'] textarea, [class*='chat'] [contenteditable='true'], [role='textbox'][contenteditable='true']")

JS_CHAT_TARGET_OK = r"""([sel, key]) => {
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0;
  const box = [...document.querySelectorAll(sel)].find(vis);
  if (!box) return false;
  const panel = box.closest('[class*="chat-container"], [class*="chat-content"]');
  if (panel && /(^|\n)\s*(to|傳送給|至|對)\s*[:：]?\s*\n?\s*(everyone|所有人)/i.test(panel.innerText || '')) return false;  // 收件人是所有人：絕不送
  // 聊天輸入框所在的聊天面板裡，要看得到老師的名字（代表正在跟老師私聊，不是「所有人」）
  let e = box;
  for (let i = 0; i < 8 && e; i++, e = e.parentElement) {
    const t = e.innerText || '';
    if (t.includes(key)) return true;
  }
  return false;
}"""


def open_chat_panel(page):
    wake_toolbar(page)

    def visible_box():
        for fr in frames(page):
            loc = fr.locator(CHAT_BOX_SEL)
            try:
                if any(loc.nth(i).is_visible() for i in range(min(loc.count(), 5))):
                    return True
            except Exception:
                continue
        return False

    if not visible_box():
        click_button(page, [r"^chat", r"聊天"])
        page.wait_for_timeout(1500)


def _chat_new_ui(page, who, message):
    """新版 Zoom 聊天：發起聊天（+）→ 搜尋名字 → 選人 → 傳訊息"""
    key = who[:6] if len(who) > 6 else who
    if not click_text(page, re.compile(r"new chat|start (a )?chat|new message|發起聊天|新增聊天", re.I)):
        return None  # 不是新版畫面，改用舊版方式
    page.wait_for_timeout(1000)
    for fr in frames(page):
        search = fr.get_by_placeholder(re.compile(r"search|搜尋|name|名稱", re.I))
        if not search.count() or not search.first.is_visible():
            continue
        search.first.fill(key)
        page.wait_for_timeout(1200)
        picked = False
        opts = fr.get_by_text(re.compile(re.escape(who[:4])))
        for i in range(min(opts.count(), 8)):
            el = opts.nth(i)
            try:
                tag = el.evaluate("e => e.tagName")
                if tag in ("INPUT", "TEXTAREA") or not el.is_visible():
                    continue
                el.click(timeout=3000)
                picked = True
                break
            except Exception:
                continue
        if not picked:
            page.keyboard.press("Escape")
            return False
        page.wait_for_timeout(1200)
        if not fr.evaluate(JS_CHAT_TARGET_OK, [CHAT_BOX_SEL, who[:4]]):
            return False  # 沒確定對象是老師，不送出，避免傳給全體
        box = fr.locator(CHAT_BOX_SEL)
        for j in range(box.count()):
            if box.nth(j).is_visible():
                box.nth(j).click(timeout=3000)
                page.keyboard.type(message, delay=10)
                page.keyboard.press("Enter")
                return True
        return False
    page.keyboard.press("Escape")
    return False


JS_PICK_RECEIVER = r"""([key, phase]) => {
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0;
  const hits = [...document.querySelectorAll('body *')].filter(e =>
      vis(e) && (e.innerText || '').includes(key) && !['INPUT', 'TEXTAREA'].includes(e.tagName));
  // 只留最內層的元素
  const leaves = hits.filter(e => ![...e.children].some(c => hits.includes(c)));
  if (phase === 'before') { leaves.forEach(e => e.setAttribute('data-duke-pre', '1')); return leaves.length; }
  const fresh = leaves.filter(e => !e.closest('[data-duke-pre]') && !e.hasAttribute('data-duke-pre'));
  if (!fresh.length) return false;
  fresh[0].setAttribute('data-duke-opt', '1');
  return true;
}"""

JS_RECEIVER_TEXT = r"""() => {
  // 「to: ___」後面顯示的私訊對象
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0;
  // Zoom 網頁版：「to:」後面那顆藍色按鈕就是收件人
  const rcv = [...document.querySelectorAll('.chat-receiver-list__receiver, [class*="chat-receiver-list__receiver"]')].find(vis);
  if (rcv) return (rcv.innerText || '').trim();
  const lab = [...document.querySelectorAll('body *')].find(e => vis(e) && /^(to|傳送給|至|對)\s*[:：]$/i.test((e.innerText || '').trim()));
  if (!lab) return null;
  let n = lab.nextElementSibling || (lab.parentElement && lab.parentElement.nextElementSibling);
  if (!n) { const p = lab.parentElement; return p ? (p.innerText || '').replace(lab.innerText, '').trim() : null; }
  return (n.innerText || '').trim();
}"""


def _chat_pill_ui(page, who, message):
    """網頁版 Zoom 聊天：點「to: Everyone」→ 從選單選老師 → 傳訊息"""
    key = who[:6] if len(who) > 6 else who
    pill_re = re.compile(r"^\s*(everyone|所有人)\s*$", re.I)
    for fr in frames(page):
        pill = None
        for loc in (fr.get_by_role("button", name=pill_re), fr.get_by_text(pill_re)):
            try:
                for i in range(min(loc.count(), 5)):
                    if loc.nth(i).is_visible():
                        pill = loc.nth(i)
                        break
            except Exception:
                continue
            if pill:
                break
        if not pill:
            continue
        fr.evaluate("() => document.querySelectorAll('[data-duke-pre],[data-duke-opt]').forEach(e => "
                    "{e.removeAttribute('data-duke-pre'); e.removeAttribute('data-duke-opt');})")
        fr.evaluate(JS_PICK_RECEIVER, [who[:4], "before"])
        pill.click(timeout=3000)
        page.wait_for_timeout(1000)
        search = fr.get_by_placeholder(re.compile(r"search|搜尋", re.I))
        try:
            if search.count() and search.last.is_visible():
                search.last.fill(key)
                page.wait_for_timeout(1000)
        except Exception:
            pass
        if not fr.evaluate(JS_PICK_RECEIVER, [who[:4], "after"]):
            page.keyboard.press("Escape")
            return None  # 沒有出現可選的名單，改試其他方式
        fr.locator("[data-duke-opt='1']").first.click(timeout=3000)
        page.wait_for_timeout(1000)
        # 確認「to:」後面已經是老師，而不是 Everyone
        target = fr.evaluate(JS_RECEIVER_TEXT)
        ok = (target is not None and who[:4] in target) or (
            target is None and fr.evaluate(JS_CHAT_TARGET_OK, [CHAT_BOX_SEL, who[:4]]))
        if not ok or (target and pill_re.match(target)):
            return False
        box = fr.locator(CHAT_BOX_SEL)
        for j in range(box.count()):
            if box.nth(j).is_visible():
                box.nth(j).click(timeout=3000)
                page.keyboard.type(message, delay=10)
                page.keyboard.press("Enter")
                return True
        return False
    return None


def dump_menu(page, tag):
    """目前畫面上跳出的選單文字存到 logs（找不到「聊天」選項時用）"""
    try:
        txt = []
        for fr in frames(page):
            try:
                txt += fr.evaluate("""() => [...document.querySelectorAll(
                    '[role=menu],[role=menuitem],[role=listbox],[role=option],ul.dropdown-menu,[class*=dropdown],[class*=menu]')]
                    .filter(e => e.offsetWidth > 0 && e.offsetHeight > 0)
                    .map(e => e.tagName + '.' + (e.className || '') + ' => ' + (e.innerText || '').trim().slice(0, 200))""")
            except Exception:
                continue
        d = BASE / "logs"
        d.mkdir(exist_ok=True)
        (d / f"{tag}_{now():%H%M%S}.txt").write_text("\n".join(dict.fromkeys(txt)), encoding="utf-8")
        page.screenshot(path=str(d / f"{tag}_{now():%H%M%S}.png"))
    except Exception:
        pass


def save_chat_debug(page):
    try:
        d = BASE / "logs"
        d.mkdir(exist_ok=True)
        f = d / f"zoom_chat_{now():%H%M%S}.png"
        page.screenshot(path=str(f))
        return f.name
    except Exception:
        return ""


JS_MARK_PERSON_MORE = r"""([key, sel]) => {
  // 在參與者名單找到老師那一列，標記它和它的「⋯（更多）」按鈕
  document.querySelectorAll('[data-duke-row-t],[data-duke-more]').forEach(e => {
    e.removeAttribute('data-duke-row-t'); e.removeAttribute('data-duke-more'); });
  const rows = [...document.querySelectorAll(sel)].filter(e => {
    const t = (e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '');
    return t.includes(key) && !/\((?:[^)]*,\s*)?me\)|（我）|\(我\)/i.test(t);
  });
  if (!rows.length) return 'no-row';
  const row = rows[0];
  row.setAttribute('data-duke-row-t', '1');
  const btns = [...row.querySelectorAll('button, [role=button]')];
  const lab = b => (b.getAttribute('aria-label') || '') + ' ' + (b.title || '') + ' ' + (b.innerText || '');
  // 優先找「更多」；找不到時，最後一顆按鈕不能是靜音／請對方開麥／停止分享這類會改變會議狀態的按鈕
  const more = btns.find(b => /more|更多|option|選項|\.\.\.|…|⋯/i.test(lab(b)))
            || [...btns].reverse().find(b => !/mute|sharing|video|camera|record|靜音|開麥|分享|視訊|錄/i.test(lab(b)));
  if (!more) return 'no-more';
  more.setAttribute('data-duke-more', '1');
  return 'ok';
}"""

JS_MARK_MENU_CHAT = r"""() => {
  // 只在「剛打開的下拉選單」裡找「聊天」，避免點到下方工具列的「Chat」按鈕（那顆會把聊天面板關掉）
  document.querySelectorAll('[data-duke-chat]').forEach(e => e.removeAttribute('data-duke-chat'));
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0;
  const RE = /^\s*(chat|private chat|send( a)? (private )?message|聊天|私訊|私人聊天|傳送訊息)\s*$/i;
  const menus = [...document.querySelectorAll('[role=menu], .dropdown-menu, [class*="dropdown-menu"]')].filter(vis);
  for (const m of menus)
    for (const e of m.querySelectorAll('[role=menuitem], li, a, button')) {
      if (vis(e) && RE.test(e.innerText || '')) { e.setAttribute('data-duke-chat', '1'); return true; }
    }
  // 備用：Zoom 選單沒有上述標記時，找任何寫著「聊天」的項目，但排除工具列和聊天面板本身
  const skip = '[class*="footer"], [class*="toolbar"], [class*="chat-container"], [class*="chat-header"]';
  const cand = [...document.querySelectorAll('[role=menuitem], li, a, button, span, div')].filter(e =>
    vis(e) && !e.closest(skip) && RE.test(e.innerText || '') && ![...e.children].some(c => RE.test(c.innerText || '')));
  if (cand.length) { cand[0].setAttribute('data-duke-chat', '1'); return true; }
  return false;
}"""

PART_SEL = ('.participants-li, [class*="participants-item-position"], '
            '[class*="participants-item__item-layout"], [role="listitem"]')


def _chat_via_participant(page, who, message):
    """從參與者名單私訊：老師那一列 →「⋯ 更多」→「聊天」，Zoom 會直接開好跟老師的私人聊天"""
    key = who[:4]
    click_button(page, [r"participants", r"參與者"]) if not read_participants(page) else None
    for fr in frames(page):
        try:
            r = fr.evaluate(JS_MARK_PERSON_MORE, [key, PART_SEL])
        except Exception:
            continue
        if r != "ok":
            continue
        # 「⋯」選單有時第一下沒打開（Zoom 記得上一次的開關狀態，點一下反而是關），所以最多試 3 次
        item = None
        for attempt in range(3):
            try:
                fr.locator("[data-duke-row-t='1']").first.hover(timeout=3000)
                page.wait_for_timeout(500)
                fr.locator("[data-duke-more='1']").first.click(timeout=3000)
            except Exception:
                return None
            page.wait_for_timeout(800)
            for f2 in frames(page):
                try:
                    if f2.evaluate(JS_MARK_MENU_CHAT):
                        item = f2.locator("[data-duke-chat='1']").first
                        break
                except Exception:
                    continue
            if item:
                break
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
            fr.evaluate(JS_MARK_PERSON_MORE, [key, PART_SEL])  # 名單可能重畫過，重新標記
        if not item:
            CHAT_NOTE.append("（按「⋯」後選單沒出現「聊天」）")
            dump_menu(page, "chat_menu")  # 把選單內容存下來，方便知道 Zoom 選單長怎樣
            page.keyboard.press("Escape")
            return None  # 選單裡沒有「聊天」（可能會議不允許私訊）
        item.click(timeout=3000)
        page.wait_for_timeout(1200)
        for f2 in frames(page):
            try:
                target = f2.evaluate(JS_RECEIVER_TEXT)
                ok = (target is not None and key in target and not re.match(r"^\s*(everyone|所有人)\s*$", target, re.I)) \
                    or (target is None and f2.evaluate(JS_CHAT_TARGET_OK, [CHAT_BOX_SEL, key]))
            except Exception:
                continue
            if not ok:
                if target is not None:
                    CHAT_NOTE.append(f"（點了聊天，收件人卻是「{target[:20]}」）")
                continue
            box = f2.locator(CHAT_BOX_SEL)
            for j in range(box.count()):
                if box.nth(j).is_visible():
                    box.nth(j).click(timeout=3000)
                    page.keyboard.type(message, delay=10)
                    page.keyboard.press("Enter")
                    return True
        if not CHAT_NOTE:
            CHAT_NOTE.append("（點了聊天，找不到聊天輸入框）")
        return False
    if not CHAT_NOTE:
        CHAT_NOTE.append("（名單裡找不到老師那一列或「⋯」按鈕）")
    return None


LAST_CHAT_ERR = ""
CHAT_NOTE = []  # 各種私訊方式失敗時留下的細節（例如收件人顯示什麼）


def chat_why(sent):
    """私訊失敗時，把失敗在哪一步寫進督課紀錄，方便之後查原因"""
    return f"｜原因：{LAST_CHAT_ERR}" if sent and "失敗" in sent and LAST_CHAT_ERR else ""


def send_private_chat(page, who, message):
    """用 Zoom 聊天私訊老師（主持人）；每種方式都會先確認對象是老師才送出，絕不傳給全體學員"""
    who = re.sub(r"(\.\.\.|…)+$", "", (who or "").strip()).strip()  # 名字太長被截斷時去掉「…」
    if not who:
        return False
    tried = []
    try:
        page.bring_to_front()  # 每間教室是獨立視窗；先拉到最前面，Zoom 畫面才會正常繪製、按得到
        page.wait_for_timeout(500)
        # 關掉「Introducing My Notes」之類的提示（Zoom 的按鈕不一定標成 button，所以再用文字找一次）
        if not click_button(page, [r"^got it$", r"^知道了$"]):
            for fr in frames(page):
                try:
                    fr.evaluate(r"""() => { const b = [...document.querySelectorAll('button, [role=button], a, div, span')]
                      .find(e => e.offsetWidth > 0 && /^\s*(got it|知道了)\s*$/i.test(e.innerText || '') && !e.querySelector('button'));
                      if (b) b.click(); }""")
                except Exception:
                    continue
        ways = [("參與者名單", _chat_via_participant), ("聊天 to: 選單", _chat_pill_ui),
                ("發起聊天", _chat_new_ui), ("舊版聊天", _chat_old_ui)]
        for name, way in ways:
            try:
                if way is not _chat_via_participant:
                    open_chat_panel(page)
                r = way(page, who, message)
            except Exception as e:
                r = False
                print(f"  （{name}私訊出錯：{e}）", flush=True)
            if r:
                print(f"  （已透過「{name}」私訊老師）", flush=True)
                return True
            tried.append(f"{name}：{'找不到入口' if r is None else '無法確認對象'}{CHAT_NOTE.pop(0) if CHAT_NOTE else ''}")
            CHAT_NOTE.clear()
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
    except Exception as e:
        tried.append(f"錯誤：{e}")
    global LAST_CHAT_ERR
    shot = save_chat_debug(page)
    LAST_CHAT_ERR = f"{'；'.join(tried)}；畫面 logs\\{shot}"
    print(f"  （私訊失敗：{LAST_CHAT_ERR}）", flush=True)
    return False


# ───────────────────────── 督課邏輯 ─────────────────────────
class Session:
    def __init__(self, c):
        self.key = f"{c['start']}|{c['teacher']}|{c['title'][:40]}"
        self.start_str, self.teacher, self.title = c["start"], c["teacher"], c["title"]
        self.start = to_dt(c["start"])
        self.end = to_dt(c["end"])
        if self.end <= self.start:
            self.end += dt.timedelta(days=1)
        self.label = f"{c['start']} {c['teacher']} {c['title'][:18]}"
        self.page = None
        self.ctx = None          # 這堂課專用的瀏覽器視窗
        self.slot = None
        self.host_key = c.get("host_key", "")
        self.link = None         # (會議號碼, 密碼)；重進教室時沿用，不再重點 ENTER
        self.link_cached = False
        self.nav_first = None    # 第一次開啟 Zoom 連結的時間
        self.nav_at = None
        self.rejoin_at = None    # 這個時間之前不要重新進入
        self.kicks = 0
        self.teacher_key = None  # 目前判定的老師在 Zoom 裡的名字
        self.on_since = None     # 老師麥克風開始是開著的時間
        self.last_sound_at = None
        self.last_sig = None
        self.silent_alerts = 0
        self.last_silent_alert = None
        self.pwd = ""
        self.joined_at = None
        self.muted_since = None
        self.reminders = 0
        self.last_reminder = None
        self.share_since = None
        self.share_alerts = 0
        self.last_share_alert = None
        self.last_share = None
        self.absent_alerts = 0
        self.last_absent_alert = None
        self.flags = set()
        self.last_state = None


# ───────────────────────── 聲音偵測（開了麥克風卻長時間沒聲音） ─────────────────────────
# Zoom 網頁版拿不到「音量數值」，所以用畫面上的「正在說話」訊號判斷：
#  1. 參與者名單那一列的麥克風圖示（說話時會變成跳動的圖示／出現說話相關的標記）
#  2. 老師影像框的「正在說話」亮框
#  3. 每次檢查時麥克風圖示暫時變成無法辨識（說話中圖示會改變）
# 取樣頻率與一般檢查相同（每次檢查看一次，預設 30 秒），不額外增加電腦負擔；
# 代價是只靠「剛好那一瞬間」判斷，老師偶爾說話可能被漏看，所以預設門檻 5 分鐘，可在設定調整
JS_SOUND_PROBE = r"""([key]) => {
  const vis = e => e.offsetWidth > 0 && e.offsetHeight > 0;
  const ME = /\((?:[^)]*,\s*)?me\)|（我）|\(我\)/i;
  const rows = [...document.querySelectorAll('.participants-li, [class*="participants-item__item-layout"]')].filter(e => {
    const t = (e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '');
    return t.includes(key) && !ME.test(t);
  });
  const row = rows[0];
  if (!row) return {found: false};
  const right = row.querySelector('[class*="right-section"]') || row;
  // 只看「麥克風圖示」：Zoom 會依音量換圖示，例如 audio-unmuted-1、audio-unmuted-3（數字＝音量等級）
  // （不再看影像的「說話亮框」：Zoom 會一直把最後說話的人標成主講者，沒說話也亮著，會誤判成有聲音）
  const audio = [...right.querySelectorAll('svg')].map(e => e.getAttribute('class') || '')
    .find(c => /participants-list\/audio/.test(c)) || '';
  const m = audio.match(/audio-unmuted-(\d+)/);
  const level = m ? +m[1] : (/audio-unmuted/.test(audio) ? 0 : -1);
  const html = right.outerHTML;
  // 已用實際會議確認：說話當下，麥克風圖示會換成 <span class="participants-icon__voip-speaking-icon">
  const talking = /voip-speaking|talking|speaking|voice-?level|audio-?volume|audio-?level|sound-?wave/i.test(html);
  return {found: true, sig: audio, level, talking, html: html.slice(0, 3000)};
}"""


# 在 Zoom 頁面裡裝一個「說話記錄器」：Zoom 每次把某人的圖示換成「正在說話」時，瀏覽器自己記下時間。
# 督課助手仍然每 30 秒才來讀一次，但老師這 30 秒內只要說過話就抓得到，不會因為「剛好停頓」而誤判。
# 用 MutationObserver（畫面有變化才觸發），不另外定時掃描，幾乎不增加電腦負擔。
JS_TALK_WATCH = r"""([key]) => {
  const ME = /\((?:[^)]*,\s*)?me\)|（我）|\(我\)/i;
  const SPK = '.participants-icon__voip-speaking-icon';
  if (!window.__dukeTalk) {
    window.__dukeTalk = {};
    const mark = el => {
      const row = el.closest && el.closest('.participants-li');
      if (!row) return;
      const name = (row.getAttribute('aria-label') || row.innerText || '').slice(0, 80);
      if (name && !ME.test(name)) window.__dukeTalk[name] = Date.now();
    };
    const scan = n => {
      if (n.nodeType !== 1) return;
      if (n.matches(SPK)) mark(n);
      else if (n.firstElementChild) n.querySelectorAll(SPK).forEach(mark);
    };
    new MutationObserver(ms => {
      for (const m of ms) {
        if (m.type === 'childList') m.addedNodes.forEach(scan);
        else if (m.target.nodeType === 1 && m.target.matches(SPK)) mark(m.target);
      }
    }).observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['class']});
    document.querySelectorAll(SPK).forEach(mark);
  }
  let last = 0;
  for (const [name, ts] of Object.entries(window.__dukeTalk))
    if (name.includes(key) && ts > last) last = ts;
  return last ? Date.now() - last : -1;
}"""


def talk_age(page, key):
    """老師最後一次「正在說話」距今幾秒；還沒記錄到回傳 None（第一次呼叫時順便裝好記錄器）"""
    best = None
    for fr in frames(page):
        try:
            ms = fr.evaluate(JS_TALK_WATCH, [key])
        except Exception:
            continue
        if ms is not None and ms >= 0 and (best is None or ms < best):
            best = ms
    return None if best is None else best / 1000


def sample_rooms(sessions):
    """每秒呼叫：記錄各教室老師「最後一次有聲音訊號」的時間。只在老師麥克風是開著的時候取樣"""
    t = now()
    for s in list(sessions.values()):
        try:
            if not s.page or not s.joined_at or s.page.is_closed():
                continue
            key = getattr(s, "teacher_key", None)
            if not key or s.last_state != ON:
                s.last_sig = None
                continue
            age = talk_age(s.page, key[:8])  # 這段時間內任何一次說話都算
            if age is not None:
                ts = t - dt.timedelta(seconds=age)
                if not s.last_sound_at or ts > s.last_sound_at:
                    s.last_sound_at = ts
            r = None
            for fr in frames(s.page):
                try:
                    r = fr.evaluate(JS_SOUND_PROBE, [key[:8]])
                except Exception:
                    continue
                if r and r.get("found"):
                    break
            if not r or not r.get("found"):
                continue
            # 音量等級：跟這堂課看過的「最低等級」（＝安靜時的樣子）比，比較高就是有聲音
            lv = r.get("level", -1)
            s.last_level = lv
            if lv >= 0:
                s.min_level = lv if getattr(s, "min_level", None) is None else min(s.min_level, lv)
            louder = lv >= 0 and lv > s.min_level
            changed = s.last_sig is not None and r["sig"] != s.last_sig  # 圖示等級跟上次不同
            s.last_sig = r["sig"]
            if r["talking"] or louder or changed:
                s.last_sound_at = t
                if "sound_probe" not in s.flags:  # 第一次抓到聲音訊號：存下當時的原始碼，萬一判斷不準可以拿來調整
                    s.flags.add("sound_probe")
                    try:
                        (BASE / "logs").mkdir(exist_ok=True)
                        (BASE / "logs" / f"sound_probe_{t:%H%M%S}.txt").write_text(
                            f"依據：{'說話標記 ' if r['talking'] else ''}{'音量高於安靜時 ' if louder else ''}"
                            f"{'圖示等級改變' if changed else ''}\n目前等級 {lv}，安靜時等級 {s.min_level}\n"
                            f"【特徵】{r['sig']}\n【原始碼】{r['html']}",
                            encoding="utf-8")
                    except Exception:
                        pass
        except Exception:
            continue


def S(key, default):
    """讀取「麥克風沒聲音」設定"""
    v = (CFG.get("silence_check") or {}).get(key, default)
    if isinstance(default, bool) or isinstance(default, str):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def check_silence(sess, item, t):
    """老師麥克風是開的，但很久沒有任何聲音訊號 → 通知督課人員（可選擇私訊老師）"""
    if not S("enabled", True) or t < sess.start:
        return
    base = max(x for x in (sess.last_sound_at, sess.on_since, sess.start) if x)
    if sess.silent_alerts and sess.last_sound_at and sess.last_silent_alert and sess.last_sound_at > sess.last_silent_alert:
        log("老師恢復有聲音", sess)
        sess.silent_alerts, sess.last_silent_alert = 0, None
        sess.flags.discard("silent_maxed")
    mins = (t - base).total_seconds() / 60
    if mins < S("silence_minutes", 5):
        return
    if sess.silent_alerts >= S("silence_max_alerts", 3):
        if "silent_maxed" not in sess.flags:
            sess.flags.add("silent_maxed")
            alert("老師仍然沒有聲音", f"{sess.label}｜已提醒 {sess.silent_alerts} 次，麥克風開著但沒有聲音，請人工處理")
        return
    if sess.last_silent_alert and (t - sess.last_silent_alert).total_seconds() / 60 < S("silence_repeat_minutes", 5):
        return
    sess.silent_alerts += 1
    sess.last_silent_alert = t
    sent = ""
    if S("message_teacher", False):
        ok = send_private_chat(sess.page, zoom_name_of(item),
                               S("message", "老師您好，目前好像沒有聽到聲音，請確認麥克風是否正常喔！"))
        sent = "（已私訊提醒）" if ok else "（私訊失敗，請手動提醒）"
    alert("老師麥克風沒有聲音",
          f"{sess.label}｜麥克風開著，但已 {mins:.0f} 分鐘沒有聲音{sent}，第 {sess.silent_alerts} 次通知")
    log("麥克風開著但沒有聲音", sess, f"已 {mins:.0f} 分鐘，第 {sess.silent_alerts} 次{sent}{chat_why(sent)}")


def assign_teacher(sess, name):
    """人工指定（或清除）這堂課的講師，並把先前針對舊對象累積的計時與提醒次數歸零"""
    name = (name or "").strip()
    set_teacher_override(sess.key, name)
    sess.last_state = sess.muted_since = sess.last_reminder = sess.last_share_alert = None
    sess.last_share = sess.share_since = sess.last_absent_alert = sess.unknown_since = None
    sess.reminders = sess.share_alerts = sess.absent_alerts = 0
    sess.flags -= {"maxed", "unknown", "host_guess", "silent_maxed"}
    sess.teacher_key = sess.on_since = sess.last_sound_at = sess.last_sig = sess.last_silent_alert = None
    sess.min_level = sess.last_level = None  # 換人：安靜時的音量等級要重新學
    sess.silent_alerts = 0
    log("人工指定講師" if name else "取消人工指定講師", sess, name)


def remind(sess, item, muted_min):
    msg = (CFG.get("reminder") or {}).get(
        "message", "老師記得要開麥克風唷~")
    ok = send_private_chat(sess.page, zoom_name_of(item), msg)
    sess.reminders += 1
    sess.last_reminder = now()
    log("提醒老師開麥" if ok else "私訊失敗", sess,
        f"已靜音 {muted_min:.0f} 分鐘，第 {sess.reminders} 次{'' if ok else chat_why('失敗')}")
    alert("老師麥克風未開",
          f"{sess.label}｜已靜音 {muted_min:.0f} 分鐘"
          + ("（已私訊提醒）" if ok else "（私訊失敗，請手動提醒）"))


def check_share(sess, item, t):
    """老師沒有分享畫面：門檻與麥克風相同（上課後前 15 分鐘 5 分鐘、其他時間 12 分鐘）"""
    sc = CFG.get("share_check") or {}
    if not sc.get("enabled", True):
        return
    sharing, who = share_state(sess.page)
    if sharing != sess.last_share:
        log("分享畫面", sess, f"分享中 {who}".strip() if sharing else "未分享")
        sess.last_share = sharing
    if sharing:
        if sess.share_alerts:
            log("老師已分享畫面", sess, who)
        sess.share_since, sess.share_alerts, sess.last_share_alert = None, 0, None
        return
    sess.share_since = sess.share_since or t
    if t < sess.start:
        return
    mins = (t - max(sess.share_since, sess.start)).total_seconds() / 60
    early = t < sess.start + dt.timedelta(minutes=15)
    limit = T("start_grace_minutes", 5) if early else T("mute_threshold_minutes", 12)
    if mins < limit or sess.share_alerts >= T("max_reminders", 3):
        return
    if sess.last_share_alert and (t - sess.last_share_alert).total_seconds() / 60 < T("repeat_minutes", 5):
        return
    sess.share_alerts += 1
    sess.last_share_alert = t
    sent = ""
    if sc.get("message_teacher", False):
        ok = send_private_chat(sess.page, zoom_name_of(item),
                               sc.get("message", "老師您好，提醒您目前沒有分享畫面喔！"))
        sent = "（已私訊提醒）" if ok else "（私訊失敗）"
    alert("老師未分享畫面",
          f"{sess.label}｜已 {mins:.0f} 分鐘沒有分享畫面{sent}，第 {sess.share_alerts} 次通知")
    log("老師未分享畫面", sess, f"已 {mins:.0f} 分鐘，第 {sess.share_alerts} 次{sent}{chat_why(sent)}")


def check(sess):
    t = now()
    pg = sess.page
    if pg is None:
        return
    if pg.is_closed():  # 教室視窗被關掉：清掉後讓下一輪自動重新進入（不再整個督課程式出錯）
        log("教室視窗被關閉，將自動重新進入", sess)
        sess.joined_at = None
        close_room(sess)
        sess.rejoin_at = t + dt.timedelta(seconds=20)
        return
    # Zoom 偵測到同一個人從別處加入同一場會議 → 這個視窗會被踢出：按 OK，之後自動重進（最多 3 次，避免互踢）
    if click_button_if_text(pg, "joined this meeting on another platform", [r"^ok$", r"^確定$"]):
        sess.kicks = getattr(sess, "kicks", 0) + 1
        sess.joined_at = None
        log("被踢出教室（同一場會議在別處加入）", sess, f"第 {sess.kicks} 次")
        if sess.kicks >= 3:
            if "kicked" not in sess.flags:
                sess.flags.add("kicked")
                alert("督課助手一直被踢出教室",
                      f"{sess.label}｜Zoom 顯示已在其他裝置加入同一場會議，請關閉其他督課視窗或重開督課助手")
            close_room(sess)
            sess.rejoin_at = t + dt.timedelta(days=1)
            return
        sess.rejoin_at = t + dt.timedelta(seconds=15)
        sess.nav_at = None
        pg.wait_for_timeout(1500)
    if not in_meeting(pg):
        # 被踢出或連結失效後，Zoom 會回到空白的「Join Meeting」頁面（網址沒有會議號碼）→ 重新導向會議連結
        if sess.link and not re.search(r"\d{9,12}", pg.url or "") and \
                (not getattr(sess, "nav_at", None) or (t - sess.nav_at).total_seconds() > 20):
            sess.nav_at = t
            try:
                pg.goto(zoom_join_url(*sess.link), wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                print(f"  （重新開啟 Zoom 連結失敗：{e}）", flush=True)
        # 用上次存的連結進去卻一直進不去（連結可能已失效）→ 丟掉快取，改重新點 ENTER 取新連結（只做一次）
        if sess.link_cached and not sess.joined_at and sess.nav_first and \
                (t - sess.nav_first).total_seconds() > 150:
            log("舊的 Zoom 連結無法進入，改重新點 ENTER", sess)
            save_link(sess.key, None)
            sess.link = None
            sess.link_cached = False
            close_room(sess)
            return
        advance_join(pg, sess.pwd)
        if t >= sess.start and "notin" not in sess.flags:
            sess.flags.add("notin")
            shot = save_join_debug(pg, sess.key)
            alert("上課時間到，督課助手尚未進入教室", f"{sess.label}｜可能卡在等候室或需要主持人允許，無法確認老師是否上線")
            if shot:
                log("進不了教室的畫面", sess, f"已存到 logs\\{shot}")
            log("無法進入教室", sess)
        return
    if not sess.joined_at:
        sess.joined_at = t
        log("已進入教室", sess)
        if "notin" in sess.flags:
            alert("督課助手已進入教室", f"{sess.label}｜開始檢查老師的麥克風與分享畫面")
        if (CFG.get("zoom") or {}).get("auto_claim_host", True):
            if not getattr(sess, "host_key", ""):
                log("看課表未抓到主持人密碼，略過領取主持人", sess)
            else:
                cur_items = read_participants(pg)
                has_host = any(HOST_RE.search(x["label"] + " " + x["text"]) and not COHOST_RE.search(x["label"] + " " + x["text"])
                               for x in (cur_items or []))
                if has_host:
                    log("教室已有主持人，略過領取主持人權限", sess)
                elif claim_host(pg, sess.host_key):
                    log("已領取主持人權限", sess)
                else:
                    log("嘗試領取主持人權限失敗", sess)

    items = read_participants(pg)
    if not items:
        # 連督課助理自己都讀不到＝是名單讀取失敗，不是老師不在
        sess.list_fail = getattr(sess, "list_fail", 0) + 1
        if sess.list_fail == 3:
            shot = save_page_debug(pg, "zoom_list")
            alert("讀不到參與者名單", f"{sess.label}｜暫時無法確認老師狀態，督課助手會持續重試。"
                                      f"請確認 Zoom 分頁右側的參與者名單有開著。")
            log("讀不到參與者名單", sess, f"畫面已存到 logs\\{shot}" if shot else "")
        return
    if getattr(sess, "list_fail", 0) >= 3:
        log("恢復讀取參與者名單", sess)
    sess.list_fail = 0
    sess.last_items = items  # 讓視窗可以列出教室裡的人，供人工指定講師
    item, how = find_teacher(items, sess.teacher, get_teacher_override(sess.key))
    if item:
        sess.teacher_key = zoom_name_of(item)
    started = t >= sess.start + dt.timedelta(minutes=T("absent_alert_minutes", 0))

    # 上課時間到：老師沒有上線（連續 3 次檢查都找不到才提醒，避免短暫刷新或捲動誤報）
    if not item:
        sess.absent_miss = getattr(sess, "absent_miss", 0) + 1
        if sess.absent_miss < 3:
            return
        if started and sess.absent_alerts < T("absent_max_alerts", 3) and (
                not sess.last_absent_alert or
                (t - sess.last_absent_alert).total_seconds() / 60 >= T("absent_repeat_minutes", 5)):
            sess.absent_alerts += 1
            sess.last_absent_alert = t
            late = max(0, (t - sess.start).total_seconds() / 60)
            total = read_participants_count(pg) or len(items)
            alert("老師未上線",
                  f"{sess.label}｜上課時間已過 {late:.0f} 分鐘，教室裡找不到老師（目前 {total} 人在線）")
            log("老師未上線", sess, f"第 {sess.absent_alerts} 次通知，在線 {total} 人")
        return
    sess.absent_miss = 0
    if sess.absent_alerts:
        if how == "name":  # 只有名字比對到才確定是老師；改看主持人的情況由下方「辨識不出老師」通知
            alert("老師已上線", f"{sess.label}｜老師已進入教室")
            log("老師已上線", sess, zoom_name_of(item))
        sess.absent_alerts, sess.last_absent_alert = 0, None

    # 上課時間到：辨識不出老師，暫時改看主持人
    if how == "host" and started and "host_guess" not in sess.flags:
        sess.flags.add("host_guess")
        alert("辨識不出老師",
              f"{sess.label}｜名單中沒有「{sess.teacher}」，暫時以主持人「{zoom_name_of(item)}」判斷，"
              f"請確認是否為老師（可在 teacher_name_map 補上老師的 Zoom 名字）")
        log("辨識不出老師", sess, f"改看主持人 {zoom_name_of(item)}")
    if how == "name":
        sess.flags.discard("host_guess")

    check_share(sess, item, t)

    if "dumped" not in sess.flags:  # 第一次讀到名單：存下原始資料，萬一判斷錯誤可以查
        sess.flags.add("dumped")
        try:
            (BASE / "logs").mkdir(exist_ok=True)
            with open(BASE / "logs" / f"participants_{now():%H%M%S}.txt", "w", encoding="utf-8") as fh:
                for it in items:
                    fh.write(f"【判斷】{mic_state(it)}\n【標籤】{it['label']}\n【文字】{it['text']}\n"
                             f"【原始碼】{it['html'][:1500]}\n\n")
        except Exception:
            pass
    state = mic_state(item)
    if state == UNKNOWN and sess.last_state == ON:
        sess.last_sound_at = t  # 開著麥克風時圖示變得無法辨識，通常是說話中圖示改變，當作有聲音
    if state == UNKNOWN:
        if "unknown_dump" not in sess.flags:  # 存一份讓維護人員改進判斷
            sess.flags.add("unknown_dump")
            try:
                (BASE / "logs").mkdir(exist_ok=True)
                (BASE / "logs" / f"mic_unknown_{now():%H%M%S}.txt").write_text(
                    f"【標籤】{item['label']}\n【文字】{item['text']}\n【原始碼】{item['html']}", encoding="utf-8")
            except Exception:
                pass
        sess.unknown_since = getattr(sess, "unknown_since", None) or t
        if sess.last_state in (ON, MUTED):
            state = sess.last_state  # 通常是老師正在說話，圖示暫時改變：沿用上一次的判定
        elif (t - sess.unknown_since).total_seconds() / 60 >= 5 and "unknown" not in sess.flags:
            sess.flags.add("unknown")
            alert("無法判斷麥克風", f"{sess.label}｜已 5 分鐘無法判斷老師的麥克風，請人工確認")
            log("無法判斷麥克風", sess, item["label"] or item["text"][:40])
            return
        else:
            return
    else:
        sess.unknown_since = None
    if state != sess.last_state:
        log("麥克風狀態", sess, f"{state}｜{item['label'] or item['text'][:40]}")
        if state == ON:
            sess.on_since, sess.last_sig = t, None  # 重新開麥：沒聲音的計時從現在開始
        sess.last_state = state
    if state == ON:
        if sess.muted_since and sess.reminders:
            log("老師已開麥", sess)
        sess.muted_since, sess.reminders, sess.last_reminder = None, 0, None
        if S("enabled", True):
            sample_rooms({sess.key: sess})  # 只在每次檢查（預設每 30 秒）時看一次，不額外增加電腦負擔
        check_silence(sess, item, t)
        return
    sess.silent_alerts, sess.last_silent_alert = 0, None  # 靜音中：沒聲音是正常的，由原本的「靜音提醒」處理
    sess.flags.discard("silent_maxed")

    # 靜音中
    sess.muted_since = sess.muted_since or t
    if t < sess.start:
        return  # 還沒上課
    muted_min = (t - max(sess.muted_since, sess.start)).total_seconds() / 60
    early = t < sess.start + dt.timedelta(minutes=15)
    limit = T("start_grace_minutes", 5) if early else T("mute_threshold_minutes", 12)
    if muted_min < limit:
        return
    if sess.reminders >= T("max_reminders", 3):
        if "maxed" not in sess.flags:
            sess.flags.add("maxed")
            alert("老師仍未開麥", f"{sess.label}｜已提醒 {sess.reminders} 次，請人工處理")
        return
    if sess.last_reminder and (t - sess.last_reminder).total_seconds() / 60 < T("repeat_minutes", 5):
        return
    sess.flags.discard("maxed")
    remind(sess, item, muted_min)


def process_sessions(sessions, should_stop=lambda: False):
    """逐一處理每間教室；任何一間出錯都不會影響其他教室"""
    for s in list(sessions.values()):
        if should_stop():
            break
        try:
            leave = dt.timedelta(minutes=T("leave_after_end_minutes", 2))
            if s.page and now() > s.end + leave:
                close_room(s)
                s.flags.add("done")
                log("下課離開教室", s)
                continue
            if getattr(s, "pause_until", None) and now() < s.pause_until:
                continue
            check(s)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            if should_stop():
                break
            print(f"[{now():%H:%M:%S}] {s.label} 發生錯誤（會自動重試）：{e}", flush=True)
            try:
                dead = s.page is not None and s.page.is_closed()
            except Exception:
                dead = True
            if dead:  # 視窗已經被關掉或瀏覽器當掉：清掉，稍後自動重新進入
                close_room(s)
                s.joined_at = None
                s.rejoin_at = now() + dt.timedelta(seconds=20)


def close_all_rooms(sessions):
    for s in list(sessions.values()):
        try:
            close_room(s)
        except Exception:
            pass


def run():
    global PW
    keep_awake()
    sessions = {}
    captured = []
    last_refresh = 0
    with sync_playwright() as p:
        PW = p
        ctx = open_browser(p)

        def intercept(route):  # 攔下 zoom.us/j/ 連結，不讓它開啟 Zoom 桌面版
            captured.append(route.request.url)
            route.abort()

        ctx.route(re.compile(r"https?://[\w.-]*zoom\.us/(j|s|w)/\d+"), intercept)
        sched = ctx.pages[0] if ctx.pages else ctx.new_page()
        print("督課助手已啟動，按 Ctrl+C 結束。")
        print("（請不要關閉這個視窗和瀏覽器；開課前 20 分鐘程式會自動點 ENTER 進教室）")
        while True:
            try:
                if sched.is_closed():  # 學管看課表的視窗被關掉：自動重開
                    try:
                        sched = ctx.new_page()
                    except Exception:
                        ctx = open_browser(p)
                        ctx.route(re.compile(r"https?://[\w.-]*zoom\.us/(j|s|w)/\d+"), intercept)
                        sched = ctx.pages[0] if ctx.pages else ctx.new_page()
                    print(f"[{now():%H:%M:%S}] 學管看課表的視窗被關閉，已自動重新開啟")
                    last_refresh = 0
                keep_awake()
                waiting_login = on_login_page(sched)
                if time.time() - last_refresh >= 60 or (CFG.get("_flags") and "login" in CFG["_flags"]
                                                         and not waiting_login):
                    last_refresh = time.time()
                    refresh_schedule(ctx, sched, sessions, captured)
                process_sessions(sessions)
                wait_s = 5 if "login" in CFG.get("_flags", set()) else T("check_interval_seconds", 30)
                sched.wait_for_timeout(int(wait_s * 1000))
            except KeyboardInterrupt:
                break
            except Exception as e:
                print(f"[{now():%H:%M:%S}] 發生錯誤（會自動重試）：{e}")
                time.sleep(10)
        close_all_rooms(sessions)
        ctx.close()


def status(msg):
    """狀態有變化時才印出，避免洗版"""
    if CFG.get("_status") != msg:
        CFG["_status"] = msg
        print(f"[{now():%H:%M:%S}] {msg}", flush=True)


def on_login_page(page):
    """畫面上有密碼欄位，就當作是登入頁"""
    for fr in frames(page):
        try:
            pw = fr.locator("input[type='password']")
            if pw.count() and pw.first.is_visible():
                return True
        except Exception:
            continue
    return False


def get_ignored_keys():
    """取得今天已忽略的課程 key 集合（隔天自動清空）"""
    today = f"{now():%Y%m%d}"
    box = CFG.get("_ignored")
    if not isinstance(box, dict) or box.get("date") != today:
        box = {"date": today, "keys": set()}
        CFG["_ignored"] = box
    return box["keys"]


def is_ignored(key):
    return key in get_ignored_keys()


def set_ignored(key, ignore=True, sessions=None):
    """忽略或恢復指定課程（僅限今天有效）。忽略時順便關閉該堂 Zoom 視窗。"""
    keys = get_ignored_keys()
    if ignore:
        keys.add(key)
        if sessions and key in sessions:
            s = sessions[key]
            try:
                if s.page:
                    s.page.close()
            except Exception:
                pass
            s.page = None
            s.flags.add("ignored")
    else:
        keys.discard(key)
        if sessions and key in sessions:
            sessions[key].flags.discard("ignored")


def refresh_schedule(ctx, sched, sessions, captured):
    # 停在登入頁時不要重新整理，以免把使用者正在輸入的帳號密碼洗掉
    if on_login_page(sched):
        CFG.setdefault("_flags", set()).add("login")
        status("請在瀏覽器的登入頁登入學管系統，登入後程式會自動繼續（不用重新開程式）")
        try:
            sched.bring_to_front()
        except Exception:
            pass
        return
    fr, res = read_schedule(sched)
    if not res:
        if on_login_page(sched):
            status("請在瀏覽器的登入頁登入學管系統，登入後程式會自動繼續（不用重新開程式）")
            try:
                sched.bring_to_front()
            except Exception:
                pass
            if "login" not in CFG.setdefault("_flags", set()):
                CFG["_flags"].add("login")
                alert("需要登入學管系統", "請在督課助手開啟的瀏覽器登入，登入後會自動繼續")
        else:
            status(f"✗ 找不到看課表（目前頁面：{sched.url}）。請確認「我的最愛」裡有「★線上真人看課」，"
                   f"或在 config.yaml 的 schedule_menu 填入選單上的文字")
        return
    CFG.setdefault("_flags", set()).discard("login")
    before = dt.timedelta(minutes=T("join_before_minutes", 20))
    all_rows = rows_to_classes(res, use_branch=False)
    mine = rows_to_classes(res)
    ignored = get_ignored_keys()
    todo = [c for c in mine if to_dt(c["end"]) > now()
            and f"{c['start']}|{c['teacher']}|{c['title'][:40]}" not in ignored
            and not (sessions.get(f"{c['start']}|{c['teacher']}|{c['title'][:40]}") or Session(c)).page]
    if not all_rows:
        status("看課表讀取成功，今天沒有課程")
    elif not mine:
        status(f"看課表有 {len(all_rows)} 堂課，但都不屬於 config.yaml 設定的分校 "
               f"{(CFG.get('system') or {}).get('branches')}，請檢查 branches")
    elif not todo:
        status(f"看課表讀取成功，督課中 {sum(1 for x in sessions.values() if x.page)} 堂，沒有待進入的課程")
    else:
        nxt = min(todo, key=lambda c: to_dt(c["start"]))
        go = to_dt(nxt["start"]) - before
        if now() < go:
            status(f"看課表讀取成功：今天 {len(mine)} 堂課。下一堂 {nxt['start']} {nxt['teacher']}，"
                   f"{go:%H:%M} 開始自動點 ENTER 進教室，在那之前請讓程式開著等待")
        elif not re.search("enter", nxt["html"], re.I):
            status(f"已到進教室時間，但 {nxt['start']} {nxt['teacher']} 那一列還沒有 ENTER，每分鐘重新檢查")
    for c in mine:
        ckey = f"{c['start']}|{c['teacher']}|{c['title'][:40]}"
        if ckey in ignored:
            continue
        s = sessions.get(ckey) or Session(c)
        if s.page or "done" in s.flags or not (s.start - before <= now() < s.end):
            continue
        if s.rejoin_at and now() < s.rejoin_at:
            continue
        if not s.link:  # 程式中途重開過：沿用今天已經取得的 Zoom 連結，不要重複點 ENTER 又建立新會議
            cached = load_link(s.key)
            if cached:
                s.link, s.link_cached = cached, True
        if s.link:
            z, from_enter = s.link, False
        else:
            tries = ENTER_TRIES.get(s.key, 0)
            if tries >= 3:
                continue
            z, from_enter = get_zoom_link(ctx, fr, c["idx"], captured), True
        if z == NO_LINK:
            ENTER_TRIES[s.key] = tries + 1
            status(f"已點 ENTER 但抓不到 Zoom 連結（第 {tries + 1} 次），除錯紀錄已存到 logs 資料夾")
            if tries + 1 == 3:
                alert("無法開啟 Zoom",
                      f"{s.label}｜點了 ENTER 但抓不到 Zoom 連結，請把 logs 資料夾的 enter_debug 檔案交給維護人員")
                log("無法開啟 Zoom", s, "點了 ENTER 但抓不到 Zoom 連結")
            fr, res = read_schedule(sched)
            if not res:
                return
            continue
        if not z:
            # ENTER 還沒出現，下一輪再試；上課時間到了還進不去就通知
            if now() >= s.start and s.key not in MISSED:
                MISSED.add(s.key)
                alert("上課時間到，無法進入教室",
                      f"{s.label}｜看課表上的 ENTER 未出現或抓不到 Zoom 連結，無法確認老師是否上線")
                log("無法進入教室", s, "ENTER 未出現或抓不到 Zoom 連結")
            continue
        mid, s.pwd = z
        if from_enter:
            s.link, s.link_cached = z, False
            save_link(s.key, z)
        sessions[s.key] = s
        try:
            s.ctx, s.page = open_room(s)  # 每堂課一個獨立的瀏覽器視窗
            s.page.goto(zoom_join_url(mid, s.pwd), wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"[{now():%H:%M:%S}] 開啟教室視窗失敗，稍後重試：{e}", flush=True)
            close_room(s)
            s.rejoin_at = now() + dt.timedelta(seconds=30)
            continue
        s.nav_first = s.nav_first or now()
        s.nav_at = now()
        log("點擊 ENTER，進入 Zoom" if from_enter else "沿用既有連結，進入 Zoom", s, f"會議 {mid}")
        if from_enter:
            # 點 ENTER 可能讓看課表頁面跳走，重新讀取一次
            fr, res = read_schedule(sched)
            if not res:
                return


# ───────────────────────── 其他指令 ─────────────────────────
def cmd_login():
    with sync_playwright() as p:
        ctx = open_browser(p)
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        pg.goto(CFG["system"]["schedule_url"])
        wait_input(ctx, "請在瀏覽器登入學管系統，看到「線上真人看課表」後回到這裡按 Enter…")
        ctx.close()
    print("登入狀態已儲存。之後執行 run 就會沿用。")


def cmd_inspect():
    with sync_playwright() as p:
        ctx = open_browser(p)
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        fr, res = read_schedule(pg)
        if not res:
            print("✗ 讀不到看課表：請先執行 login，或確認 config.yaml 的 schedule_url")
        else:
            print("欄位：", res["headers"])
            for c in rows_to_classes(res):
                has_enter = bool(re.search("enter", c["html"], re.I))
                links = [m.group(0) for m in ZOOM_URL_RE.finditer(c["html"])]
                print(f"  {c['start']}-{c['end']} {c['teacher']} {c['title'][:30]}"
                      f"｜ENTER：{'有' if has_enter else '尚未出現'}"
                      + (f"｜連結：{links[0]}" if links else ""))
            (BASE / "logs").mkdir(exist_ok=True)
            (BASE / "logs" / "schedule_debug.html").write_text(
                "\n".join(r["html"] for r in res["rows"]), encoding="utf-8")
            print("已把表格原始碼存到 logs/schedule_debug.html（調整程式用）")
            ready = [c for c in rows_to_classes(res) if re.search("enter", c["html"], re.I)]
            if ready and wait_input(ctx, "\n要測試點 ENTER 並開啟 Zoom 網頁版嗎？(y/n) ").strip().lower() == "y":
                captured = []
                ctx.route(re.compile(r"https?://[\w.-]*zoom\.us/(j|s|w)/\d+"),
                          lambda r: (captured.append(r.request.url), r.abort()))
                z = get_zoom_link(ctx, fr, ready[0]["idx"], captured)
                if z in (None, NO_LINK):
                    print("✗ 點了 ENTER 但抓不到 Zoom 連結。請把 logs 資料夾裡最新的 enter_debug 檔案交給維護人員。")
                else:
                    print(f"✓ 抓到 Zoom 會議 {z[0]}，正在用網頁版開啟…")
                    zp = ctx.new_page()
                    zp.goto(zoom_join_url(*z))
                    for _ in range(30):
                        if in_meeting(zp):
                            print("✓ 已成功進入 Zoom 教室")
                            break
                        advance_join(zp, z[1])
                        zp.wait_for_timeout(2000)
                    else:
                        print("✗ 60 秒內沒有進入教室，請截圖 Zoom 分頁的畫面交給維護人員")
        wait_input(ctx, "按 Enter 關閉…")
        ctx.close()


def cmd_test_zoom(link, teacher="", chat=False):
    z = parse_zoom(link)
    if not z:
        print("看不懂這個 Zoom 連結")
        return
    with sync_playwright() as p:
        ctx = open_browser(p)
        pg = ctx.new_page()
        pg.goto(zoom_join_url(*z))
        print("進入中…（若需要，請在瀏覽器手動完成剩下的步驟）")
        while not in_meeting(pg):
            advance_join(pg, z[1])
            pg.wait_for_timeout(2000)
        print("已進入會議，每 10 秒顯示一次參與者麥克風狀態，Ctrl+C 結束")
        sent = False
        try:
            while True:
                items = read_participants(pg)
                print(f"\n[{now():%H:%M:%S}] 參與者 {len(items)} 位")
                for it in items:
                    print(f"  {mic_state(it):6}  {zoom_name_of(it)}  ｜{it['label'][:80]}")
                sh, who = share_state(pg)
                print(f"  → 分享畫面：{'分享中 ' + who if sh else '沒有人分享'}")
                if teacher:
                    it, how = find_teacher(items, teacher)
                    way = {"name": "名字比對", "host": "改看主持人"}.get(how, "")
                    print(f"  → 老師「{teacher}」：{mic_state(it) if it else '找不到'}"
                          + (f"（{way}：{zoom_name_of(it)}）" if it else ""))
                    if chat and it and not sent:
                        ok = send_private_chat(pg, zoom_name_of(it), "（測試）督課助手私訊測試")
                        print("  → 私訊測試：", "成功" if ok else "失敗")
                        sent = True
                pg.wait_for_timeout(10000)
        except KeyboardInterrupt:
            pass
        ctx.close()


def cmd_test_rooms(links, teacher="", chat=False):
    """同時開多間測試教室（每間獨立視窗），檢查：能不能同時進入、讀得到名單、私訊是否成功"""
    global PW
    zs = [(l, parse_zoom(l)) for l in links]
    for l, z in zs:
        if not z:
            print(f"看不懂這個 Zoom 連結：{l}")
            return
    with sync_playwright() as p:
        PW = p
        rooms = []
        for i, (l, z) in enumerate(zs, 1):
            now0 = now()
            s = Session({"start": f"{now0:%H:%M}", "end": f"{now0:%H:%M}", "teacher": teacher or "測試", "title": f"測試教室{i}"})
            s.key = f"test{i}"
            s.pwd, s.link = z[1], z
            s.ctx, s.page = open_room(s)
            s.page.goto(zoom_join_url(*z), wait_until="domcontentloaded", timeout=60000)
            rooms.append(s)
            print(f"[教室{i}] 已開啟視窗，會議 {z[0]}")
        joined = set()
        for _ in range(45):  # 最多約 90 秒
            for i, s in enumerate(rooms, 1):
                if i in joined:
                    continue
                if in_meeting(s.page):
                    joined.add(i)
                    print(f"[教室{i}] ✓ 已進入")
                else:
                    advance_join(s.page, s.pwd)
            if len(joined) == len(rooms):
                break
            rooms[0].page.wait_for_timeout(2000)
        for i in range(1, len(rooms) + 1):
            if i not in joined:
                print(f"[教室{i}] ✗ 90 秒內沒有進入（截圖：logs\\{save_join_debug(rooms[i-1].page, '')}）")
        print(f"\n同時進入結果：{len(joined)} / {len(rooms)} 間成功")
        sent = set()
        print("每 10 秒顯示一次各教室狀態，Ctrl+C 結束\n")
        try:
            while True:
                for i, s in enumerate(rooms, 1):
                    if i not in joined or s.page.is_closed():
                        continue
                    items = read_participants(s.page)
                    print(f"[{now():%H:%M:%S}] 教室{i} 參與者 {len(items)} 位："
                          + "、".join(f"「{zoom_name_of(x) or x['text'][:15]}」" for x in items))
                    if not getattr(s, "dumped_test", False) and items:  # 每間存一份原始資料，查多出來的是哪一筆
                        s.dumped_test = True
                        try:
                            (BASE / "logs").mkdir(exist_ok=True)
                            with open(BASE / "logs" / f"participants_test{i}_{now():%H%M%S}.txt", "w", encoding="utf-8") as fh:
                                for x in items:
                                    fh.write(f"【名字】{zoom_name_of(x)}\n【標籤】{x['label']}\n【文字】{x['text']}\n"
                                             f"【原始碼】{x['html'][:1500]}\n\n")
                        except Exception:
                            pass
                    it, how = find_teacher(items, teacher) if items else (None, None)
                    if not it:
                        host = find_host(items) if items else None
                        it = host
                    if it:
                        print(f"   老師/主持人：{zoom_name_of(it)}｜{mic_state(it)}")
                        s.joined_at = s.joined_at or now()
                        s.teacher_key = zoom_name_of(it)
                        s.last_state = mic_state(it)
                        s.test_probe = True
                        if chat and i not in sent:
                            ok = send_private_chat(s.page, zoom_name_of(it), "（測試）督課助手私訊測試")
                            print(f"   私訊測試：{'成功' if ok else '失敗（logs 內有畫面與選單紀錄）'}")
                            sent.add(i)
                    else:
                        print("   找不到老師／主持人")
                sample_rooms({str(i): s for i, s in enumerate(rooms)})  # 與正式督課相同：每輪只取樣一次
                rooms[0].page.wait_for_timeout(10000)
                for i, s in enumerate(rooms, 1):
                    if getattr(s, "test_probe", False) and s.last_state == ON:
                        ago = (now() - s.last_sound_at).total_seconds() if s.last_sound_at else None
                        print(f"   教室{i} 麥克風音量等級：{getattr(s, 'last_level', '?')}"
                              f"（安靜時 {getattr(s, 'min_level', '?')}）｜聲音訊號："
                              + (f"{ago:.0f} 秒前偵測到" if ago is not None else "尚未偵測到"))
        except KeyboardInterrupt:
            pass
        for s in rooms:
            close_room(s)


def main():
    global CFG
    CFG = load_config()
    url = (CFG.get("system") or {}).get("schedule_url", "")
    if not str(url).startswith("http") and (not sys.argv[1:] or sys.argv[1] in ("run", "login", "inspect")):
        print("✗ config.yaml 的 schedule_url 還沒填入看課表網址（要以 http 開頭）。")
        print("  請用記事本打開 config.yaml 填好後再執行。")
        return
    a = sys.argv[1:]
    if not a or a[0] == "run":
        run()
    elif a[0] == "test-alert":
        print("送出一則測試通知：應該會聽到提示音，並跳出提醒視窗與右下角通知…")
        alert("測試通知", "這是督課助手的測試通知。看到這個視窗代表通知功能正常。")
        time.sleep(8)
        print("測試完成。若沒有看到提醒視窗，請截圖這個黑色視窗給維護人員。")
    elif a[0] == "install":
        print("✓ 元件都已安裝完成，可以進行下一步。")
    elif a[0] == "login":
        cmd_login()
    elif a[0] == "inspect":
        cmd_inspect()
    elif a[0] == "test-zoom" and len(a) >= 2:
        rest = [x for x in a[2:] if x != "--chat"]
        cmd_test_zoom(a[1], rest[0] if rest else "", "--chat" in a)
    elif a[0] == "test-rooms-ask":  # 給「測試多教室.bat」用：中文提示放在這裡（bat 裡放中文會讓 cmd 讀錯行）
        print("=== 督課助手：多教室同時進入測試 ===")
        print("請先關閉督課助手。這個測試會同時開好幾間 Zoom 測試教室（每間獨立視窗）。")
        print("請先自己開 2 個以上的 Zoom 測試會議，把「邀請連結」貼在下面（用空白分隔，可貼多個）。\n")
        try:
            links = [x for x in re.split(r"\s+", input("Zoom 連結：").strip()) if x.startswith("http")]
            chat = input("要順便測試私訊主持人嗎？(y/n)：").strip().lower() == "y"
        except EOFError:
            return
        if len(links) < 1:
            print("✗ 沒有讀到 Zoom 連結（要以 http 開頭）。")
            return
        cmd_test_rooms(links, "", chat)
    elif a[0] == "test-rooms" and len(a) >= 3:
        links = [x for x in a[1:] if x.startswith("http")]
        rest = [x for x in a[1:] if not x.startswith("http") and x != "--chat"]
        cmd_test_rooms(links, rest[0] if rest else "", "--chat" in a)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
