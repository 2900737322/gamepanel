import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from game_schedule import GameSchedule, ScheduleError


def rule(game="kihan", start="10:00", end="11:00"):
    return {"game": game, "start": start, "end": end}


class FakeDevice:
    def __init__(self):
        self.running = set()
        self.events = []
        self.probe_error = None
        self.start_error = None
        self.stop_error = None

    def active_games(self):
        self.events.append(("probe", None))
        if self.probe_error:
            raise self.probe_error
        return set(self.running)

    def start(self, game):
        self.events.append(("start", game))
        if self.start_error:
            raise self.start_error
        assert not self.running, "attempt to interrupt an existing game"
        self.running.add(game)

    def stop(self, game):
        self.events.append(("stop", game))
        if self.stop_error:
            raise self.stop_error
        self.running.remove(game)

    @property
    def actions(self):
        return [event for event in self.events if event[0] != "probe"]


class GameScheduleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "schedule.sqlite3"
        self.lock = threading.RLock()
        self.device = FakeDevice()
        self.now = datetime.fromisoformat("2026-06-02T10:00:00+08:00")
        self.schedule = self.reopen()

    def reopen(self):
        return GameSchedule(self.path, self.lock, self.device.active_games,
                            self.device.start, self.device.stop, clock=lambda: self.now)

    def configure(self, *rules, enabled=True):
        return self.schedule.configure({"enabled": enabled, "rules": list(rules)})

    def tick_at(self, timestamp):
        self.now = datetime.fromisoformat(timestamp)
        self.schedule.tick()

    def test_disabled_defaults_and_configuration_are_side_effect_free(self):
        original = self.schedule.snapshot()
        self.assertEqual(set(original), {"enabled", "rules", "timezone", "current", "message"})
        self.assertIs(original["enabled"], False)
        self.assertEqual(original["rules"], [])
        self.assertEqual(original["timezone"], "Asia/Shanghai")
        self.assertIsNone(original["current"])
        self.assertTrue(original["message"])
        self.schedule.tick()
        self.configure()
        self.schedule.tick()
        self.configure(rule(), enabled=False)
        self.schedule.tick()
        self.configure(rule())  # A matching configuration alone doesn't start a game.
        self.assertEqual(self.reopen().snapshot()["current"], rule())
        self.assertEqual(self.device.events, [])

    def test_rejects_invalid_payload_without_changing_settings(self):
        expected = self.configure(rule())
        invalid_payloads = [
            None, {}, {"enabled": 1, "rules": []}, {"enabled": "false", "rules": []},
            {"enabled": True, "rules": {}}, {"enabled": True, "rules": [None]},
            {"enabled": True, "rules": [rule()] * 33},
            {"enabled": True, "rules": [rule("other")]},
            {"enabled": True, "rules": [rule([])]},
            {"enabled": True, "rules": [rule(start="10:00", end="10:00")]},
            *({"enabled": True, "rules": [rule(start=value)]}
              for value in (None, 1000, "9:00", "24:00", "10:60", "10:00:00", "１０:００", "10:00\n")),
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ScheduleError):
                    self.schedule.configure(payload)
                self.assertEqual(self.schedule.snapshot(), expected)
        self.assertEqual(self.device.events, [])

    def test_validates_overlaps_on_both_sides_of_midnight(self):
        night = rule("kihan", "23:30", "01:00")
        for other in [rule("coc", "00:45", "01:15"), rule("coc", "23:00", "23:45"),
                      rule("coc", "23:45", "00:15"), night]:
            with self.subTest(other=other):
                with self.assertRaisesRegex(ScheduleError, "重叠"):
                    self.configure(night, other)
        with self.assertRaisesRegex(ScheduleError, "重叠"):
            self.configure(rule(), rule("coc", "10:45", "11:45"))
        adjacent = [rule("coc", "01:00", "23:30"), night]
        self.assertEqual(self.configure(*adjacent)["rules"], adjacent)
        self.assertEqual(self.configure(rule("kihan", "12:00", "00:00"),
                                        rule("coc", "00:00", "12:00"))["current"]["game"], "coc")

    def test_midnight_occurrence_and_adjacent_stop_before_start_after_restart(self):
        night = rule("kihan", "23:30", "01:00")
        morning = rule("coc", "01:00", "02:00")
        self.configure(night, morning)
        self.tick_at("2026-06-02T15:29:59+00:00")
        self.assertEqual(self.device.events, [])
        self.tick_at("2026-06-02T15:30:00+00:00")
        self.assertEqual(self.schedule.snapshot()["current"], night)
        self.schedule.manual_stop("coc")  # An unrelated notification must retain the lease.
        self.schedule = self.reopen()
        self.tick_at("2026-06-03T00:59:59+08:00")
        self.assertEqual(self.schedule.snapshot()["current"], night)
        self.assertEqual(self.device.actions, [("start", "kihan")])
        self.device.events.clear()
        at_boundary = datetime.fromisoformat("2026-06-02T17:00:00+00:00")
        self.schedule.tick(at_boundary)  # Explicit override works with a different injected clock.
        self.assertEqual(self.device.events,
                         [("probe", None), ("stop", "kihan"), ("probe", None), ("start", "coc")])
        self.now = at_boundary
        self.assertEqual(self.schedule.snapshot()["current"], morning)
        self.tick_at("2026-06-03T02:00:00+08:00")
        self.assertEqual(self.device.running, set())
        self.assertIsNone(self.schedule.snapshot()["current"])

    def test_never_starts_over_or_stops_an_existing_manual_game(self):
        self.configure(rule())
        for day, manual in [(2, "kihan"), (3, "coc")]:
            self.device.running = {manual}
            self.tick_at(f"2026-06-{day:02d}T10:15:00+08:00")
            self.assertIn("在运行", self.schedule.snapshot()["message"])
            self.tick_at(f"2026-06-{day:02d}T11:00:00+08:00")
            self.assertEqual(self.device.running, {manual})
        self.assertEqual(self.device.actions, [])

    def test_once_after_auto_exit_with_restart_and_configuration_changes(self):
        self.configure(rule())
        self.schedule.tick()
        self.device.running.clear()  # Game exits before the scheduled end.
        self.schedule = self.reopen()
        self.tick_at("2026-06-02T10:10:00+08:00")
        self.configure(rule(), enabled=False)
        self.configure(rule())
        self.tick_at("2026-06-02T10:30:00+08:00")
        self.assertIn("已启动过", self.schedule.snapshot()["message"])
        self.tick_at("2026-06-02T11:00:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan")])
        self.tick_at("2026-06-03T10:15:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan"), ("start", "kihan")])

    def test_manual_skip_is_durable_across_midnight_but_expires_next_occurrence(self):
        self.now = datetime.fromisoformat("2026-06-02T23:45:00+08:00")
        self.configure(rule("kihan", "23:30", "01:00"))
        self.schedule.manual_stop("kihan")
        self.schedule = self.reopen()
        self.tick_at("2026-06-03T00:30:00+08:00")
        self.assertIn("已手动停止", self.schedule.snapshot()["message"])
        self.assertEqual(self.device.events, [])
        self.tick_at("2026-06-03T23:30:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan")])

    def test_verified_manual_stop_clears_lease_before_manual_replacement(self):
        self.configure(rule())
        self.schedule.tick()
        with self.lock:
            self.device.running.remove("kihan")
            self.schedule.manual_stop("kihan")
            self.device.running.add("kihan")  # A different task with the same ID.
        self.schedule = self.reopen()
        self.tick_at("2026-06-02T10:30:00+08:00")
        self.tick_at("2026-06-02T11:00:00+08:00")
        self.assertEqual(self.device.running, {"kihan"})
        self.assertEqual(self.device.actions, [("start", "kihan")])

    def test_editing_and_disabling_stop_owned_game_on_tick_only(self):
        self.configure(rule())
        self.schedule.tick()
        self.configure(rule(), rule("coc", "11:00", "12:00"))
        self.schedule.tick()  # Adding another rule doesn't alter the current occurrence.
        self.assertEqual(self.device.actions, [("start", "kihan")])
        replacement = rule("coc", "09:00", "11:00")
        self.configure(replacement)
        self.assertEqual(self.device.running, {"kihan"})
        self.schedule.tick()
        self.assertEqual(self.device.actions, [("start", "kihan"), ("stop", "kihan"), ("start", "coc")])
        self.configure(replacement, enabled=False)
        self.assertEqual(self.device.running, {"coc"})
        self.assertIsNone(self.schedule.snapshot()["current"])
        self.schedule = self.reopen()
        self.schedule.tick()
        self.assertEqual(self.device.running, set())
        self.assertEqual(self.device.actions[-1], ("stop", "coc"))

    def test_offline_probe_retries_without_starting_on_unknown_state(self):
        self.configure(rule())
        self.device.probe_error = RuntimeError("模拟设备离线")
        self.schedule.tick()
        self.assertIn("模拟设备离线", self.schedule.snapshot()["message"])
        self.device.probe_error = None
        self.tick_at("2026-06-02T10:00:15+08:00")
        self.assertEqual(self.device.events, [("probe", None)])
        self.tick_at("2026-06-02T10:01:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan")])

    def test_failed_start_backoff_persists_after_restart(self):
        self.configure(rule())
        self.device.start_error = RuntimeError("模拟启动失败")
        self.schedule.tick()
        self.assertIn("模拟启动失败", self.schedule.snapshot()["message"])
        self.schedule = self.reopen()
        self.device.start_error = None
        self.tick_at("2026-06-02T10:00:15+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan")])
        self.tick_at("2026-06-02T10:01:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan"), ("start", "kihan")])

    def test_stop_failure_retains_lease_and_blocks_adjacent_start_until_retry(self):
        self.configure(rule(), rule("coc", "11:00", "12:00"))
        self.schedule.tick()
        self.device.stop_error = RuntimeError("模拟停止失败")
        self.tick_at("2026-06-02T11:00:00+08:00")
        self.assertIn("模拟停止失败", self.schedule.snapshot()["message"])
        self.device.stop_error = None
        self.tick_at("2026-06-02T11:00:15+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan"), ("stop", "kihan")])
        self.tick_at("2026-06-02T11:01:00+08:00")
        self.assertEqual(self.device.actions[-2:], [("stop", "kihan"), ("start", "coc")])

    def test_uncertain_crash_during_start_does_not_claim_or_repeat_the_launch(self):
        self.configure(rule())
        self.device.start_error = SystemExit("simulated abrupt start interruption")
        with self.assertRaises(SystemExit):
            self.schedule.tick()
        self.schedule = self.reopen()
        self.device.start_error = None
        self.device.running = {"kihan"}  # An active task of unknown ownership.
        self.tick_at("2026-06-02T10:30:00+08:00")
        self.tick_at("2026-06-02T11:00:00+08:00")
        self.assertEqual(self.device.actions, [("start", "kihan")])
        self.assertEqual(self.device.running, {"kihan"})


if __name__ == "__main__":
    unittest.main()
