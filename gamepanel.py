#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手机游戏云控面板：一键启动游戏 + 实时画面 + 远程点按。仅标准库 + PIL。"""
import hashlib, hmac, io, json, os, re, shlex, sqlite3, ssl, subprocess, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from PIL import Image
from game_schedule import GameSchedule, ScheduleError
from game_tasks import GameTasks, TaskError
from phone_display import DisplayError, PhoneDisplay
from run_log import RunLog
from coc_progress import CATEGORIES as COC_CATEGORIES, STORE as COC_STORE, MAX_PAYLOAD as COC_MAX_PAYLOAD

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, ".token")
PORT = int(os.getenv("GAMEPANEL_PORT", "5710"))
HOST = os.getenv("GAMEPANEL_HOST", "127.0.0.1")
SERIAL = os.getenv("GAMEPANEL_SERIAL", "")
ADB = os.getenv("GAMEPANEL_ADB", "adb")
PHONE_DISPLAY = PhoneDisplay(ADB, os.getenv("GAMEPANEL_SCREEN_SERIAL", SERIAL))
JPEG_W = int(os.getenv("GAMEPANEL_JPEG_W", "720"))
JPEG_Q = int(os.getenv("GAMEPANEL_JPEG_Q", "62"))

GAMES = [
    {"id": "kihan", "name": "火影忍者", "icon": "🥷", "pkg": "com.tencent.KiHan",
     "act": "com.tencent.KiHan/.MainActivity", "color": "#f0a020",
     "uri": os.getenv("GAMEPANEL_KIHAN_URI", ""), "requires_uri": True,
     "comp": "com.zdanjian.zdanjian/.activities.start.StartActivity",
     "helper": "com.zdanjian.zdanjian", "helper_name": "自动精灵",
     "a11y": ".accessibility.ZDAccessibilityServer",
     "runner": "com.zdanjian.zdanjian/.services.play_panel.RunScriptService"},
    {"id": "coc", "name": "部落冲突", "icon": "🏰", "pkg": "com.tencent.tmgp.supercell.clashofclans",
     "act": "com.tencent.tmgp.supercell.clashofclans/com.supercell.titan.tencent.GameAppTencent",
     "color": "#2e9e4f", "comp": "com.coc.zkqcode/.MainActivity",
     "helper": "com.coc.zkqcode", "helper_name": "紫孔雀",
     "a11y": ".core.system.accessibility.MyAccessibilityService"},
]
GAME_BY_ID = {g["id"]: g for g in GAMES}
GAME_BY_PKG = {g["pkg"]: g for g in GAMES}


def token():
    if os.path.exists(TOKEN_FILE):
        return open(TOKEN_FILE).read().strip()
    t = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
    with open(TOKEN_FILE, "w") as f:
        f.write(t)
    os.chmod(TOKEN_FILE, 0o600)
    return t


def sh(args, timeout=20):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, b"", b"timeout"
    except FileNotFoundError:
        return 127, b"", b"adb not found"


def adb(*args, timeout=20):
    rc, out, err = sh([ADB] + (["-s", SERIAL] if SERIAL else []) + list(args), timeout=timeout)
    return rc, out, err


# ---------------- 脚本启动前恢复已有的无障碍授权 ----------------
ACCESSIBILITY_LOCK = threading.Lock()


def helper_accessibility_bound(pkg, components):
    rc, out, _ = adb("shell", "dumpsys", "activity", "services", pkg, timeout=4)
    if rc:
        return False
    records = re.split(r"(?m)^[ \t]*\* ServiceRecord\{", out.decode("utf-8", "replace"))
    for record in records[1:]:
        title, _, body = record.partition("\n")
        if any(title.strip().endswith(" u0 " + c + "}") for c in components):
            return "app=ProcessRecord{" in body and "received=true hasBound=true" in body
    return False


