"""Observe and control the two game/script pairs on the owner profile."""
import re
import shlex
import time


class TaskError(RuntimeError):
    pass


def elapsed_seconds(value):
    match = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d{2})", value)
    if not match:
        return None
    days, hours, minutes, seconds = (int(v or 0) for v in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def process_table(text):
    lines = text.splitlines()
    if not lines or lines[0].split() != ["PID", "ELAPSED", "NAME"]:
        raise TaskError("读取手机进程状态失败")
    result = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        fields = line.split(maxsplit=2)
        if len(fields) != 3 or not fields[0].isdigit():
            raise TaskError("手机进程列表不完整，无法确认应用已退出")
        _, elapsed, name = fields
        result.setdefault(name.split(":", 1)[0], {})[name] = elapsed_seconds(elapsed)
    return result


def component_name(name):
    pkg, _, cls = name.partition("/")
    return pkg, pkg + cls if cls.startswith(".") else cls


def foreground_service(text, pkg, expected=None):
    for record in re.split(r"(?m)^[ \t]*\* ServiceRecord\{", text)[1:]:
        header, _, body = record.partition("\n")
        match = re.search(r"\bu0 ([^\s}]+)\}", header)
        if not match:
            continue
        service = component_name(match.group(1))
        if service[0] != pkg or (expected and service != component_name(expected)):
            continue
        if ("app=ProcessRecord{" in body and "startRequested=true" in body
                and re.search(r"(?m)^[ \t]*isForeground=true\b", body)):
            channel = re.search(r"isForeground=true[^\n]*\bNotification\(channel=([^\s,)]+)", body)
            return channel.group(1) if channel else ""
    return None


def notification_progress(text, channels, now):
    """Only read active notifications from the runner's foreground-service channel."""
    marker = re.search(r"(?m)^\s*Notification List:[ \t]*$", text)
    if not marker:
        return {}
    active = re.split(r"(?m)^\s*(?:Enqueued Notification List|Snoozed Notifications|Notification Archive|Historical notifications):",
                      text[marker.end():], maxsplit=1)[0]
    result = {}
    for record in re.split(r"(?m)^[ \t]*NotificationRecord\(", active)[1:]:
        heading = record.splitlines()[0]
        match = re.search(r"\bpkg=([^\s)]+)", heading)
        if not match:
            continue
        pkg = match.group(1)
        channel = channels.get(pkg)
        if not channel or not re.search(r"\bchannel=" + re.escape(channel) + r"(?=[\s,)])", record):
            continue
        phrase = re.search(r"(?m)^\s*android\.text=(?:String|SpannableString) \(([^\r\n]*)\)\s*$", record)
        count = re.search(r"\bandroid\.progress=Integer \((\d+)\)", record)
        total = re.search(r"\bandroid\.progressMax=Integer \((\d+)\)", record)
        detail = phrase.group(1).strip()[:120] if phrase else ""
        if count and total and not re.search(r"\bandroid\.progressIndeterminate=Boolean \(true\)", record):
            done, size = int(count.group(1)), int(total.group(1))
            if 0 <= done <= size and size:
                detail = (detail + " · " if detail else "") + f"进度 {done}/{size}"
        started = re.search(r"\bmCreationTimeMs=(\d+)", record)
        since = int(started.group(1)) / 1000 if started else None
        if since is not None and not 0 < since <= now:
            since = None
        if detail or since:
            result[pkg] = (detail, since)
    return result


class GameTasks:
    START_TIMEOUT = 70

    def __init__(self, games, adb, foreground, prepare_helper, lock, clock=time.time):
        self.games = {g["id"]: g for g in games}
        self.adb = adb
        self.foreground = foreground
        self.prepare_helper = prepare_helper
        self.lock = lock
        self.clock = clock
        self.starts = {}

    def _shell(self, *args, timeout=7, error="读取手机状态失败"):
        rc, out, err = self.adb("shell", *args, timeout=timeout)
        if rc or re.search(rb"(?:^|\n)\s*(?:Error\b|Exception occurred|SecurityException|Permission Denial)", out + b"\n" + err):
            raise TaskError(error)
        return out.decode("utf-8", "replace")

    def _processes(self):
        return process_table(self._shell("ps", "-A", "-o", "PID,ELAPSED,NAME", error="读不到手机进程，请检查连接"))

    def _owner(self):
        if self._shell("am", "get-current-user").strip() != "0":
            raise TaskError("手机不在主用户下，本次未操作")

    def _unlocked(self):
        policy = self._shell("dumpsys", "window", "policy")
        delegate = policy.rsplit("KeyguardServiceDelegate", 1)[-1] if "KeyguardServiceDelegate" in policy else ""
        match = re.search(r"(?m)^[ \t]+showing=(true|false)\b", delegate)
        if not match:
            raise TaskError("无法确认手机是否解锁，本次未启动")
        if match.group(1) == "true":
            secure = re.search(r"(?m)^[ \t]+secure=(true|false)\b", delegate)
            if secure and secure.group(1) == "false":
                self._shell("wm", "dismiss-keyguard", error="关闭无密码锁屏失败")
                for _ in range(8):
                    policy = self._shell("dumpsys", "window", "policy")
                    delegate = policy.rsplit("KeyguardServiceDelegate", 1)[-1]
                    if re.search(r"(?m)^[ \t]+showing=false\b", delegate):
                        return
                    time.sleep(0.2)
            raise TaskError("手机已锁屏，请先解锁再启动")

    def _inspect(self, fg, with_progress):
        running = self._processes()
        channel_by_helper = {}
        for game in self.games.values():
            helper = game["helper"]
            if helper in running:
                active = self._shell("dumpsys", "activity", "services", helper)
                channel = foreground_service(active, helper, game.get("runner"))
                if channel is not None:
                    channel_by_helper[helper] = channel
        now = self.clock()
        progress = {}
        if with_progress and any(channel_by_helper.values()):
            try:
                notifications = self._shell("dumpsys", "notification", "--noredact", timeout=6)
                progress = notification_progress(notifications, channel_by_helper, now)
            except TaskError:
                pass  # Notification data is optional; process checks are not.
        states = {}
        for gid, game in self.games.items():
            package, helper, helper_name = game["pkg"], game["helper"], game["helper_name"]
            has_game = package in running
            has_service = helper in channel_by_helper
            helper_open = helper in running and fg == helper
            session = self.starts.get(gid)
            active = has_game or has_service or helper_open
            if session and not active and now - session["since"] >= self.START_TIMEOUT:
                self.starts.pop(gid, None)
                session = None
            note, service_since = progress.get(helper, ("", None))
            since = session["since"] if session else None
            source = session["source"] if session else None
            if has_game:
                in_front = fg == package
                label = "游戏前台" if in_front else "游戏已打开"
                detail = note or (f"{helper_name}脚本服务在线" if has_service else f"{helper_name}未上报脚本步骤")
                if since is None:
                    lifetime = running[package].get(package)
                    since = now - lifetime if lifetime is not None else None
                phase = "running"
            elif has_service:
                label = "脚本运行中" if game.get("runner") else "脚本服务在线"
                detail = note or f"{helper_name}未上报具体步骤"
                if since is None:
                    since = service_since
                phase = "running"
            elif session or helper_open:
                label = "启动中" if session else "脚本工具已打开"
                detail = f"等待{helper_name}打开游戏"
                phase = "starting"
            else:
                label, detail, phase = "未运行", "", "idle"
            states[gid] = {"running": phase in ("running", "starting"), "phase": phase,
                           "label": label, "detail": detail, "since": since, "source": source}
        return states

    def snapshot(self, fg):
        with self.lock:
            try:
                return self._inspect(fg, with_progress=True)
            except TaskError:
                return {g: {"running": False, "phase": "unknown", "label": "状态未知",
                            "detail": "暂时读不到手机状态", "since": None, "source": None} for g in self.games}

    def active_games(self):
        with self.lock:
            return {g for g, s in self._inspect(self.foreground(), with_progress=False).items() if s["running"]}

    def _stop_apps(self, gid):
        game = self.games[gid]
        # Stop the runner first so it cannot relaunch the game during a switch.
        apps = tuple(dict.fromkeys((game["helper"], game["pkg"])))
        stop_error = None
        for app in apps:
            try:
                self._shell("am", "force-stop", "--user", "0", app, timeout=10,
                            error=f"关闭{game['helper_name']}或{game['name']}失败")
            except TaskError as exc:
                stop_error = exc
        if stop_error:
            raise stop_error
        for _ in range(12):
            processes = self._processes()
            if not any(app in processes for app in apps):
                return
            time.sleep(0.25)
        remaining = [app for app in apps if app in processes]
        raise TaskError(f"没能确认{game['name']}和{game['helper_name']}已完全退出（仍有进程：{', '.join(remaining)}）")

    def stop(self, gid):
        with self.lock:
            self._owner()
            self._stop_apps(gid)
            self.starts.pop(gid, None)

    def clean_and_lock(self, after_stop=None):
        """Stop only managed game/helper pairs before requesting Android sleep."""
        with self.lock:
            self._owner()
            for gid in self.games:
                self._stop_apps(gid)
                self.starts.pop(gid, None)
                if after_stop:
                    after_stop(gid)
            self._shell("svc", "power", "stayon", "false", error="游戏后台已清理，但关闭常亮失败，未锁屏")
            self._shell("input", "keyevent", "KEYCODE_SLEEP", error="游戏后台已清理，但锁屏指令失败")
            for _ in range(8):
                power = self._shell("dumpsys", "power", error="游戏后台已清理，但无法确认休眠状态")
                policy = self._shell("dumpsys", "window", "policy", error="游戏后台已清理，但无法确认锁屏状态")
                delegate = policy.rsplit("KeyguardServiceDelegate", 1)[-1] if "KeyguardServiceDelegate" in policy else ""
                asleep = re.search(r"mWakefulness=(?:Asleep|Dozing)\b", power)
                locked = re.search(r"(?m)^[ \t]+showing=true\b", delegate)
                if asleep and locked:
                    return
                time.sleep(0.25)
            raise TaskError("游戏后台已清理并发送息屏指令，但未能确认锁屏；请检查手机锁屏设置")

    def _switch_from_active(self, target_gid, active, before_switch=None):
        for gid in self.games:
            if gid == target_gid or gid not in active:
                continue
            self._stop_apps(gid)
            self.starts.pop(gid, None)
            if before_switch:
                before_switch(gid)

    def start(self, gid, source, before_launch=None, switch_running=False, expected_active=None):
        with self.lock:
            game = self.games[gid]
            if game.get("requires_uri") and not game.get("uri"):
                raise TaskError("请先设置 GAMEPANEL_KIHAN_URI 为自己手机上的脚本快捷方式")
            self._owner()
            active = self.active_games()
            if expected_active is not None and active - {gid} != set(expected_active):
                raise TaskError("运行状态已变化，请刷新后重新确认切换")
            if gid in active:
                raise TaskError(f"{game['name']}已在运行，再点卡片可关闭")
            if active and not switch_running:
                names = "、".join(g["name"] for g in self.games.values() if g["id"] in active)
                raise TaskError(f"请先停止正在运行的{names}")
            self._shell("input", "keyevent", "KEYCODE_WAKEUP", error="唤醒手机失败")
            self._unlocked()
            # Restart this helper/game pair even when no active session was detected.
            # A background helper process can retain a previous script cursor while
            # _inspect correctly reports the game itself as idle.
            self._stop_apps(gid)
            self.starts.pop(gid, None)
            error = self.prepare_helper(game)
            if error:
                raise TaskError(error)
            stopped = [self.games[old_gid]["name"] for old_gid in self.games
                       if old_gid != gid and old_gid in active]
            self._switch_from_active(gid, active, before_launch if switch_running else None)
            # Recheck after force-stop: never start over an unconfirmed process.
            remaining = self.active_games()
            if remaining:
                names = "、".join(g["name"] for g in self.games.values() if g["id"] in remaining)
                raise TaskError(f"已停止原任务，但仍检测到{names}在运行；未启动{game['name']}")
            self._unlocked()
            if before_launch:
                before_launch(gid)
            cmd = ["am", "start", "--user", "0"]
            if game.get("uri"):
                cmd += ["-a", "android.intent.action.VIEW", "-d", game["uri"]]
            else:
                # Purple Peacock itself controls its countdown and game launch.
                cmd += ["-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER"]
            self._shell(shlex.join([*cmd, "-n", game["comp"]]), timeout=20,
                        error=f"没能启动{game['helper_name']}，请检查手机上的应用")
            self.starts[gid] = {"since": self.clock(), "source": source}
            return stopped
