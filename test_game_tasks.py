import shlex
import threading
import unittest
from unittest.mock import Mock, patch

from game_tasks import GameTasks, TaskError, process_table


ELF = "com.zdanjian.zdanjian"
PEACOCK = "com.coc.zkqcode"
NARUTO = "com.tencent.KiHan"
CLASH = "com.tencent.tmgp.supercell.clashofclans"
SERVICE = ELF + "/.services.play_panel.RunScriptService"
LINK = "zdjl://clientcall/zdOpenScript?run=1&filePath=hello.zjs"
GAMES = [
    dict(id="kihan", name="火影忍者", pkg=NARUTO, helper=ELF, helper_name="自动精灵",
         runner=SERVICE, uri=LINK, comp=ELF + "/.activities.start.StartActivity"),
    dict(id="coc", name="部落冲突", pkg=CLASH, helper=PEACOCK, helper_name="紫孔雀",
         comp=PEACOCK + "/.MainActivity"),
]


class Phone:
    def __init__(self):
        self.apps = set()
        self.calls = []
        self.foreground = None
        self.user = "0"
        self.locked = False
        self.secure = False
        self.foreground_service = False
        self.sticky = set()
        self.now = 1797009500
        self.notifications = ""
        self.asleep = False
        self.stayon = True

    def adb(self, kind, *args, timeout):
        assert kind == "shell"
        self.calls.append(args)
        if args == ("ps", "-A", "-o", "PID,ELAPSED,NAME"):
            text = "PID ELAPSED NAME\n" + "\n".join(f"{n} 05:01 {app}" for n, app in enumerate(sorted(self.apps), 1))
        elif args == ("am", "get-current-user"):
            text = self.user
        elif args == ("dumpsys", "window", "policy"):
            text = (f"    KeyguardServiceDelegate\n      showing={str(self.locked).lower()}\n"
                    f"      secure={str(self.secure).lower()}\n")
        elif args == ("wm", "dismiss-keyguard"):
            if not self.secure:
                self.locked = False
            text = ""
        elif args == ("dumpsys", "activity", "services", ELF) and self.foreground_service:
            text = (f"  * ServiceRecord{{abc u0 {SERVICE}}}\n"
                    "    app=ProcessRecord{efg 3:script}\n"
                    "    isForeground=true foregroundNoti=Notification(channel=script pri=0)\n    startRequested=true\n")
        elif args[:3] == ("dumpsys", "activity", "services"):
            text = "ACTIVITY MANAGER SERVICES (dumpsys activity services)"
        elif args == ("dumpsys", "notification", "--noredact"):
            text = self.notifications
        elif args == ("dumpsys", "power"):
            text = f"mWakefulness={'Asleep' if self.asleep else 'Awake'}"
        elif args == ("svc", "power", "stayon", "false"):
            self.stayon = False
            text = ""
        elif args == ("input", "keyevent", "KEYCODE_SLEEP"):
            self.asleep = True
            self.locked = True
            text = ""
        elif args[:2] == ("am", "force-stop"):
            target = args[-1]
            if target not in self.sticky:
                self.apps = {name for name in self.apps if name.split(":", 1)[0] != target}
            text = ""
        elif args[0].startswith("am start ") or args == ("input", "keyevent", "KEYCODE_WAKEUP"):
            text = ""
        else:
            raise AssertionError(args)
        return 0, text.encode(), b""


