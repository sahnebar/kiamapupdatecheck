from contextlib import ExitStack
import copy
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import check_kia_update as checker
import obsidian_tasks as tasks


INFO = {
    "vin": "TEST-VEHICLE",
    "vehicle_name": "EV6",
    "generation_name": "ccNC",
    "platform_name": "ccNC",
    "post_date_raw": "2026.11",
    "post_date_tuple": (2026, 11),
    "post_date_formatted": "11.2026",
    "sw_versions": [],
    "notice_url": "https://update.kia.com/EU/DE/updateNoticeView/example",
}
SUCCESS = {"ok": True, "result": {"status": "success", "task_hash": "abcdef123456"}, "synced": True}


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "kia_update_state.json"
        self.state = {"installed_version": "2026.07"}

    def ensure(self, day=date(2026, 12, 1), info=None):
        return tasks.ensure_update_task(self.state, info or INFO, "/unused/socket", self.path, day)

    def test_calendar_month_and_year_boundaries(self):
        for before, after in [
            (date(2026, 12, 1), date(2027, 1, 1)),
            (date(2027, 1, 31), date(2027, 2, 28)),
            (date(2028, 1, 31), date(2028, 2, 29)),
            (date(2026, 3, 31), date(2026, 4, 30)),
        ]:
            self.assertEqual(tasks.one_month_later(before), after)

    def test_request_persisted_before_delivery_and_only_once(self):
        def deliver(request, socket_path):
            saved = json.loads(self.path.read_text())
            self.assertEqual(saved["obsidian_tasks"][request["request_id"]]["request"], request)
            self.assertEqual(request["args"]["planned_date"], "2027-01-01")
            self.assertEqual(request["args"]["project"], "15_Kia_Map_Update_Check.md")
            self.assertNotIn(INFO["vin"], request["args"]["content"])
            return SUCCESS
        with patch.object(tasks, "_rpc", side_effect=deliver) as rpc:
            self.ensure()
            self.state = json.loads(self.path.read_text())
            self.ensure(date(2027, 1, 1))
        self.assertEqual(rpc.call_count, 1)

    def test_lost_response_retries_same_request_and_date(self):
        with patch.object(tasks, "_rpc", side_effect=TimeoutError) as rpc:
            with self.assertRaises(TimeoutError):
                self.ensure()
            first_request = copy.deepcopy(rpc.call_args.args[0])
        self.state = json.loads(self.path.read_text())
        with patch.object(tasks, "_rpc", return_value=SUCCESS) as rpc:
            self.ensure(date(2027, 1, 10))
        self.assertEqual(rpc.call_args.args[0], first_request)

    def test_unsynced_task_retries_and_becomes_synced(self):
        unsynced = dict(SUCCESS, synced=False)
        with patch.object(tasks, "_rpc", side_effect=[unsynced, SUCCESS]) as rpc:
            with self.assertRaisesRegex(RuntimeError, "Abgleich"):
                self.ensure()
            self.ensure(date(2027, 1, 10))
        self.assertEqual(rpc.call_args_list[0].args[0], rpc.call_args_list[1].args[0])
        self.assertTrue(next(iter(self.state["obsidian_tasks"].values()))["synced"])

    def test_service_rejection_is_not_marked_successful(self):
        with patch.object(tasks, "_rpc", return_value={"ok": False}):
            with self.assertRaises(RuntimeError):
                self.ensure()
        self.assertFalse(next(iter(self.state["obsidian_tasks"].values()))["synced"])

    def test_new_release_gets_new_task(self):
        with patch.object(tasks, "_rpc", return_value=SUCCESS) as rpc:
            self.ensure()
            self.ensure(date(2027, 1, 1), dict(INFO, post_date_tuple=(2026, 12)))
        self.assertEqual(rpc.call_count, 2)
        self.assertEqual(len(self.state["obsidian_tasks"]), 2)

    def test_disabled_integration_has_no_side_effects(self):
        with patch.object(tasks, "_rpc") as rpc:
            self.assertIsNone(tasks.ensure_update_task(self.state, INFO, "", self.path))
        rpc.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_failed_state_write_never_sends_task(self):
        with patch.object(tasks, "persist_state", side_effect=OSError), patch.object(tasks, "_rpc") as rpc:
            with self.assertRaises(OSError):
                self.ensure()
        rpc.assert_not_called()


