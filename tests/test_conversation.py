import copy
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mira.config import Settings
from mira.conversation import ConversationService
from mira.context import build_context
from mira.models import MessageInput, MiraError
from mira.storage import ConversationRepository


class FakeProvider:
    def __init__(self):
        self.calls = []
        self.error = None
        self.reply = None
        self.responses = []
        self.tools = []
        self.output_limits = []

    def generate(self, messages, tools=None, max_output_tokens=None):
        self.calls.append(copy.deepcopy(messages))
        self.tools.append(tools)
        self.output_limits.append(max_output_tokens)
        if self.error:
            raise MiraError(self.error)
        if self.responses:
            return self.responses.pop(0)
        reply = self.reply if self.reply is not None else "回复 " + messages[-1]["content"]
        return {"role": "assistant", "content": reply}, 12, 4


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.character_path = root / "character.json"
        self.character_path.write_text(
            '{"character_id":"mira","display_name":"Mira",'
            '"personality":"温柔","speaking_style":"自然",'
            '"background":"虚构角色","boundaries":"尊重用户"}', encoding="utf-8"
        )
        self.settings = Settings("https://example.test/v1", "test", "fake",
                                 str(root / "mira.sqlite3"), str(self.character_path))
        self.provider = FakeProvider()
        self.repository = ConversationRepository(self.settings.database_path)
        self.service = ConversationService(self.settings, self.repository, self.provider)

    def tearDown(self):
        self.repository.close()
        self.temp.cleanup()

    def message(self, key, text):
        return MessageInput("user", "mira", "test", key, text,
                            datetime.now(timezone.utc).isoformat())

    def test_multiturn_restart_and_idempotency(self):
        first = self.message("1", "你好")
        result = self.service.handle_message(first)
        self.assertEqual(result.status, "completed")
        self.assertEqual(self.service.handle_message(first), result)
        self.assertEqual(self.service.handle_message(replace(
            first, occurred_at="2026-11-18T10:00:00+00:00")), result)
        self.assertEqual(len(self.provider.calls), 1)
        with self.assertRaisesRegex(MiraError, "message_conflict"):
            self.service.handle_message(replace(first, text="不同内容"))
        self.repository.close()
        self.repository = ConversationRepository(self.settings.database_path)
        self.service = ConversationService(self.settings, self.repository, self.provider)
        self.service.recover()
        second = self.service.handle_message(self.message("2", "继续"))
        self.assertEqual(second.status, "completed")
        self.assertEqual([m["role"] for m in self.provider.calls[-1]],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(self.provider.calls[-1][-1]["content"], "继续")
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM model_calls WHERE turn_id=?", (result.turn_id,)
        ).fetchone()[0], 1)

    def test_failure_retry_and_old_retry_rejected(self):
        self.provider.error = "provider_timeout"
        first = self.message("1", "一")
        failed = self.service.handle_message(first)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(self.service.handle_message(first), failed)
        self.assertEqual(len(self.provider.calls), 1)
        self.provider.error = None
        retried = self.service.retry_turn(failed.turn_id, "user", "mira")
        self.assertEqual(retried.status, "completed")
        self.assertEqual(self.repository.connection.execute(
            "SELECT MAX(attempt) FROM model_calls WHERE turn_id=?", (failed.turn_id,)
        ).fetchone()[0], 2)
        self.provider.error = "rate_limited"
        old = self.service.handle_message(self.message("2", "二"))
        self.provider.error = None
        self.service.handle_message(self.message("3", "三"))
        with self.assertRaisesRegex(MiraError, "retry_not_allowed"):
            self.service.retry_turn(old.turn_id, "user", "mira")
        self.assertEqual(len(self.repository.history_before(
            self.repository.get_turn(old.turn_id), 10)), 1)

    def test_recovery_and_context_budget(self):
        message = self.message("1", "保留原文")
        self.service._character()
        turn, _ = self.repository.create_or_get(message)
        self.service.recover()
        self.assertEqual(self.repository.get_turn(turn["id"])["error_code"], "interrupted")
        self.service.settings = replace(self.settings, char_budget=1)
        failed = self.service.retry_turn(turn["id"], "user", "mira")
        self.assertEqual(failed.error_code, "context_too_large")
        self.assertEqual(self.repository.user_message(turn["id"])["text"], "保留原文")
        self.assertEqual(len(self.provider.calls), 0)

    def test_character_change_and_validation(self):
        first = self.service.handle_message(self.message("1", "你好"))
        self.character_path.write_text(
            self.character_path.read_text(encoding="utf-8").replace("温柔", "活泼"),
            encoding="utf-8",
        )
        self.service.handle_message(self.message("2", "继续"))
        self.assertIn("活泼", self.provider.calls[-1][0]["content"])
        self.character_path.write_text(
            self.character_path.read_text(encoding="utf-8").replace('"mira"', '"other"'),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(MiraError, "character_id_mismatch"):
            self.service.handle_message(self.message("3", "继续"))
        self.assertEqual(self.repository.get_turn(first.turn_id)["status"], "completed")

    def test_detailed_character_card_guides_conversation(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        character["history"] = "曾在一家书店策划读书会。"
        character["motivation"] = "留意生活里的具体小事。"
        character["character_card"] = "【动机】留意生活里的具体小事。"
        self.character_path.write_text(json.dumps(character, ensure_ascii=False), encoding="utf-8")
        self.service.handle_message(self.message("card", "今天过得怎么样？"))
        system = self.provider.calls[-1][0]["content"]
        self.assertIn("成长与过往：曾在一家书店策划读书会。", system)
        self.assertIn("核心动机：留意生活里的具体小事。", system)
        self.assertIn(character["character_card"], system)
        self.assertIn("与当前背景冲突时以当前背景为准", system)
        self.assertIn("以第一人称自然交流", system)
        self.assertIn("想清楚她会说什么、用什么语气", system)
        self.assertIn("用户随口问“你是谁呀”这类话时", system)
        self.assertIn("普通闲聊先回应对方的语气和意图", system)
        self.assertNotIn("你是虚拟角色", system)
        self.assertNotIn("假设或想象语气", system)

    def test_casual_identity_question_ignores_old_self_introductions(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        history = [
            ("晚上吃什么？", "随便做点面。", now),
            ("你是谁呀", "我是 Mira，你老婆。渡口那家书店是我在管。", now),
            ("你会怎么介绍自己？", "我是虚拟角色，不是真人。", now),
        ]
        messages = build_context(character, history, "你是谁呀.", now, 12000,
                                 preferences=[{"kind": "nickname", "value": "小墨"}])
        self.assertEqual([message["role"] for message in messages],
                         ["system", "user", "assistant", "user"])
        self.assertIn("晚上吃什么？", messages[1]["content"])
        self.assertEqual(messages[-1]["content"], "你是谁呀.")
        self.assertIn("不说出双方的名字，也不复述人物履历", messages[0]["content"])
        self.assertIn("这是用户的昵称，不是你的名字", messages[0]["content"])
        self.assertIn("回复里不要出现你或用户的姓名、昵称", messages[0]["content"])
        self.assertIn("不要凭人物背景编造用户到过的地方或两人共同经历", messages[0]["content"])
        named = build_context(character, history, "你叫什么名字？", now, 12000)
        self.assertNotIn("回复里不要出现你或用户的姓名、昵称", named[0]["content"])

    def test_unrecorded_shared_memory_question_has_explicit_evidence_limit(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        messages = build_context(character, [], "你还记得我们上次去哪了吗", now, 12000)
        self.assertIn("历史对话里若没有这件事的明确依据", messages[0]["content"])
        self.assertIn("不要提记录、检索或记忆库", messages[0]["content"])
        proof = build_context(character, [], "不是，你怎么证明", now, 12000)
        self.assertIn("不要为了证明身份举出未经确认的共同往事", proof[0]["content"])

    def test_sent_scheduled_message_text_is_not_used_as_user_history(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        messages = build_context(
            character, [], "你是谁呀", now, 12000,
            scheduled_messages=[{"updated_at": now, "text": "昨天的面试怎么样"}],
        )
        self.assertNotIn("面试", messages[0]["content"])
        self.assertIn("已发送定时消息的时间", messages[0]["content"])

    def test_repeated_identity_question_keeps_natural_prior_reply(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        history = [("你是谁呀.", "怎么，连我都认不出来了？", now)]
        messages = build_context(character, history, "你是谁呀.", now, 12000)
        self.assertEqual([message["role"] for message in messages],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(messages[2]["content"], "怎么，连我都认不出来了？")

    def test_same_question_next_day_does_not_reuse_temporary_answer(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        yesterday = "2026-12-02T19:00:00+08:00"
        today = "2026-12-03T19:00:00+08:00"
        history = [("晚饭吃什么？", "冰箱里有白菜，煮面吧。", yesterday)]
        messages = build_context(character, history, "晚饭吃什么？", today, 12000)
        self.assertEqual([message["role"] for message in messages], ["system", "user"])
        self.assertIn("上次问同一句是在另一天", messages[0]["content"])
        self.assertNotIn("冰箱里有白菜", messages[0]["content"])

    def test_raw_history_delete_hides_model_history_and_blocks_pending_work(self):
        first = self.message("first", "我以前喜欢蓝色")
        first_result = self.service.handle_message(first)
        second = self.message("second", "现在喜欢绿色")
        second_result = self.service.handle_message(second)
        pending, _ = self.repository.create_or_get(self.message("pending", "还在处理"))
        with self.assertRaisesRegex(MiraError, "raw_history_busy"):
            self.repository.delete_raw_history("user", "mira", [first_result.turn_id])
        self.repository.mark_failed(pending["id"], "test_failure")
        with self.assertRaisesRegex(MiraError, "raw_history_not_found"):
            self.repository.delete_raw_history("user", "mira", [first_result.turn_id, "missing"])
        self.assertEqual(self.repository.user_message(first_result.turn_id)["text"], first.text)
        self.assertEqual(self.repository.delete_raw_history(
            "user", "mira", [first_result.turn_id]
        ), 1)
        self.assertEqual(self.repository.user_message(first_result.turn_id)["text"], "")
        self.assertEqual(self.repository.assistant_message(first_result.turn_id)["text"], "")
        self.assertEqual(self.repository.history_before(
            self.repository.get_turn(second_result.turn_id), 10
        ), [])
        self.assertEqual(self.repository.user_messages_before(
            self.repository.get_turn(second_result.turn_id), 20
        )[0], 0)
        self.assertEqual(self.repository.connection.execute(
            "SELECT messages_json FROM task_runs WHERE turn_id=?", (second_result.turn_id,)
        ).fetchone()[0], "[]")
        with self.assertRaisesRegex(MiraError, "raw_history_deleted"):
            self.service.handle_message(first)

    def test_explicit_user_correction_takes_priority_in_context(self):
        character = json.loads(self.character_path.read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        history = [
            ("我们上次去了植物园。", "植物园那次啊。", now),
            ("不对，是博物馆。", "好，是博物馆。", now),
        ]
        messages = build_context(character, history, "上次去哪了？", now, 12000)
        self.assertIn("以更正后的说法为准", messages[0]["content"])
        self.assertIn("不对，是博物馆。", messages[-3]["content"])

    def test_save_failure_does_not_report_success(self):
        original = self.repository.finish

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("simulated disk failure")

        self.repository.finish = fail
        with self.assertRaisesRegex(MiraError, "storage_error"):
            self.service.handle_message(self.message("1", "你好"))
        self.repository.finish = original
        self.assertEqual(self.service.latest_turn("user", "mira")["status"], "pending")
        self.service.recover()
        turn = self.service.latest_turn("user", "mira")
        self.assertEqual(self.service.task_state.load(turn["id"])["status"], "waiting")
        self.assertEqual(self.repository.connection.execute(
            "SELECT error_code FROM model_calls WHERE turn_id=?",
            (turn["id"],),
        ).fetchone()[0], "interrupted")
        self.assertEqual(self.service.resume_turn(turn["id"], "user", "mira").status,
                         "completed")

    def test_empty_reply_and_invalid_character(self):
        self.provider.reply = "  "
        failed = self.service.handle_message(self.message("1", "你好"))
        self.assertEqual(failed.error_code, "empty_response")
        self.character_path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(MiraError, "invalid_character"):
            self.service.handle_message(self.message("2", "继续"))
        self.assertEqual(self.service.latest_turn("user", "mira")["id"], failed.turn_id)

    def test_preferences_and_corrections_survive_restart(self):
        nickname = self.service.set_preference("user", "mira", "nickname", "小墨")
        self.service.set_preference("user", "mira", "reply_style", "简短一些")
        self.service.set_preference("user", "mira", "avoid_topic", "考研")
        correction = self.service.set_preference(
            "user", "mira", "correction", "面试改为下午四点", "面试在下午三点"
        )
        self.assertEqual(len(self.service.list_preferences("user", "mira")), 4)
        self.assertEqual(self.service.list_preferences("other-user", "mira"), [])
        self.service.handle_message(self.message("1", "我几点面试？"))
        system = self.provider.calls[-1][0]["content"]
        self.assertIn("用户偏好的称呼：小墨", system)
        self.assertIn("用户希望的回复方式：简短一些", system)
        self.assertIn("用户不愿讨论的话题：考研", system)
        self.assertIn("当前以「面试改为下午四点」为准", system)
        self.repository.close()
        self.repository = ConversationRepository(self.settings.database_path)
        self.service = ConversationService(self.settings, self.repository, self.provider)
        self.assertEqual(len(self.service.list_preferences("user", "mira")), 4)
        self.service.remove_preference("user", "mira", correction["id"])
        self.service.remove_preference("user", "mira", nickname["id"])
        self.service.handle_message(self.message("2", "继续"))
        self.assertNotIn("用户已更正旧说法", self.provider.calls[-1][0]["content"])
        self.assertNotIn("用户偏好的称呼：小墨", self.provider.calls[-1][0]["content"])
        with self.assertRaisesRegex(MiraError, "preference_not_found"):
            self.service.remove_preference("user", "mira", correction["id"])

    def test_existing_database_gains_preference_table_without_losing_turns(self):
        first = self.service.handle_message(self.message("1", "原有对话"))
        with self.repository.connection:
            self.repository.connection.execute("DROP TABLE user_preferences")
            self.repository.connection.execute("DELETE FROM schema_migrations WHERE version=2")
        self.repository.close()
        self.repository = ConversationRepository(self.settings.database_path)
        self.service = ConversationService(self.settings, self.repository, self.provider)
        self.assertEqual(self.repository.get_turn(first.turn_id)["status"], "completed")
        self.assertEqual(self.service.list_preferences("user", "mira"), [])
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version=2"
        ).fetchone()[0], 1)

    def test_model_calls_preference_tool_then_writes_final_reply(self):
        call = {"id": "call-name", "type": "function", "function": {
            "name": "set_preference", "arguments": '{"kind":"nickname","value":"小墨"}'}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [call]}, 12, 3),
            ({"role": "assistant", "content": "好的，以后叫你小墨。"}, 20, 5),
        ]
        first = self.message("1", "以后叫我小墨。")
        result = self.service.handle_message(first)
        self.assertEqual(result.text, "好的，以后叫你小墨。")
        self.assertEqual(self.service.list_preferences("user", "mira")[0]["value"], "小墨")
        self.assertEqual(self.provider.calls[-1][-1]["role"], "tool")
        self.assertIn('"saved": true', self.provider.calls[-1][-1]["content"])
        self.assertEqual(self.service.handle_message(first), result)
        self.assertEqual(len(self.provider.calls), 2)

    def test_result_checklist_allows_longer_tool_work_and_creates_real_file(self):
        def call(call_id, name, arguments):
            return {"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}

        checklist = {"items": [{"id": "guide", "outcome": "已生成攻略文件",
                                "done_when": "文件存在", "status": "active"}]}
        self.provider.responses = [
            ({"role": "assistant", "content": None,
              "tool_calls": [call("todo-1", "update_todo", checklist)]}, 10, 4),
            ({"role": "assistant", "content": None,
              "tool_calls": [call("file-1", "create_text_file", {
                  "filename": "攻略.md", "content": "# 行程\n"})]}, 10, 4),
            ({"role": "assistant", "content": None,
              "tool_calls": [call("file-2", "append_text_file", {
                  "artifact_id": "placeholder", "content": "第一天出发。"})]}, 10, 4),
            ({"role": "assistant", "content": None,
              "tool_calls": [call("todo-2", "update_todo", {"items": [{
                  "id": "guide", "outcome": "已生成攻略文件", "done_when": "文件存在",
                  "status": "completed", "evidence": "file-1"}]})]}, 10, 4),
            ({"role": "assistant", "content": "攻略已生成。"}, 10, 4),
        ]
        original_append = self.provider.responses[2][0]["tool_calls"][0]

        def fill_artifact_id(messages, tools=None, max_output_tokens=None):
            if len(self.provider.calls) == 2:
                first_result = json.loads(messages[-1]["content"])
                original_append["function"]["arguments"] = json.dumps({
                    "artifact_id": first_result["artifact_id"], "content": "第一天出发。"
                }, ensure_ascii=False)
            return FakeProvider.generate(self.provider, messages, tools,
                                         max_output_tokens)

        with patch.object(self.provider, "generate", side_effect=fill_artifact_id):
            result = self.service.handle_message(self.message("task-1", "生成攻略文件"))
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.artifacts), 1)
        self.assertEqual(Path(result.artifacts[0]).read_text(encoding="utf-8"),
                         "# 行程\n第一天出发。")
        self.assertEqual(self.service.handle_message(self.message("task-1", "生成攻略文件")),
                         result)
        self.assertEqual(len(self.provider.calls), 5)
        self.assertEqual(self.provider.output_limits, [4096] * 5)
        self.assertEqual(self.service.task_state.load(result.turn_id)["todo"][0]["status"],
                         "completed")

    def test_requested_file_format_is_checked_against_artifact(self):
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [{
                "id": "file-call", "type": "function", "function": {
                    "name": "create_text_file",
                    "arguments": '{"filename":"攻略.md","content":"# 攻略"}',
                },
            }]}, 10, 4),
            ({"role": "assistant", "content": "PDF 已生成。"}, 10, 4),
        ]
        result = self.service.handle_message(self.message("pdf-1", "生成 PDF 文件"))
        self.assertIn("未生成所要求格式", result.text)
        self.assertTrue(result.artifacts[0].endswith(".md"))

    def test_file_tool_is_available_for_qq_delivery(self):
        result = self.service.handle_message(replace(
            self.message("qq-no-file", "生成攻略文件"), source="qq:app"))
        self.assertEqual(result.status, "completed")
        self.assertIn("create_text_file", [
            item["function"]["name"] for item in self.provider.tools[-1]
        ])

    def test_web_research_is_exposed_only_with_configured_key(self):
        self.service.prepare()
        turn, _ = self.repository.create_or_get(self.message("web-1", "查资料"))
        call = {"function": {"name": "web_research",
                             "arguments": '{"query":"上海博物馆开放时间"}'}}
        self.assertEqual(self.service._execute_tool(turn, call), {"error": "unknown_tool"})
        self.service = ConversationService(
            replace(self.settings, web_search_api_key="search-test-key"),
            self.repository, self.provider,
        )
        with patch("mira.conversation_tools.httpx.get") as get:
            get.return_value.json.return_value = {
                "grounding": {"generic": [{"url": "https://museum.example/open",
                                           "title": "开放信息",
                                           "snippets": ["周二开放"]}]},
                "sources": {"https://museum.example/open": {"age": ["", "2026-12-02"]}},
            }
            result = self.service._execute_tool(turn, call)
        self.assertEqual(result["results"][0]["source_date"], "2026-12-02")
        self.assertEqual(get.call_args.kwargs["headers"]["X-Subscription-Token"],
                         "search-test-key")

    def test_interrupted_task_resumes_from_saved_context(self):
        self.service.prepare()
        turn, _ = self.repository.create_or_get(self.message("resume-1", "完成任务"))
        original = [{"role": "system", "content": "继续任务"},
                    {"role": "user", "content": "完成任务"}]
        self.service.task_state.start(turn["id"], original)
        self.repository.recover_pending()
        self.assertEqual(self.repository.get_turn(turn["id"])["status"], "pending")
        self.assertEqual(self.service.task_state.load(turn["id"])["status"], "waiting")
        self.provider.reply = "任务已完成。"
        result = self.service.resume_turn(turn["id"], "user", "mira")
        self.assertEqual(result.text, "任务已完成。")
        self.assertEqual(self.provider.calls[-1], original)

    def test_cancelled_task_stops_before_next_model_call(self):
        self.service.prepare()
        turn, _ = self.repository.create_or_get(self.message("cancel-1", "完成任务"))
        self.service.task_state.start(turn["id"], [{"role": "user", "content": "完成任务"}])
        self.repository.recover_pending()
        self.assertTrue(self.service.task_state.request_cancel(turn["id"]))
        result = self.service.resume_turn(turn["id"], "user", "mira")
        self.assertEqual((result.status, result.error_code), ("failed", "cancelled"))
        self.assertEqual(self.provider.calls, [])

    def test_unknown_tool_outcome_is_not_reexecuted_after_restart(self):
        self.service.prepare()
        turn, _ = self.repository.create_or_get(self.message("resume-2", "保存任务"))
        self.service.task_state.start(turn["id"], [{"role": "user", "content": "保存任务"}])
        self.service.task_state.begin_tool_call(turn["id"], {
            "id": "pending-1", "function": {"name": "create_scheduled_task"},
        })
        self.repository.recover_pending()
        recovered = self.repository.get_turn(turn["id"])
        self.assertEqual(recovered["status"], "failed")
        self.assertEqual(recovered["error_code"], "tool_result_unknown")

    def test_qq_result_queues_text_and_file_for_delivery(self):
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [{
                "id": "file-call", "type": "function", "function": {
                    "name": "create_text_file",
                    "arguments": '{"filename":"攻略.md","content":"# 攻略"}',
                },
            }]}, 10, 4),
            ({"role": "assistant", "content": "攻略已生成。"}, 10, 4),
        ]
        result = self.service.handle_message(replace(
            self.message("qq-file", "生成攻略文件"), source="qq:app",
        ))
        rows = self.repository.connection.execute(
            "SELECT part,status FROM task_outbound WHERE turn_id=? ORDER BY part",
            (result.turn_id,),
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["status"] for row in rows}, {"pending"})
        self.assertTrue(self.service.task_state.claim_outbound(result.turn_id, "text"))
        self.assertFalse(self.service.task_state.claim_outbound(result.turn_id, "text"))
        self.service.task_state.finish_outbound(result.turn_id, "text", "submitted")
        self.assertEqual(len(self.repository.pending_outbound_turns("user", "mira", "qq:")),
                         1)

    def test_qq_quote_is_optional_model_decision(self):
        normal = self.service.handle_message(replace(
            self.message("1", "你好"), source="qq:123456"
        ))
        self.assertFalse(normal.quote_current_message)
        self.assertIn("quote_current_message", [
            tool["function"]["name"] for tool in self.provider.tools[0]
        ])
        quote_call = {"id": "quote-1", "type": "function", "function": {
            "name": "quote_current_message", "arguments": "{}"}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [quote_call]}, 12, 3),
            ({"role": "assistant", "content": "我指的是你刚才这句话。"}, 20, 5),
        ]
        quoted = self.service.handle_message(replace(
            self.message("2", "哪句话？"), source="qq:123456"
        ))
        self.assertTrue(quoted.quote_current_message)
        self.assertEqual(quoted.text, "我指的是你刚才这句话。")
        self.assertIn('"quote_current_message": true',
                      self.provider.calls[-1][-1]["content"])
        self.service.handle_message(self.message("3", "继续"))
        self.assertNotIn("quote_current_message", [
            tool["function"]["name"] for tool in self.provider.tools[-1]
        ])

    def test_follow_up_keeps_source_and_can_be_closed(self):
        self.service.prepare()
        self.repository.set_proactive_enabled("user", "mira", True)
        due = datetime.now(timezone.utc) + timedelta(days=1)
        expires = due + timedelta(days=1)
        create_call = {"id": "follow-up", "type": "function", "function": {
            "name": "create_follow_up", "arguments": json.dumps({
                "topic": "面试结束后问问结果", "due_at": due.isoformat(),
                "expires_at": expires.isoformat(),
            }, ensure_ascii=False),
        }}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [create_call]}, 12, 3),
            ({"role": "assistant", "content": "好，到时候再聊。"}, 20, 5),
        ]
        first = self.service.handle_message(self.message("1", "明天下午面试，之后可以问问我"))
        rows = self.repository.list_follow_ups("user", "mira")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_turn_id"], first.turn_id)
        self.assertEqual(rows[0]["topic"], "面试结束后问问结果")
        close_call = {"id": "close", "type": "function", "function": {
            "name": "close_follow_up", "arguments": json.dumps({
                "id": rows[0]["id"], "status": "resolved",
            }),
        }}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [close_call]}, 12, 3),
            ({"role": "assistant", "content": "知道了，不再跟进面试。"}, 20, 5),
        ]
        self.service.handle_message(self.message("2", "面试结束了，我已经收到结果"))
        self.assertEqual(self.repository.list_follow_ups("user", "mira"), [])
        self.assertEqual(self.repository.connection.execute(
            "SELECT status FROM follow_ups WHERE id=?", (rows[0]["id"],)
        ).fetchone()[0], "resolved")

    def test_contact_pause_survives_restart_and_expires(self):
        pause_call = {"id": "pause", "type": "function", "function": {
            "name": "pause_contact", "arguments": '{"period":"this_week"}'}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [pause_call]}, 12, 3),
            ({"role": "assistant", "content": "这周我等你来找我。"}, 20, 5),
        ]
        result = self.service.handle_message(self.message("1", "这周别主动找我"))
        self.assertEqual(result.status, "completed")
        self.assertTrue(self.service.is_contact_paused("user", "mira"))
        self.assertFalse(self.service.is_contact_paused("other-user", "mira"))
        pause = self.repository.get_contact_pause("user", "mira", datetime.now(timezone.utc))
        until = datetime.fromisoformat(pause["paused_until"])
        self.assertEqual(until.astimezone().weekday(), 0)
        self.assertEqual(until.astimezone().hour, 0)
        self.assertFalse(self.service.is_contact_paused("user", "mira", until))
        self.repository.close()
        self.repository = ConversationRepository(self.settings.database_path)
        self.service = ConversationService(self.settings, self.repository, self.provider)
        self.assertTrue(self.service.is_contact_paused("user", "mira"))
        self.service.handle_message(self.message("2", "现在聊两句"))
        self.assertIn("当前主动联系已暂停", self.provider.calls[-1][0]["content"])
        resume_call = {"id": "resume", "type": "function", "function": {
            "name": "resume_contact", "arguments": "{}"}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [resume_call]}, 12, 3),
            ({"role": "assistant", "content": "已恢复。"}, 20, 5),
        ]
        self.service.handle_message(self.message("3", "可以恢复主动联系了"))
        self.assertFalse(self.service.is_contact_paused("user", "mira"))

    def test_explicit_resume_applies_when_model_skips_tool(self):
        self.service.prepare()
        self.repository.set_contact_pause("user", "mira", None, "test")
        self.provider.reply = "好，主动联系恢复了。"
        result = self.service.handle_message(self.message("resume", "可以恢复主动联系了。"))
        self.assertEqual(result.text, "主动联系已恢复。")
        self.assertFalse(self.service.is_contact_paused("user", "mira"))
        self.assertEqual(self.repository.connection.execute(
            "SELECT source FROM contact_pauses WHERE user_id='user' AND character_id='mira'"
        ).fetchone()[0], "model:" + result.turn_id)

    def test_negated_resume_does_not_remove_pause(self):
        self.service.prepare()
        self.repository.set_contact_pause("user", "mira", None, "test")
        self.service.handle_message(self.message("no-resume", "暂时不要恢复主动联系。"))
        self.assertTrue(self.service.is_contact_paused("user", "mira"))

    def test_cross_day_history_has_message_times(self):
        first = replace(self.message("1", "今天下午三点面试"),
                        occurred_at="2026-11-18T15:00:00+08:00")
        second = replace(self.message("2", "下午还有事"),
                         occurred_at="2026-11-19T09:00:00+08:00")
        self.service.handle_message(first)
        self.service.handle_message(second)
        messages = self.provider.calls[-1]
        self.assertIn("当前消息时间：", messages[0]["content"])
        self.assertIn("2026-11-19", messages[0]["content"])
        self.assertIn("2026-11-18", messages[1]["content"])
        self.assertIn("今天下午三点面试", messages[1]["content"])
        self.assertIn("不要把不同日期的安排直接当作同一件事", messages[0]["content"])

    def test_history_tool_requires_model_call_and_model_final_reply(self):
        self.service.handle_message(self.message("1", "你好"))
        self.service.handle_message(self.message("2", "今天下午三点面试"))
        call = {"id": "call-history", "type": "function", "function": {
            "name": "get_recent_user_messages", "arguments": "{}"}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [call]}, 13, 2),
            ({"role": "assistant", "content": "你之前说了你好和下午三点面试。"}, 24, 8),
        ]
        question = self.message("3", "能回顾一下之前聊天吗？")
        result = self.service.handle_message(question)
        self.assertEqual(result.text, "你之前说了你好和下午三点面试。")
        tool_result = self.provider.calls[-1][-1]
        self.assertEqual(tool_result["role"], "tool")
        self.assertIn("今天下午三点面试", tool_result["content"])
        self.assertIn('"covers_all_saved_messages_in_current_database": true',
                      tool_result["content"])
        self.assertNotIn("能回顾一下之前聊天吗", tool_result["content"])
        self.assertNotIn("/exit", tool_result["content"])
        self.assertEqual(len(self.provider.calls), 4)
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM model_calls WHERE turn_id=?", (result.turn_id,)
        ).fetchone()[0], 2)
        self.assertEqual(self.service.handle_message(question).text, result.text)

    def test_invalid_model_tool_arguments_do_not_change_preferences(self):
        call = {"id": "call-invalid", "type": "function", "function": {
            "name": "set_preference", "arguments": '{"kind":"nickname","value":123}'}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [call]}, 10, 2),
            ({"role": "assistant", "content": "我没能保存这条称呼。"}, 15, 5),
        ]
        result = self.service.handle_message(self.message("1", "以后叫我小墨"))
        self.assertEqual(result.text, "我没能保存这条称呼。")
        self.assertEqual(self.service.list_preferences("user", "mira"), [])
        self.assertIn("invalid_tool_arguments", self.provider.calls[-1][-1]["content"])

    def test_tool_round_limit_fails_without_local_reply(self):
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call-{index}", "type": "function", "function": {
                    "name": "get_recent_user_messages", "arguments": "{}"
                },
            }]}, 10, 2)
            for index in range(4)
        ]
        result = self.service.handle_message(self.message("1", "聊聊之前的事"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "tool_round_limit")
        self.assertIsNone(self.repository.assistant_message(result.turn_id))
        self.assertEqual(len(self.provider.calls), 4)

    def test_visible_preference_position_survives_database_id_gap(self):
        self.service.set_preference("user", "mira", "nickname", "小墨")
        style = self.service.set_preference("user", "mira", "reply_style", "简短")
        self.service.remove_preference("user", "mira", style["id"])
        correction = self.service.set_preference(
            "user", "mira", "correction", "测试代号是蓝色", "测试代号是红色"
        )
        self.assertEqual(correction["id"], 3)
        list_call = {"id": "call-list", "type": "function", "function": {
            "name": "list_preferences", "arguments": "{}"}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [list_call]}, 10, 2),
            ({"role": "assistant", "content": "1. 小墨；2. 蓝色更正。"}, 15, 5),
        ]
        self.service.handle_message(self.message("1", "/preferences"))
        listed = json.loads(self.provider.calls[-1][-1]["content"])["preferences"]
        self.assertEqual([item["position"] for item in listed], [1, 2])
        self.assertEqual([item["kind"] for item in listed], ["nickname", "correction"])
        remove_call = {"id": "call-remove", "type": "function", "function": {
            "name": "remove_preference", "arguments": '{"position":2}'}}
        self.provider.responses = [
            ({"role": "assistant", "content": None, "tool_calls": [remove_call]}, 10, 2),
            ({"role": "assistant", "content": "已撤销第二条更正。"}, 15, 5),
        ]
        result = self.service.handle_message(self.message("2", "/remove 2"))
        self.assertEqual(result.text, "已撤销第二条更正。")
        self.assertEqual([row["kind"] for row in self.service.list_preferences("user", "mira")],
                         ["nickname"])


if __name__ == "__main__":
    unittest.main()