def ensure_helper_accessibility(game):
    """Android 10 强停会移除脚本授权；仅在下一次启动时补回该应用自己的服务。"""
    pkg, label, cls = game["helper"], game["helper_name"], game["a11y"]
    full = pkg + "/" + pkg + cls
    forms = {full, pkg + "/" + cls}
    with ACCESSIBILITY_LOCK:
        rc, user, _ = adb("shell", "am", "get-current-user", timeout=5)
        if rc or user.strip() != b"0":
            return "没有连上手机主用户，未修改无障碍权限"
        setting = "enabled_accessibility_services"
        settings = ("shell", "settings", "--user", "0")
        read = (*settings, "get", "secure", setting)
        rc, out, _ = adb(*read, timeout=5)
        if rc:
            return "读取手机无障碍权限失败"
        raw = out.decode("utf-8", "replace").strip()
        enabled = [] if raw in ("", "null") else [s for s in raw.split(":") if s]
        if not forms.intersection(enabled):
            if not all(re.fullmatch(r"[A-Za-z0-9_.$]+/[A-Za-z0-9_.$]+", c) for c in enabled):
                return "无障碍配置格式不符，未修改"
            rc, out, _ = adb("shell", "cmd", "package", "query-services", "--brief", "--user", "0",
                             "-a", "android.accessibilityservice.AccessibilityService", "-p", pkg, timeout=5)
            components = {s.strip() for s in out.decode("utf-8", "replace").splitlines()}
            if rc or not forms.intersection(components):
                return f"没找到手机上的{label}无障碍服务"
            value = shlex.quote(":".join([*enabled, full]))
            rc, _, _ = adb(*settings, "put", "secure", setting, value, timeout=5)
            if rc:
                return f"恢复{label}无障碍权限失败"
            rc, out, _ = adb(*read, timeout=5)
            current = set(out.decode("utf-8", "replace").strip().split(":"))
            if rc or not forms.intersection(current) or not set(enabled).issubset(current):
                return f"没能确认{label}无障碍权限已恢复"
        for _ in range(5):
            if helper_accessibility_bound(pkg, forms):
                return None
            time.sleep(0.35)
        return f"{label}无障碍已开启，但服务尚未连上，请稍后再试"


# ---------------- 画面抓取线程 ----------------
class Grabber(threading.Thread):
    daemon = True

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.jpg = None
        self.ts = 0.0
        self.dw = 0
        self.dh = 0
        self.err = ""
        self.interval = 1.0
        self.last_req = 0.0
        self._stop = False

    def stop(self):
        self._stop = True

    def grab(self):
        rc, out, err = adb("exec-out", "screencap", "-p", timeout=15)
        if rc != 0 or not out.startswith(b"\x89PNG"):
            self.err = (err or b"capture failed").decode("utf-8", "ignore")[:200]
            return
        try:
            im = Image.open(io.BytesIO(out)).convert("RGB")
        except Exception as e:  # noqa
            self.err = "decode: %s" % e
            return
        self.dw, self.dh = im.size
        if im.width > JPEG_W:
            im = im.resize((JPEG_W, round(im.height * JPEG_W / im.width)), Image.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=JPEG_Q)
        with self.lock:
            self.jpg = buf.getvalue()
            self.ts = time.time()
            self.err = ""

    def run(self):
        while not self._stop:
            # 没人看画面时歇着，别一直截图占手机 CPU（挂机时尤其重要）
            if time.time() - self.last_req > 15:
                time.sleep(1.5)
                continue
            t0 = time.time()
            self.grab()
            dt = time.time() - t0
            time.sleep(max(0.2, self.interval - dt))

    def get(self, max_age=2.5):
        self.last_req = time.time()
        with self.lock:
            if self.jpg and time.time() - self.ts < max_age:
                return self.jpg
        self.grab()
        with self.lock:
            return self.jpg

    def size(self):
        with self.lock:
            return self.dw, self.dh


GRAB = Grabber()


# ---------------- 状态查询 ----------------
def foreground():
    rc, out, _ = adb("shell", "dumpsys", "activity", "activities", timeout=12)
    if rc != 0:
        return None
    txt = out.decode("utf-8", "ignore")
    for key in ("mResumedActivity", "topResumedActivity", "ResumedActivity", "mFocusedActivity"):
        m = re.search(r"(?m)^[ \t]*" + key + r"\s*[:=][^\n]*?\bu\d+ ([A-Za-z][\w.]*)/[\w.$]+", txt)
        if m:
            return m.group(1)
    return None


def battery():
    rc, out, _ = adb("shell", "dumpsys", "battery", timeout=12)
    if rc != 0:
        return {}
    d = {}
    for line in out.decode("utf-8", "ignore").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip()] = v.strip()
    return {"level": d.get("level"), "charging": d.get("status") in ("2", "5")}


def screen_on():
    rc, out, _ = adb("shell", "dumpsys", "power", timeout=12)
    if rc != 0:
        return None
    return "mWakefulness=Awake" in out.decode("utf-8", "ignore")