class CheckerTests(unittest.TestCase):
    def setUp(self):
        self.state = {"installed_version": "2026.07", "last_notified_version": "2026.11"}
        self.config = {"vin": INFO["vin"], "bot_token": "", "chat_id": "", "task_core_socket": "/unused/socket"}
        for name, value in [("load_state", self.state), ("fetch_kia_update_info", INFO), ("save_state", None)]:
            mock = patch.object(checker, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_already_notified_release_still_creates_task(self):
        with patch.object(checker, "ensure_update_task") as ensure, patch.object(checker, "send_telegram") as telegram:
            self.assertFalse(checker.run_check(self.config, verbose=False))
        ensure.assert_called_once()
        telegram.assert_not_called()

    def test_current_vehicle_has_no_task(self):
        self.state["installed_version"] = "2026.11"
        self.state["last_notified_version"] = "2026.10"
        with patch.object(checker, "ensure_update_task") as ensure, patch.object(checker, "send_telegram") as telegram:
            self.assertFalse(checker.run_check(self.config, verbose=False))
        ensure.assert_not_called()
        telegram.assert_not_called()

    def test_force_notification_does_not_create_task(self):
        with patch.object(checker, "ensure_update_task") as ensure, patch.object(checker, "send_telegram", return_value=True):
            checker.run_check(self.config, force_notify=True, verbose=False)
        ensure.assert_not_called()

    def test_task_failure_preserves_telegram_delivery_state(self):
        self.state["last_notified_version"] = None
        with patch.object(checker, "ensure_update_task", side_effect=OSError("test")), patch.object(checker, "send_telegram", return_value=True):
            with self.assertRaises(RuntimeError):
                checker.run_check(self.config, verbose=False)
        self.assertEqual(self.state["last_notified_version"], "2026.11")
        checker.save_state.assert_called_once_with(self.state)

    def test_telegram_failure_does_not_prevent_task(self):
        self.state["last_notified_version"] = None
        with patch.object(checker, "ensure_update_task") as ensure, patch.object(checker, "send_telegram", return_value=False):
            checker.run_check(self.config, verbose=False)
        ensure.assert_called_once()


class TelegramOnlyTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temporary = stack.enter_context(tempfile.TemporaryDirectory())
        self.config = {"vin": INFO["vin"], "bot_token": "", "chat_id": "", "task_core_socket": ""}
        stack.enter_context(patch.object(checker, "STATE_FILE", str(Path(temporary) / "state.json")))
        checker.save_state({"installed_version": "2026.07", "last_notified_version": "2026.11"})
        self.telegram = stack.enter_context(patch.object(checker, "send_telegram", return_value=True))
        self.fetch = stack.enter_context(patch.object(checker, "fetch_kia_update_info", return_value=INFO))
        self.rpc = stack.enter_context(patch.object(tasks, "_rpc"))

    def check(self, raw, force=False):
        month = checker.parse_version_tuple(raw)
        self.fetch.return_value = dict(INFO, post_date_raw=raw, post_date_tuple=month,
                                       post_date_formatted=checker.format_month_year(month))
        result = checker.run_check(self.config, force_notify=force, verbose=False)
        self.rpc.assert_not_called()
        state = checker.load_state()
        self.assertNotIn("obsidian_tasks", state)
        self.assertEqual(state["installed_version"], "2026.07")
        return result

    def test_only_newer_months_notify_across_restarts(self):
        for raw in ("11.2026", "2026.10", "2026.11"):
            self.assertFalse(self.check(raw))
        self.telegram.assert_not_called()
        self.assertTrue(self.check("2026.12"))
        message = self.telegram.call_args.args[-1]
        self.assertIn("11.2026", message)
        self.assertNotIn("installiert", message.lower())
        self.assertNotIn(INFO["vin"], message)
        self.assertFalse(self.check("12.2026"))
        self.assertTrue(self.check("01.2027"))
        self.assertFalse(self.check("2027.01"))
        self.assertEqual(self.telegram.call_count, 2)

    def test_failed_delivery_retries_until_success(self):
        self.telegram.side_effect = [False, True]
        self.assertTrue(self.check("2026.12"))
        self.assertEqual(checker.load_state()["last_notified_version"], "2026.11")
        self.assertTrue(self.check("2026.12"))
        self.assertFalse(self.check("2026.12"))
        self.assertEqual(self.telegram.call_count, 2)

    def test_force_older_release_does_not_lower_notification_threshold(self):
        self.check("2026.10", force=True)
        self.assertEqual(checker.load_state()["last_notified_version"], "2026.11")
        self.assertFalse(self.check("2026.11"))
        self.telegram.assert_called_once()

    def test_unreadable_state_prevents_duplicate_notification(self):
        path = Path(checker.STATE_FILE)
        path.write_text("{")
        with self.assertRaisesRegex(RuntimeError, "nicht lesbar"):
            self.check("2026.11")
        self.telegram.assert_not_called()
        self.assertEqual(path.read_text(), "{")

    def test_invalid_month_is_rejected(self):
        for raw in ("2027.13", "00.2027", None, "kein Monat"):
            self.assertEqual(checker.parse_version_tuple(raw), (0, 0))

    def test_status_reports_already_notified_without_side_effects(self):
        with ExitStack() as stack:
            stack.enter_context(patch("sys.argv", ["checker", "--status"]))
            output = stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
            stack.enter_context(patch.object(checker, "load_env_file", return_value={}))
            stack.enter_context(patch.object(checker, "get_config", return_value=self.config))
            save = stack.enter_context(patch.object(checker, "save_state"))
            ensure = stack.enter_context(patch.object(checker, "ensure_update_task"))
            checker.main()
        self.assertIn("bereits gemeldet", output.getvalue().lower())
        self.telegram.assert_not_called()
        save.assert_not_called()
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
