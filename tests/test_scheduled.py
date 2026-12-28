import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from mira.config import Settings
from mira.conversation import ConversationService
from mira.models import MessageInput, MiraError
from mira.scheduled import ScheduledTaskService
from mira.server import ScheduledTaskInput, create_app
from mira.standalone import MiraRuntime
from mira.storage import ConversationRepository


class FakeProvider:
    def __init__(self, on_generate=None):
        self.on_generate = on_generate
        self.messages = None

    def generate(self, messages, tools=None):
        self.messages = messages
        if self.on_generate:
            self.on_generate()
        return {"role": "assistant", "content": "到点了，我们来聊聊这周的收获吧。"}, 10, 10


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        character = root / "character.json"
        character.write_text(
            '{"character_id":"mira","display_name":"Mira",'
            '"personality":"温柔","speaking_style":"简短",'
            '"background":"虚构","boundaries":"尊重用户"}', encoding="utf-8"
        )
        self.settings = Settings("https://example.test/v1", "test", "fake",
                                 str(root / "mira.sqlite3"), str(character))
        self.repository = ConversationRepository(self.settings.database_path)
        self.repository.bind_character("mira", str(character))
        self.now = datetime(2026, 12, 2, 8, tzinfo=timezone(timedelta(hours=8)))
        self.sent = []
        self.provider = FakeProvider()
        self.service = ScheduledTaskService(
            self.settings, self.repository, self.provider, self.sent.append,
            clock=lambda: self.now,
        )

    def tearDown(self):
        self.repository.close()
        self.temp.cleanup()

    def create(self, kind="fixed", text="记得带简历", hours=1):
        return self.service.create("user", "mira", kind, "提醒带简历",
                                   (self.now + timedelta(hours=hours)).isoformat(),
                                   text if kind == "fixed" else None)

    def test_fixed_task_is_sent_at_absolute_time_once_and_enters_context(self):
        task = self.create()
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.now += timedelta(hours=1, minutes=1)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, ["记得带简历"])
        self.assertIsNone(self.provider.messages)
        self.assertEqual(self.service.list("user", "mira")[0]["status"], "completed")
        self.assertEqual(self.repository.recent_scheduled_messages("user", "mira")[0]["text"],
                         "记得带简历")
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], 1)

    def test_duplicate_admin_request_reuses_pending_task_but_can_recreate_after_cancel(self):
        first = self.create()
        self.assertEqual(self.create()["id"], first["id"])
        self.service.cancel("user", "mira", first["id"])
        second = self.create()
        self.assertNotEqual(first["id"], second["id"])

    def test_cancel_and_expired_tasks_never_send(self):
        first = self.create()
        self.service.cancel("user", "mira", first["id"])
        second = self.create(hours=2)
        self.now += timedelta(hours=2, minutes=11)
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.repository.connection.execute(
            "SELECT status FROM scheduled_tasks WHERE id=?", (second["id"],)
        ).fetchone()[0], "missed")

    def test_time_requires_offset_and_future_deadline(self):
        for value in ("2026-12-03T09:00:00", (self.now - timedelta(minutes=1)).isoformat(),
                      (self.now + timedelta(days=366)).isoformat()):
            with self.subTest(value=value), self.assertRaises(MiraError):
                self.service.create("user", "mira", "fixed", "带简历", value, "记得带简历")
        self.assertEqual(self.service.list("user", "mira"), [])

    def test_management_handlers_create_list_and_cancel(self):
        root = Path(self.temp.name) / "admin"
        (root / "configs").mkdir(parents=True)
        (root / "configs" / "character.json").write_bytes(
            Path(self.settings.character_path).read_bytes())
        app = create_app(root, MiraRuntime(root))
        def handler(path, method):
            return next(route.endpoint for route in app.routes
                        if route.path == path and method in route.methods)
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        created = handler("/api/tasks", "POST")(
            ScheduledTaskInput(kind="fixed", instruction="带简历",
                               fixed_text="记得带简历", run_at=when), _=True)
        tasks = handler("/api/tasks", "GET")(_=True)["items"]
        self.assertEqual(tasks[0]["id"], created["id"])
        self.assertEqual(tasks[0]["origin"], "admin")
        self.assertEqual(handler("/api/tasks/{task_id}/cancel", "POST")(
            task_id=created["id"], _=True), {"cancelled": True})
        self.assertEqual(handler("/api/tasks", "GET")(_=True)["items"][0]["status"],
                         "cancelled")

    def test_user_source_must_explicitly_request_task_and_anchor_tomorrow(self):
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "1", "明天上午九点提醒我带简历", self.now.isoformat()
        ))
        with self.assertRaises(MiraError) as error:
            self.service.create("user", "mira", "fixed", "带简历",
                                (self.now + timedelta(days=2, hours=1)).isoformat(),
                                "记得带简历", source_turn=turn)
        self.assertEqual(error.exception.code, "invalid_scheduled_time")
        task = self.service.create("user", "mira", "fixed", "带简历",
                                   (self.now + timedelta(days=1, hours=1)).isoformat(),
                                   "记得带简历", source_turn=turn)
        repeated = self.service.create("user", "mira", "fixed", "带简历",
                                       (self.now + timedelta(days=1, hours=1)).isoformat(),
                                       "记得带简历", source_turn=turn)
        self.assertEqual(task["id"], repeated["id"])
        casual, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "2", "我明天上午九点有面试", self.now.isoformat()
        ))
        with self.assertRaises(MiraError) as error:
            self.service.create("user", "mira", "fixed", "面试",
                                (self.now + timedelta(days=1)).isoformat(),
                                "面试快到了", source_turn=casual)
        self.assertEqual(error.exception.code, "invalid_scheduled_source")

    def test_cancel_during_generation_prevents_delivery(self):
        task = self.create(kind="generate")
        self.now += timedelta(hours=1)
        self.provider.on_generate = lambda: self.service.cancel("user", "mira", task["id"])
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.service.list("user", "mira")[0]["status"], "cancelled")

    def test_model_receives_task_and_source_time_not_a_new_relative_date(self):
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "3", "明天九点给我发一个复盘问题", self.now.isoformat()
        ))
        task = self.service.create("user", "mira", "generate", "问本周复盘问题",
                                   (self.now + timedelta(days=1, hours=1)).isoformat(),
                                   source_turn=turn)
        self.repository.connection.execute("UPDATE turns SET status='completed' WHERE id=?",
                                           (turn["id"],))
        self.now += timedelta(days=1, hours=1)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertIn(task["local_at"], self.provider.messages[0]["content"])
        self.assertIn("明天九点给我发一个复盘问题", self.provider.messages[0]["content"])
        self.assertEqual(self.sent, ["到点了，我们来聊聊这周的收获吧。"])

    def test_unknown_delivery_is_not_retried_after_restart(self):
        task = self.create()
        self.now += timedelta(hours=1)
        self.service.deliver = lambda _: (_ for _ in ()).throw(OSError("unknown"))
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.repository.recover_pending()
        self.assertEqual(self.service.list("user", "mira")[0]["status"], "unknown")
        self.service.deliver = self.sent.append
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], 1)

    def test_chat_tools_create_list_and_cancel_a_user_requested_task(self):
        actual = datetime.now().astimezone()
        run_at = (actual + timedelta(days=1)).replace(
            hour=9, minute=0, second=0, microsecond=0).isoformat()
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "tool", "明天九点提醒我带简历", actual.isoformat()
        ))
        conversation = ConversationService(self.settings, self.repository, self.provider)

        def invoke(name, args):
            return conversation._execute_tool(turn, {"function": {
                "name": name, "arguments": json.dumps(args, ensure_ascii=False)}})

        created = invoke("create_scheduled_task", {"origin": "user_request", "kind": "fixed", "instruction": "带简历",
                                                   "fixed_text": "记得带简历", "run_at": run_at})
        self.assertTrue(created["saved"])
        self.assertEqual(invoke("list_scheduled_tasks", {})["tasks"][0]["id"], created["id"])
        self.assertTrue(invoke("cancel_scheduled_task", {"id": created["id"]})["cancelled"])
        self.assertEqual(invoke("list_scheduled_tasks", {})["tasks"][0]["status"], "cancelled")

    def test_one_shot_chat_request_accepts_matching_timezone_name(self):
        now = datetime.now(timezone(timedelta(hours=8)))
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "once-with-zone",
            "请在一小时后提醒我做测试", now.isoformat()
        ))
        conversation = ConversationService(self.settings, self.repository, self.provider)
        result = conversation._execute_tool(turn, {"function": {
            "name": "create_scheduled_task", "arguments": json.dumps({
                "origin": "user_request", "kind": "fixed", "instruction": "做测试",
                "run_at": (now + timedelta(hours=1)).isoformat(),
                "fixed_text": "测试提醒", "recurrence": "once",
                "timezone_name": "Asia/Shanghai",
            }, ensure_ascii=False)}})
        self.assertTrue(result["saved"])
        self.assertEqual(result["recurrence"], "once")

    def test_failed_source_turn_drops_unconfirmed_task(self):
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "failed", "明天九点提醒我带简历", self.now.isoformat()
        ))
        self.service.create("user", "mira", "fixed", "带简历",
                            (self.now + timedelta(days=1, hours=1)).isoformat(),
                            "记得带简历", source_turn=turn)
        self.repository.mark_failed(turn["id"], "model_error")
        self.assertEqual(self.service.list("user", "mira"), [])

    def test_model_can_plan_from_current_future_event_only_with_proactive_consent(self):
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "event", "我明天下午有个面试", self.now.isoformat()
        ))
        at = (self.now + timedelta(days=1, hours=1)).isoformat()
        with self.assertRaises(MiraError):
            self.service.create("user", "mira", "generate", "面试前问候",
                                at, source_turn=turn, origin="model_plan")
        self.repository.set_proactive_enabled("user", "mira", True)
        task = self.service.create("user", "mira", "generate", "面试前问候",
                                   at, source_turn=turn, origin="model_plan")
        with self.repository.connection:
            self.repository.connection.execute(
                "UPDATE turns SET status='completed' WHERE id=?", (turn["id"],)
            )
            self.repository.connection.execute(
                "INSERT INTO messages VALUES (?,?,?,?,?,?)",
                (str(uuid4()), turn["id"], "assistant", "明天九点我来问候你。",
                 self.now.isoformat(), self.now.isoformat()),
            )
        self.now += timedelta(days=1, hours=1)
        self.repository.set_proactive_enabled("user", "mira", False)
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        self.repository.set_proactive_enabled("user", "mira", True)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.sent, ["到点了，我们来聊聊这周的收获吧。"])
        self.assertEqual(task["origin"], "model_plan")


    def test_daily_sleep_reminder_skips_stale_nights_and_keeps_wall_time(self):
        first = (self.now + timedelta(hours=15)).isoformat()
        task = self.service.create("user", "mira", "fixed", "sleep", first,
                                   "bedtime", recurrence="daily", timezone_name="Asia/Shanghai")
        self.now += timedelta(days=3, hours=16)
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        row = self.service.list("user", "mira")[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(datetime.fromisoformat(row["local_at"]).hour, 23)
        self.assertEqual(datetime.fromisoformat(row["local_at"]).date(),
                         datetime.fromisoformat(first).date() + timedelta(days=4))
        self.now = datetime.fromisoformat(row["local_at"]) + timedelta(minutes=2)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, ["bedtime"])
        self.assertEqual(self.service.list("user", "mira")[0]["status"], "pending")
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], 1)

    def test_weekly_review_catches_up_only_latest_and_next_week_is_normal(self):
        task = self.service.create("user", "mira", "generate", "weekly review",
                                   (self.now + timedelta(hours=1)).isoformat(),
                                   recurrence="weekly", timezone_name="Asia/Shanghai")
        self.now += timedelta(weeks=4, hours=2)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.repository.connection.execute(
            "SELECT scheduled_for FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], (self.now - timedelta(hours=1)).astimezone(timezone.utc).isoformat(timespec="microseconds"))
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.now += timedelta(weeks=1) - timedelta(minutes=58)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(len(self.sent), 2)

    def test_weekly_unknown_delivery_does_not_repeat_after_restart(self):
        task = self.service.create("user", "mira", "fixed", "review",
                                   (self.now + timedelta(hours=1)).isoformat(), "review",
                                   recurrence="weekly", missed_policy="latest")
        self.now += timedelta(hours=1)
        self.service.deliver = lambda _: (_ for _ in ()).throw(OSError("unknown"))
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.repository.recover_pending()
        self.service.deliver = self.sent.append
        self.assertEqual(self.service.run_due("user", "mira"), 0)
        self.assertEqual(self.sent, [])
        self.now += timedelta(weeks=1)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.sent, ["review"])
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], 2)

    def test_recurring_chat_request_and_explicit_missed_policy(self):
        self.now = datetime.now(timezone(timedelta(hours=8)))
        turn, _ = self.repository.create_or_get(MessageInput(
            "user", "mira", "qq:test", "recurring",
            "每周这个时候帮我做个一周复盘", self.now.isoformat()
        ))
        conversation = ConversationService(self.settings, self.repository, self.provider)
        result = conversation._execute_tool(turn, {"function": {
            "name": "create_scheduled_task", "arguments": json.dumps({
                "origin": "user_request", "kind": "generate", "instruction": "一周复盘",
                "run_at": (self.now + timedelta(weeks=1)).isoformat(),
                "recurrence": "weekly", "missed_policy": "latest",
                "timezone_name": "Asia/Shanghai",
            }, ensure_ascii=False)}})
        self.assertTrue(result["saved"])
        self.assertEqual(result["recurrence"], "weekly")
        self.assertEqual(result["missed_policy"], "latest")
        self.repository.connection.execute(
            "UPDATE turns SET status='completed' WHERE id=?", (turn["id"],)
        )
        self.now += timedelta(weeks=1, hours=2)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertIn("Review only the period", self.provider.messages[0]["content"])

    def test_skip_policy_can_be_chosen_for_weekly_and_latest_for_daily(self):
        first = (self.now + timedelta(hours=1)).isoformat()
        weekly = self.service.create("user", "mira", "fixed", "review", first,
                                     "review", recurrence="weekly", missed_policy="skip")
        daily = self.service.create("user", "mira", "fixed", "check", first,
                                    "check", recurrence="daily", missed_policy="latest")
        self.now += timedelta(days=15, hours=2)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.sent, ["check"])
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (weekly["id"],)
        ).fetchone()[0], 0)
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (daily["id"],)
        ).fetchone()[0], 1)

    def test_dst_gap_does_not_permanently_shift_daily_local_time(self):
        from zoneinfo import ZoneInfo

        self.now = datetime(2026, 3, 7, 0, tzinfo=ZoneInfo("America/New_York"))
        task = self.service.create("user", "mira", "fixed", "wake",
                                   datetime(2026, 3, 7, 2, 30,
                                            tzinfo=ZoneInfo("America/New_York")).isoformat(),
                                   "wake", recurrence="daily",
                                   timezone_name="America/New_York")
        self.now = datetime(2026, 3, 7, 2, 31, tzinfo=ZoneInfo("America/New_York"))
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        next_at = datetime.fromisoformat(self.service.list("user", "mira")[0]["local_at"])
        self.assertEqual((next_at.day, next_at.hour, next_at.minute), (8, 3, 30))
        self.now = datetime(2026, 3, 8, 3, 31, tzinfo=ZoneInfo("America/New_York"))
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        next_at = datetime.fromisoformat(self.service.list("user", "mira")[0]["local_at"])
        self.assertEqual((next_at.day, next_at.hour, next_at.minute), (9, 2, 30))
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM scheduled_task_runs WHERE task_id=?", (task["id"],)
        ).fetchone()[0], 2)

    def test_recurring_task_remains_pending_and_completed_run_has_history(self):
        task = self.service.create("user", "mira", "fixed", "sleep",
                                   (self.now + timedelta(hours=1)).isoformat(),
                                   "bedtime", recurrence="daily")
        self.now += timedelta(hours=1, minutes=1)
        self.assertEqual(self.service.run_due("user", "mira"), 1)
        self.assertEqual(self.service.list("user", "mira")[0]["status"], "pending")
        history = self.service.list_recurring_runs("user", "mira")
        self.assertEqual(len(history), 1)
        self.assertEqual((history[0]["id"], history[0]["status"], history[0]["sent_text"]),
                         (task["id"], "submitted", "bedtime"))
        self.service.cancel("user", "mira", task["id"])
        self.assertEqual(len(self.service.list_recurring_runs("user", "mira")), 1)

if __name__ == "__main__":
    unittest.main()