def adb_ok():
    rc, out, _ = adb("get-state", timeout=6)
    return rc == 0 and out.strip() == b"device"


STATE_CACHE = {"ts": 0, "data": {}}
STATE_LOCK = threading.Lock()
TASK_LOCK = threading.RLock()
TASKS = GameTasks(GAMES, adb, foreground, ensure_helper_accessibility, TASK_LOCK)
SCHEDULE_WAKE = threading.Event()
RUN_LOG = RunLog(os.getenv("GAMEPANEL_RUN_LOG_DB", os.path.join(HERE, "run-log.sqlite3")))
RUN_PHASES = {}
RUN_PHASE_LOCK = threading.Lock()


def run_event(gid, source, action, tone, message):
    if gid in GAME_BY_ID:
        try:
            RUN_LOG.add(gid, source, action, tone, message)
        except (sqlite3.Error, OSError):
            pass  # The log must not block a game operation or status response.


def run_task_operation(gid, source, action, operation, *args, **kwargs):
    try:
        result = operation(*args, **kwargs)
    except TaskError as exc:
        run_event(gid, source, action, "error", str(exc))
        raise
    except (sqlite3.Error, OSError):
        run_event(gid, source, action, "error", "本次操作未能确认，请查看任务状态。")
        raise
    if action == "start" and result:
        message = "已停止" + "、".join(result) + "及对应脚本，确认进程退出后已启动目标游戏。"
    elif action == "start":
        message = "已发送启动指令，等待手机运行。"
    else:
        message = "已结束游戏和对应脚本进程，已确认其进程退出。"
    run_event(gid, source, action, "ok", message)
    return result


def observe_run_phases(tasks):
    with RUN_PHASE_LOCK:
        for gid, task in tasks.items():
            phase = task.get("phase")
            if phase not in ("starting", "running", "idle"):
                continue
            last = RUN_PHASES.get(gid)
            if phase == last:
                continue
            RUN_PHASES[gid] = phase
            if phase == "running":
                run_event(gid, "device", "state", "ok", "检测到任务正在运行。")
            elif phase == "idle" and last in ("starting", "running"):
                run_event(gid, "device", "state", "info", "检测到任务已经停止。")


def invalidate_state():
    with STATE_LOCK:
        STATE_CACHE["ts"] = 0


def schedule_start(gid):
    try:
        run_task_operation(gid, "schedule", "start", TASKS.start, gid, "schedule")
    finally:
        invalidate_state()


def schedule_stop(gid):
    try:
        run_task_operation(gid, "schedule", "stop", TASKS.stop, gid)
    finally:
        invalidate_state()


SCHEDULE = GameSchedule(os.getenv("GAMEPANEL_SCHEDULE_DB", os.path.join(HERE, "game-schedule.sqlite3")),
                        TASK_LOCK, TASKS.active_games, schedule_start, schedule_stop)


def schedule_snapshot():
    try:
        return {"ok": True, **SCHEDULE.snapshot()}
    except (sqlite3.Error, OSError):
        return {"ok": False, "error": "排班状态暂不可读", "message": "排班状态暂不可读"}


def schedule_worker():
    while True:
        SCHEDULE_WAKE.clear()
        try:
            SCHEDULE.tick()
        except (RuntimeError, sqlite3.Error, OSError):
            # A later tick retries; never stop the panel or guess at unconfirmed state.
            pass
        SCHEDULE_WAKE.wait(15)


def state(force=False):
    with STATE_LOCK:
        if not force and time.time() - STATE_CACHE["ts"] < 2.0:
            return STATE_CACHE["data"]
    fg = foreground()
    g = GAME_BY_PKG.get(fg or "")
    with GRAB.lock:
        dw, dh = GRAB.dw, GRAB.dh
        shot_ts = GRAB.ts
        gerr = GRAB.err
    data = {
        "adb": adb_ok(),
        "foreground": fg,
        "game": g["id"] if g else None,
        "game_name": g["name"] if g else None,
        "battery": battery(),
        "screen_on": screen_on(),
        "physical_screen_on": PHONE_DISPLAY.panel_on(),
        "tasks": TASKS.snapshot(fg),
        "schedule": schedule_snapshot(),
        "screen": [dw, dh],
        "shot_age": round(time.time() - shot_ts, 1) if shot_ts else None,
        "grab_error": gerr,
        "ts": time.time(),
    }
    observe_run_phases(data["tasks"])
    with STATE_LOCK:
        STATE_CACHE["ts"] = time.time()
        STATE_CACHE["data"] = data
    return data