class GameTaskTests(unittest.TestCase):
    def setUp(self):
        self.phone = Phone()
        self.prepare = Mock(return_value=None)
        self.tasks = GameTasks(GAMES, self.phone.adb, lambda: self.phone.foreground,
                               self.prepare, threading.RLock(), lambda: self.phone.now)

    def test_missing_private_script_uri_has_no_device_side_effects(self):
        self.tasks.games["kihan"] = {**self.tasks.games["kihan"], "requires_uri": True, "uri": ""}
        with self.assertRaisesRegex(TaskError, "GAMEPANEL_KIHAN_URI"):
            self.tasks.start("kihan", "manual")
        self.assertEqual(self.phone.calls, [])
        self.prepare.assert_not_called()

    def test_observation_uses_game_process_and_not_idle_helper(self):
        self.phone.apps = {PEACOCK, ELF + ":ocr", CLASH}
        state = self.tasks.snapshot(None)
        self.assertEqual(state["kihan"]["phase"], "idle")
        self.assertEqual(state["coc"]["phase"], "running")
        self.assertEqual(state["coc"]["since"], self.phone.now - 301)
        self.assertEqual(self.tasks.active_games(), {"coc"})
        self.phone.apps.remove(CLASH)
        self.assertEqual(self.tasks.active_games(), set())

    def test_progress_comes_from_matching_foreground_notification(self):
        self.phone.apps = {ELF + ":ScriptService"}
        self.phone.foreground_service = True
        self.phone.notifications = (f"  Notification List:\n    NotificationRecord(abc: pkg={ELF} user=UserHandle{{0}})\n"
                                    "      notification=Notification(channel=script pri=0)\n"
                                    "      android.text=String (日常运行中)\n"
                                    "      android.progress=Integer (2)\n"
                                    "      android.progressMax=Integer (5)\n"
                                    "      mCreationTimeMs=1797009400000\n"
                                    f"  Enqueued Notification List:\n    NotificationRecord(efg: pkg={ELF} user=0)\n"
                                    "      notification=Notification(channel=script pri=0)\n"
                                    "      android.text=String (排队中不应显示)\n")
        state = self.tasks.snapshot(None)["kihan"]
        self.assertEqual(state["label"], "脚本运行中")
        self.assertEqual(state["detail"], "日常运行中 · 进度 2/5")
        self.assertEqual(state["since"], 1797009400)

    def test_uses_only_peacock_main_activity_for_clash(self):
        before = Mock()
        self.tasks.start("coc", "manual", before_launch=before)
        before.assert_called_once_with("coc")
        self.prepare.assert_called_once_with(GAMES[1])
        argv = shlex.split(self.phone.calls[-1][0])
        self.assertEqual(argv, ["am", "start", "--user", "0", "-a", "android.intent.action.MAIN", "-c",
                                "android.intent.category.LAUNCHER", "-n", PEACOCK + "/.MainActivity"])
        step = self.tasks.snapshot(None)["coc"]
        self.assertEqual((step["phase"], step["source"]), ("starting", "manual"))
        self.phone.now += self.tasks.START_TIMEOUT
        self.assertEqual(self.tasks.snapshot(None)["coc"]["phase"], "idle")

    def test_launch_restarts_idle_background_helper_before_opening_script(self):
        self.phone.apps = {ELF, ELF + ":ocr"}
        # A background helper without a foreground service is correctly reported idle.
        self.assertEqual(self.tasks.active_games(), set())
        self.tasks.start("kihan", "manual")
        calls = self.phone.calls
        stops = [i for i, args in enumerate(calls) if args[:2] == ("am", "force-stop")]
        launch = next(i for i, args in enumerate(calls) if args[0].startswith("am start "))
        self.assertEqual([calls[i][-1] for i in stops], [ELF, NARUTO])
        self.assertTrue(all(i < launch for i in stops))
        self.assertEqual(self.prepare.call_count, 1)

    def test_naruto_launches_original_shortcut_intact(self):
        self.tasks.start("kihan", "schedule")
        self.prepare.assert_called_once()
        argv = shlex.split(self.phone.calls[-1][0])
        self.assertEqual(argv, ["am", "start", "--user", "0", "-a", "android.intent.action.VIEW", "-d", LINK,
                                "-n", ELF + "/.activities.start.StartActivity"])

    def test_conflict_and_lock_do_not_launch_or_stop(self):
        self.phone.apps = {CLASH}
        with self.assertRaisesRegex(TaskError, "请先停止"):
            self.tasks.start("kihan", "manual")
        with self.assertRaisesRegex(TaskError, "已在运行"):
            self.tasks.start("coc", "manual")
        self.assertNotIn(("input", "keyevent", "KEYCODE_WAKEUP"), self.phone.calls)
        self.phone.apps.clear()
        self.phone.locked = True
        self.phone.secure = True
        with self.assertRaisesRegex(TaskError, "请先解锁"):
            self.tasks.start("coc", "manual")
        self.assertFalse(any(call[0].startswith("am start ") for call in self.phone.calls))

    def test_switch_rejects_unconfirmed_active_game_before_side_effects(self):
        self.phone.apps = {ELF, NARUTO}
        with self.assertRaisesRegex(TaskError, "重新确认"):
            self.tasks.start("coc", "manual", switch_running=True, expected_active=set())
        self.prepare.assert_not_called()
        self.assertFalse(any(args[:2] == ("am", "force-stop") for args in self.phone.calls))
        self.assertFalse(any(args[0].startswith("am start ") for args in self.phone.calls))
        stopped = self.tasks.start("coc", "manual", switch_running=True, expected_active={"kihan"})
        self.assertEqual(stopped, ["火影忍者"])

    def test_manual_switch_stops_old_game_and_helper_before_launch(self):
        self.phone.apps = {ELF, ELF + ":ScriptService", NARUTO}
        stopped = self.tasks.start("coc", "manual", before_launch=lambda gid: self.phone.calls.append(("schedule-stop", gid)),
                                   switch_running=True)
        self.assertEqual(stopped, ["火影忍者"])
        calls = self.phone.calls
        stop_indices = [i for i, args in enumerate(calls) if args[:2] == ("am", "force-stop")]
        launch_index = next(i for i, args in enumerate(calls) if args[0].startswith("am start "))
        self.assertEqual([calls[i][-1] for i in stop_indices], [PEACOCK, CLASH, ELF, NARUTO])
        self.assertTrue(all(i < launch_index for i in stop_indices))
        self.assertNotIn(ELF, self.phone.apps)
        self.assertNotIn(NARUTO, self.phone.apps)
        self.assertIn(("schedule-stop", "kihan"), calls)
        self.assertIn(("schedule-stop", "coc"), calls)

    def test_switch_dismisses_insecure_keyguard_before_stopping_old_game(self):
        self.phone.apps = {ELF, NARUTO}
        self.phone.locked = True
        self.phone.secure = False
        self.tasks.start("coc", "manual", switch_running=True)
        calls = self.phone.calls
        dismissed = calls.index(("wm", "dismiss-keyguard"))
        first_stop = next(i for i, args in enumerate(calls) if args[:2] == ("am", "force-stop"))
        self.assertLess(dismissed, first_stop)
        self.assertFalse(self.phone.locked)

    def test_secure_keyguard_still_blocks_launch_without_stopping_old_game(self):
        self.phone.apps = {ELF, NARUTO}
        self.phone.locked = True
        self.phone.secure = True
        with self.assertRaisesRegex(TaskError, "请先解锁"):
            self.tasks.start("coc", "manual", switch_running=True)
        self.assertFalse(any(args[:2] == ("am", "force-stop") for args in self.phone.calls))

    def test_manual_switch_fails_closed_if_old_helper_process_remains(self):
        self.phone.apps = {ELF, NARUTO}
        self.phone.sticky = {ELF}
        with patch("game_tasks.time.sleep"), self.assertRaisesRegex(TaskError, "仍有进程"):
            self.tasks.start("coc", "manual", switch_running=True)
        self.assertFalse(any(args[0].startswith("am start ") for args in self.phone.calls))
        self.assertIn(ELF, self.phone.apps)

    def test_scheduled_start_still_refuses_to_interrupt_manual_game(self):
        self.phone.apps = {ELF, NARUTO}
        with self.assertRaisesRegex(TaskError, "请先停止"):
            self.tasks.start("coc", "schedule")
        self.assertFalse(any(args[:2] == ("am", "force-stop") for args in self.phone.calls))
        self.assertFalse(any(args[0].startswith("am start ") for args in self.phone.calls))

    def test_clean_and_lock_stops_managed_pairs_then_confirms_sleep(self):
        self.phone.apps = {ELF, ELF + ":ScriptService", NARUTO, PEACOCK, CLASH, "com.misc.app"}
        stopped = []
        self.tasks.clean_and_lock(after_stop=stopped.append)
        self.assertEqual(stopped, ["kihan", "coc"])
        self.assertEqual(self.phone.apps, {"com.misc.app"})
        self.assertFalse(self.phone.stayon)
        self.assertTrue(self.phone.asleep)
        calls = self.phone.calls
        sleep_index = calls.index(("input", "keyevent", "KEYCODE_SLEEP"))
        last_stop_index = max(i for i, args in enumerate(calls) if args[:2] == ("am", "force-stop"))
        self.assertLess(last_stop_index, sleep_index)

    def test_clean_and_lock_does_not_lock_if_process_remains(self):
        self.phone.apps = {ELF, NARUTO}
        self.phone.sticky = {ELF}
        with patch("game_tasks.time.sleep"), self.assertRaisesRegex(TaskError, "仍有进程"):
            self.tasks.clean_and_lock()
        self.assertFalse(self.phone.asleep)
        self.assertNotIn(("input", "keyevent", "KEYCODE_SLEEP"), self.phone.calls)

    def test_confirmed_stop_only_kills_selected_pair_in_order(self):
        self.phone.apps = {ELF, ELF + ":ScriptService", NARUTO, PEACOCK, CLASH, "com.misc.app"}
        self.tasks.stop("kihan")
        switched = [a for a in self.phone.calls if a[:2] == ("am", "force-stop")]
        self.assertEqual(switched, [("am", "force-stop", "--user", "0", ELF),
                                    ("am", "force-stop", "--user", "0", NARUTO)])
        self.assertEqual(self.phone.apps, {PEACOCK, CLASH, "com.misc.app"})

    def test_stop_fails_if_process_remains(self):
        self.phone.apps = {PEACOCK, CLASH}
        self.phone.sticky = {PEACOCK}
        with patch("game_tasks.time.sleep"), self.assertRaisesRegex(TaskError, "没能确认"):
            self.tasks.stop("coc")
        self.assertEqual(self.phone.apps, {PEACOCK})

    def test_unexpected_profile_and_ps_format_fail_closed(self):
        self.phone.user = "10"
        with self.assertRaisesRegex(TaskError, "主用户"):
            self.tasks.stop("coc")
        with self.assertRaises(TaskError):
            process_table("not a proper table")
        parsed = process_table("PID ELAPSED NAME\n  1  01:02 com.android.phone\n  2  01:02 sshd-session: admin [priv]")
        self.assertIn("com.android.phone", parsed)
        self.assertIn("sshd-session: admin [priv]", parsed["sshd-session"])


if __name__ == "__main__":
    unittest.main()