# ---------------- 穿云投屏（云端控制台） ----------------
CP_CFG = os.path.join(HERE, "cp.json")
CP_CACHE = {"ts": 0, "data": None}
CP_LOCK = threading.Lock()


def cp_cfg():
    try:
        with open(CP_CFG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def cp_http(path, method="GET", body=None, token=None, timeout=25):
    cfg = cp_cfg()
    base = (cfg.get("base") or "").rstrip("/")
    if not base:
        raise RuntimeError("云端投屏未配置，请设置 cp.json")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def cp_login():
    cfg = cp_cfg()
    code, raw = cp_http("/api/login", "POST",
                        {"username": cfg.get("user"), "password": cfg.get("pass")})
    if code != 200:
        raise RuntimeError("登录失败 HTTP %s" % code)
    return json.loads(raw.decode())["token"]


def cp_share(force=False):
    """拿到（必要时新建）本机设备的卡密直连链接。"""
    with CP_LOCK:
        if not force and CP_CACHE["data"] and time.time() - CP_CACHE["ts"] < 120:
            return CP_CACHE["data"]
    cfg = cp_cfg()
    device = cfg.get("device")
    if not isinstance(device, str) or not device:
        raise RuntimeError("请在 cp.json 配置投屏设备 ID")
    token = cp_login()
    code, raw = cp_http("/api/share/list?device_id=" + urllib.parse.quote(device), token=token)
    share = None
    if code == 200:
        for it in (json.loads(raw.decode()).get("data") or []):
            if it.get("device_id") == device:
                share = it
                break
    if share is None:
        code, raw = cp_http("/api/share/create", "POST", {"device_id": device}, token=token)
        if code != 200:
            raise RuntimeError("创建分享失败 HTTP %s" % code)
        body = json.loads(raw.decode())
        if body.get("code") not in (0, None):
            raise RuntimeError(body.get("msg") or "创建分享失败")
        d = body.get("data") or {}
        share = {"token_id": d.get("token"), "card_code": d.get("card_code"), "device_id": device}
    base = (cfg.get("base") or "").rstrip("/")
    data = {
        "ok": True,
        "device": device,
        "card_code": share.get("card_code"),
        "share_url": base + "/share?token=" + str(share.get("token_id")),
        "server": base,
    }
    with CP_LOCK:
        CP_CACHE["data"] = data
        CP_CACHE["ts"] = time.time()
    return data


def cp_status():
    try:
        return cp_share()
    except Exception as e:  # noqa
        return {"ok": False, "error": str(e), "device": cp_cfg().get("device")}


# ---------------- HTTP ----------------
def page_html():
    with open(os.path.join(HERE, "page.html"), encoding="utf-8") as f:
        return f.read().replace("__GAMES__", json.dumps(GAMES, ensure_ascii=False)).replace("__TOKEN__", TOKEN)



class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache=False):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _auth(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        k = (q.get("k") or [""])[0]
        if not k and self.headers.get("X-Token"):
            k = self.headers.get("X-Token", "")
        if not hmac.compare_digest(k, TOKEN):
            self._send(403, json.dumps({"error": "bad token"}))
            return None
        return u, q

    def do_GET(self):
        got = self._auth()
        if not got:
            return
        u, q = got
        path = u.path
        if path in ("/", "/index.html"):
            if not (q.get("k") or [""])[0]:
                return self._send(403, json.dumps({"error": "需要在网址后面带 ?k=令牌"}, ensure_ascii=False))
            return self._send(200, page_html(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, json.dumps(state(force=q.get("fresh") == ["1"]), ensure_ascii=False))
        if path == "/api/run-log":
            try:
                return self._send(200, json.dumps({"ok": True, "events": RUN_LOG.recent()}, ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "运行日志暂不可读"}, ensure_ascii=False))
        if path == "/api/schedule":
            result = schedule_snapshot()
            return self._send(200 if result["ok"] else 503, json.dumps(result, ensure_ascii=False))
        if path == "/api/screen.jpg":
            jpg = GRAB.get()
            if not jpg:
                return self._send(503, json.dumps({"error": "no frame"}))
            return self._send(200, jpg, "image/jpeg")
        if path == "/api/cloud":
            return self._send(200, json.dumps(cp_status(), ensure_ascii=False))
        if path == "/api/coc/accounts":
            try:
                return self._send(200, json.dumps(COC_STORE.list_accounts(), ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "账号进度暂不可读"}, ensure_ascii=False))
        if path == "/api/list":
            return self._send(200, json.dumps(GAMES, ensure_ascii=False))
        return self._send(404, json.dumps({"error": "not found"}))

    def _coc_import(self, panel_upload=False):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if self.headers.get("Transfer-Encoding") or not 0 < size <= COC_MAX_PAYLOAD:
            self.close_connection = True
            return self._send(400, json.dumps({"success": False, "error": "请求大小不正确"}, ensure_ascii=False))
        try:
            body = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            return self._send(400, json.dumps({"success": False, "error": "JSON 格式不正确"}, ensure_ascii=False))
        if not isinstance(body, dict):
            return self._send(400, json.dumps({"success": False, "error": "请求必须是 JSON 对象"}, ensure_ascii=False))
        if not panel_upload:
            valid = COC_STORE.authenticate(self.headers.get("X-Auth-Email", ""),
                                           self.headers.get("X-Auth-Password", ""))
            op = body.get("op")
            if op == "check":
                if valid:
                    return self._send(200, json.dumps({"success": True, "message": "验证成功"}, ensure_ascii=False))
                return self._send(200, json.dumps({"success": False, "error": "邮箱或密码错误"}, ensure_ascii=False))
            if not valid:
                return self._send(401, json.dumps({"success": False, "error": "邮箱或密码错误"}, ensure_ascii=False))
            if op != "import":
                return self._send(400, json.dumps({"success": False, "error": "不支持的操作"}, ensure_ascii=False))
        account = body.get("account")
        if panel_upload and (not isinstance(account, dict) or not any(isinstance(account.get(key), list) for _, key in COC_CATEGORIES)):
            return self._send(400, json.dumps({"success": False, "error": "不是部落冲突导出的账号数据，请检查 JSON 文件"}, ensure_ascii=False))
        try:
            result = COC_STORE.import_account(account)
        except ValueError as exc:
            return self._send(400, json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False))
        except (sqlite3.Error, OSError):
            return self._send(503, json.dumps({"success": False, "error": "账号数据保存失败"}, ensure_ascii=False))
        return self._send(200, json.dumps(result, ensure_ascii=False))

    def do_POST(self):
        path_only = urllib.parse.urlparse(self.path).path
        if path_only == "/api/coc":
            return self._coc_import()
        got = self._auth()
        if not got:
            return
        u, q = got
        path = u.path
        if path == "/api/coc/import":
            return self._coc_import(panel_upload=True)
        g = lambda n, d=None: (q.get(n) or [d])[0]
        if path == "/api/schedule":
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            if not 0 < size <= 8192:
                self.close_connection = True
                return self._send(400, json.dumps({"ok": False, "error": "排班请求大小不正确"}, ensure_ascii=False))
            try:
                data = json.loads(self.rfile.read(size))
                result = SCHEDULE.configure(data)
            except (ValueError, UnicodeError) as exc:
                message = str(exc) if isinstance(exc, ScheduleError) else "排班格式不正确"
                return self._send(400, json.dumps({"ok": False, "error": message}, ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "排班保存失败"}, ensure_ascii=False))
            SCHEDULE_WAKE.set()
            invalidate_state()
            return self._send(200, json.dumps({"ok": True, **result}, ensure_ascii=False))
        if path == "/api/launch":
            gid = g("id")
            game = GAME_BY_ID.get(gid)
            if not game:
                return self._send(400, json.dumps({"ok": False, "error": "不认识这个游戏"}, ensure_ascii=False))
            try:
                stopped = run_task_operation(gid, "manual", "start", TASKS.start, gid, "manual",
                                             before_launch=SCHEDULE.manual_stop, switch_running=True,
                                             expected_active=set(filter(None, g("switch_from", "").split(","))))
            except TaskError as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "排班状态不可用，本次未启动"}, ensure_ascii=False))
            finally:
                invalidate_state()
            return self._send(200, json.dumps({"ok": True, "stopped": stopped,
                                              "message": (("已停止" + "、".join(stopped) + "和对应脚本，确认退出后；" if stopped else "")
                                                          + f"正在启动{game['helper_name']}，等待手机运行")}, ensure_ascii=False))
        if path == "/api/tap":
            try:
                x, y = int(g("x")), int(g("y"))
            except (TypeError, ValueError):
                return self._send(400, json.dumps({"error": "bad xy"}))
            rc, out, err = adb("shell", "input", "tap", str(x), str(y), timeout=15)
            return self._send(200, json.dumps({"ok": rc == 0}))
        if path == "/api/swipe":
            try:
                v = [int(g(n)) for n in ("x1", "y1", "x2", "y2")]
            except (TypeError, ValueError):
                return self._send(400, json.dumps({"error": "bad xy"}))
            ms = g("ms", "300")
            rc, out, _ = adb("shell", "input", "swipe", *[str(i) for i in v] + [str(ms)], timeout=20)
            return self._send(200, json.dumps({"ok": rc == 0}))
        if path == "/api/key":
            name = g("name", "back")
            if name in ("panel_off", "wake"):
                on = name == "wake"
                try:
                    PHONE_DISPLAY.change(on)
                except DisplayError as exc:
                    return self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                finally:
                    with STATE_LOCK:
                        STATE_CACHE["ts"] = 0
                return self._send(200, json.dumps({"ok": True, "physical_screen_on": on}))
            code = {"back": "KEYCODE_BACK", "home": "KEYCODE_HOME",
                    "power": "KEYCODE_POWER", "enter": "KEYCODE_ENTER"}.get(name)
            if not code:
                return self._send(400, json.dumps({"error": "bad key"}))
            rc, _, _ = adb("shell", "input", "keyevent", code, timeout=15)
            return self._send(200, json.dumps({"ok": rc == 0}))
        if path == "/api/cloud/refresh":
            CP_CACHE["ts"] = 0
            try:
                return self._send(200, json.dumps(cp_share(force=True), ensure_ascii=False))
            except Exception as e:  # noqa
                return self._send(200, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        if path == "/api/reconnect":
            adb("reconnect", timeout=15)
            adb("wait-for-device", timeout=20)
            return self._send(200, json.dumps({"ok": adb_ok()}))
        if path == "/api/clean-lock":
            try:
                with TASK_LOCK, PHONE_DISPLAY.lock:
                    TASKS.clean_and_lock(after_stop=SCHEDULE.manual_stop)
                    for gid in GAME_BY_ID:
                        run_event(gid, "manual", "stop", "ok", "游戏及脚本后台已清理，手机已锁屏。")
            except TaskError as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "清理锁屏未完成，无法保存停止记录，请检查任务状态"}, ensure_ascii=False))
            finally:
                invalidate_state()
            return self._send(200, json.dumps({"ok": True, "message": "两款游戏及对应脚本已停止，手机已锁屏。"}, ensure_ascii=False))
        if path == "/api/stop":
            gid = g("id")
            game = GAME_BY_ID.get(gid)
            if not game:
                return self._send(400, json.dumps({"ok": False, "error": "不认识这个游戏"}, ensure_ascii=False))
            try:
                with TASK_LOCK:
                    run_task_operation(gid, "manual", "stop", TASKS.stop, gid)
                    SCHEDULE.manual_stop(gid)
            except TaskError as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"ok": False, "error": "游戏已关闭，但无法保存本时段的手动停止记录"}, ensure_ascii=False))
            finally:
                invalidate_state()
            message = f"{game['name']}和{game['helper_name']}已关闭，占用的内存已释放"
            return self._send(200, json.dumps({"ok": True, "message": message}, ensure_ascii=False))
        return self._send(404, json.dumps({"error": "not found"}))


TOKEN = token()


def keepalive():
    """让手机保持常亮，并把 127.0.0.1:PORT 反代到本机（手机浏览器可直接打开）。"""
    port = str(PORT)
    while True:
        try:
            if adb_ok():
                adb("shell", "svc", "power", "stayon", "true", timeout=10)
                rc, out, _ = adb("reverse", "--list", timeout=10)
                if ("tcp:%s" % port).encode() not in out:
                    adb("reverse", "tcp:%s" % port, "tcp:%s" % port, timeout=10)
        except Exception:
            pass
        time.sleep(30)


def main():
    adb("shell", "svc", "power", "stayon", "true", timeout=10)
    adb("reverse", "tcp:%s" % PORT, "tcp:%s" % PORT, timeout=10)
    GRAB.start()
    threading.Thread(target=keepalive, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    threading.Thread(target=schedule_worker, name="game-schedule", daemon=True).start()
    print("游戏云控启动，监听 %s:%d；访问令牌请在本机 .token 文件中查看。" % (HOST, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
