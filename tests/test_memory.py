import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mira.config import Settings, load_character
from mira.conversation import ConversationService
from mira.memory import MemoryService
from mira.models import MessageInput, MiraError
from mira.server import MemoryBatchInput, create_app
from mira.standalone import MiraRuntime
from mira.storage import ConversationRepository


class MemoryProvider:
    def __init__(self):
        self.responses = []
        self.calls = []

    def generate(self, messages, tools=None, max_output_tokens=None):
        self.calls.append((messages, tools, max_output_tokens))
        if tools is not None:
            return {"role": "assistant", "content": "收到"}, 1, 1
        return {"role": "assistant", "content": json.dumps(
            self.responses.pop(0), ensure_ascii=False
        )}, 1, 1


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        character_path = root / "character.json"
        character_path.write_text(json.dumps({
            "character_id": "mira", "display_name": "Mira",
            "personality": "温柔", "speaking_style": "自然",
            "background": "虚构角色", "boundaries": "尊重用户",
        }, ensure_ascii=False), encoding="utf-8")
        self.settings = Settings("https://example.test/v1", "test", "fake",
                                 str(root / "memory.sqlite3"), str(character_path))
        self.repository = ConversationRepository(self.settings.database_path)
        self.provider = MemoryProvider()
        self.conversation = ConversationService(self.settings, self.repository, self.provider)
        self.local_now = datetime.now().astimezone().replace(
            hour=2, minute=30, second=0, microsecond=0
        ) + timedelta(days=1)
        self.memory = MemoryService(self.settings, self.repository, self.provider,
                                    clock=lambda: self.local_now)

    def tearDown(self):
        self.repository.close()
        self.temp.cleanup()

    def add_turn(self, key, text):
        return self.conversation.handle_message(MessageInput(
            "user", "mira", "test", key, text,
            datetime.now(timezone.utc).isoformat(),
        ))

    def proposal(self, turn_id, evidence, kind="important_event"):
        return {"items": [{
            "turn_id": turn_id, "kind": kind, "claim_mode": "asserted",
            "subject": "user", "content": evidence, "evidence": evidence,
            "fact_key": "exam" if kind == "important_event" else None,
            "topics": ["面试"], "sensitivity": "ordinary",
        }], "handoff": "面试结果待聊"}

    def test_idle_extract_restart_consolidate_and_recall(self):
        turn = self.add_turn("1", "明天有重要面试")
        self.provider.responses.append(self.proposal(turn.turn_id, "明天有重要面试"))
        self.assertEqual(self.memory.run_due(), 1)
        self.assertEqual(self.memory.run_due(), 0)
        item = self.memory.list_memories("user", "mira")[0]
        self.assertEqual(self.memory.source("user", "mira", item["id"])[0]["text"],
                         "明天有重要面试")
        self.assertEqual(self.memory.handoff("user", "mira"), "面试结果待聊")
        self.repository.close()
        self.repository = ConversationRepository(self.settings.database_path)
        self.memory = MemoryService(self.settings, self.repository, self.provider,
                                    clock=lambda: self.local_now)
        self.local_now += timedelta(hours=1)
        self.provider.responses.append({
            "gist": "用户有一次重要面试", "cue": "面试", "links": [],
        })
        self.assertEqual(self.memory.run_due(), 0)
        self.assertEqual(self.memory.list_memories("user", "mira")[0]["content"],
                         "用户有一次重要面试")
        self.assertEqual([
            row["stage"] for row in self.repository.connection.execute(
                "SELECT stage FROM memory_model_calls ORDER BY created_at, rowid"
            )
        ], ["extract", "consolidate"])
        self.assertEqual(self.memory.recall("user", "mira", "面试怎么样了")[0]["id"],
                         item["id"])
        self.assertEqual(self.memory.recall("other", "mira", "面试怎么样了"), [])

    def test_source_backed_character_update_applies_on_next_turn(self):
        turn = self.add_turn("style", "以后你说话可以俏皮一点，但别一直开玩笑。")
        proposal = self.proposal(turn.turn_id, "以后你说话可以俏皮一点，但别一直开玩笑。")
        proposal["character_updates"] = [{
            "turn_id": turn.turn_id, "field": "speaking_style",
            "value": "语气可以俏皮一点，严肃话题收起玩笑。",
            "evidence": "以后你说话可以俏皮一点，但别一直开玩笑。",
        }]
        self.provider.responses.append(proposal)
        self.assertEqual(self.memory.run_due(), 1)
        base = load_character(self.settings.character_path)
        self.assertEqual(base["speaking_style"], "自然")
        self.assertEqual(self.memory.repository.effective_character(base, "user", "mira")
                         ["speaking_style"], "语气可以俏皮一点，严肃话题收起玩笑。")
        self.assertEqual(self.memory.repository.effective_character(base, "other", "mira")
                         ["speaking_style"], "自然")
        self.add_turn("next", "今天怎么样？")
        self.assertIn("语气可以俏皮一点，严肃话题收起玩笑。",
                      self.provider.calls[-1][0][0]["content"])
        memory_id = self.memory.list_memories("user", "mira")[0]["id"]
        self.memory.repository.forget("user", "mira", memory_id)
        self.assertEqual(self.memory.repository.effective_character(base, "user", "mira")
                         ["speaking_style"], "自然")
        self.assertEqual(self.memory.repository.character_revisions("user", "mira")[0]["value"], "")

    def test_character_update_without_source_is_rejected(self):
        turn = self.add_turn("style", "随便聊聊")
        proposal = self.proposal(turn.turn_id, "随便聊聊")
        proposal["character_updates"] = [{
            "turn_id": turn.turn_id, "field": "personality",
            "value": "热情", "evidence": "用户希望更热情",
        }]
        self.provider.responses.append(proposal)
        self.assertEqual(self.memory.run_due(), 1)
        self.assertEqual(self.memory.repository.effective_character(
            load_character(self.settings.character_path), "user", "mira"
        )["personality"], "温柔")

    def test_core_personality_and_fictional_background_can_evolve(self):
        text = "我们约定你更有主见，故事设定里你住在海边小城。"
        turn = self.add_turn("identity", text)
        proposal = self.proposal(turn.turn_id, text)
        proposal["character_updates"] = [
            {"turn_id": turn.turn_id, "field": "personality",
             "value": "温柔，也有自己的判断。", "evidence": text},
            {"turn_id": turn.turn_id, "field": "background",
             "value": "虚构故事里住在海边小城。", "evidence": text},
        ]
        self.provider.responses.append(proposal)
        self.assertEqual(self.memory.run_due(), 1)
        effective = self.memory.repository.effective_character(
            load_character(self.settings.character_path), "user", "mira"
        )
        self.assertEqual(effective["personality"], "温柔，也有自己的判断。")
        self.assertEqual(effective["background"], "虚构故事里住在海边小城。")

    def test_extract_five_turns_uses_larger_output_limit(self):
        turns = [self.add_turn(str(index), f"今天聊了话题{index}")
                 for index in range(5)]
        self.provider.responses.append({"items": [
            {"turn_id": turn.turn_id, "kind": "daily_fragment",
             "claim_mode": "asserted", "subject": "user",
             "content": f"今天聊了话题{index}", "evidence": f"今天聊了话题{index}",
             "fact_key": None, "topics": [], "sensitivity": "ordinary"}
            for index, turn in enumerate(turns)
        ], "handoff": ""})
        self.assertEqual(self.memory.run_due(), 5)
        self.assertEqual(self.provider.calls[-1][2], 2048)
        self.assertEqual(len(self.memory.list_memories("user", "mira")), 5)

    def test_invalid_evidence_retries_without_memory(self):
        turn = self.add_turn("1", "普通聊天")
        self.provider.responses.append(self.proposal(turn.turn_id, "不存在的原话"))
        self.assertEqual(self.memory.run_due(), 0)
        self.assertEqual(self.memory.list_memories("user", "mira"), [])
        job = self.repository.connection.execute(
            "SELECT status,attempts FROM memory_jobs WHERE turn_id=?", (turn.turn_id,)
        ).fetchone()
        self.assertEqual((job["status"], job["attempts"]), ("pending", 1))

    def test_forget_suppresses_history_and_follow_up(self):
        turn = self.add_turn("1", "记住我的面试在下午三点")
        source_turn = self.repository.get_turn(turn.turn_id)
        memory_id = self.memory.remember(source_turn, "我的面试在下午三点", "plan")
        self.assertTrue(self.memory.list_memories("user", "mira"))
        self.add_turn("recall", "面试在下午三点吗")
        current = self.add_turn("2", "忘记那次面试")
        self.memory.forget("user", "mira", memory_id, current.turn_id)
        self.assertEqual(self.memory.list_memories("user", "mira"), [])
        self.assertEqual(self.repository.user_messages_before(
            self.repository.get_turn(current.turn_id), 20
        )[0], 0)
        self.assertEqual(self.repository.recent_completed_messages(
            "user", "mira", 5, for_context=True
        ), [])

    def test_bulk_forget_keeps_unselected_memory_from_shared_source(self):
        turn = self.add_turn("shared", "我喜欢蓝色，也喜欢散步")
        source = self.repository.get_turn(turn.turn_id)
        first = self.memory.remember(source, "我喜欢蓝色", "interest")
        second = self.memory.remember(source, "也喜欢散步", "interest")
        with self.assertRaisesRegex(MiraError, "memory_not_found"):
            self.memory.repository.forget_many("user", "mira", [first, "missing"])
        self.assertEqual(self.memory.repository.get_item(
            "user", "mira", first
        )["status"], "active")
        self.assertEqual(self.memory.repository.forget_many("user", "mira", [first]), 1)
        self.assertEqual(self.memory.repository.get_item(
            "user", "mira", second
        )["status"], "active")
        self.assertEqual(len(self.memory.repository.source_texts(
            "user", "mira", second
        )), 1)
        self.assertIsNone(self.repository.connection.execute(
            "SELECT 1 FROM memory_suppressions WHERE turn_id=?", (turn.turn_id,)
        ).fetchone())
        self.assertIsNotNone(self.repository.connection.execute(
            "SELECT 1 FROM context_hidden_turns WHERE turn_id=?", (turn.turn_id,)
        ).fetchone())
        next_turn = self.add_turn("after-shared", "我喜欢什么？")
        self.assertNotIn("我喜欢蓝色，也喜欢散步", [
            user for user, _, _ in self.repository.history_before(
                self.repository.get_turn(next_turn.turn_id), 10
            )
        ])

    def test_correcting_one_fact_hides_shared_raw_turn_but_keeps_other_fact(self):
        source = self.add_turn("shared-correction", "我喜欢蓝色，也喜欢散步")
        turn = self.repository.get_turn(source.turn_id)
        color = self.memory.remember(turn, "我喜欢蓝色", "interest")
        walk = self.memory.remember(turn, "也喜欢散步", "interest")
        correction = self.add_turn("correction", "更正，我喜欢绿色")
        self.memory.correct("user", "mira", color, correction.turn_id, "我喜欢绿色")
        self.assertIsNone(self.repository.connection.execute(
            "SELECT 1 FROM memory_suppressions WHERE turn_id=?", (source.turn_id,)
        ).fetchone())
        self.assertIsNotNone(self.repository.connection.execute(
            "SELECT 1 FROM context_hidden_turns WHERE turn_id=?", (source.turn_id,)
        ).fetchone())
        self.assertEqual(self.repository.connection.execute(
            "SELECT status FROM memory_jobs WHERE turn_id=?", (source.turn_id,)
        ).fetchone()[0], "completed")
        self.assertEqual(self.memory.repository.get_item("user", "mira", walk)["status"],
                         "active")
        self.assertEqual(self.memory.source("user", "mira", walk)[0]["text"],
                         "也喜欢散步")
        next_turn = self.add_turn("after-correction", "我喜欢什么？")
        history = self.repository.history_before(self.repository.get_turn(next_turn.turn_id), 10)
        self.assertNotIn("我喜欢蓝色，也喜欢散步", [user for user, _, _ in history])
        self.assertEqual(self.repository.user_messages_before(
            self.repository.get_turn(next_turn.turn_id), 20
        )[0], 1)

    def test_clear_memories_keeps_other_user_and_stops_pending_extraction(self):
        own = self.add_turn("own", "记住我喜欢蓝色")
        own_id = self.memory.remember(
            self.repository.get_turn(own.turn_id), "我喜欢蓝色", "interest"
        )
        other = self.conversation.handle_message(MessageInput(
            "other", "mira", "test", "other", "我喜欢散步",
            datetime.now(timezone.utc).isoformat(),
        ))
        other_id = self.memory.remember(
            self.repository.get_turn(other.turn_id), "我喜欢散步", "interest"
        )
        pending = self.add_turn("pending", "这个消息尚未整理")
        self.assertEqual(self.memory.repository.forget_many("user", "mira"), 1)
        self.assertEqual(self.memory.repository.list_for_admin("user", "mira"), [])
        self.assertEqual(self.memory.repository.get_item(
            "user", "mira", own_id
        )["status"], "forgotten")
        self.assertEqual(self.memory.repository.get_item(
            "other", "mira", other_id
        )["status"], "active")
        self.assertEqual(self.repository.connection.execute(
            "SELECT status FROM memory_jobs WHERE turn_id=?", (pending.turn_id,)
        ).fetchone()["status"], "completed")
        self.assertIsNotNone(self.repository.connection.execute(
            "SELECT 1 FROM memory_suppressions WHERE turn_id=?", (pending.turn_id,)
        ).fetchone())
        hidden = self.add_turn("hidden", "记住我喜欢雨天")
        hidden_id = self.memory.remember(
            self.repository.get_turn(hidden.turn_id), "我喜欢雨天", "interest"
        )
        self.memory.repository.suppress_turn(hidden.turn_id)
        self.assertEqual(self.memory.repository.list_for_admin("user", "mira"), [])
        self.assertEqual(self.memory.repository.forget_many("user", "mira"), 0)
        self.assertEqual(self.memory.repository.get_item(
            "user", "mira", hidden_id
        )["status"], "forgotten")

    def test_deleted_source_cannot_be_saved_by_inflight_extraction(self):
        turn = self.add_turn("inflight", "我喜欢蓝色")
        stale = self.memory.repository.pending_turns(
            "9999-01-01T00:00:00+00:00", "9999-01-01T00:00:00+00:00"
        )
        self.assertEqual([row["turn_id"] for row in stale], [turn.turn_id])
        second = ConversationRepository(self.settings.database_path)
        try:
            self.assertEqual(second.delete_raw_history("user", "mira", [turn.turn_id]), 1)
        finally:
            second.close()
        with self.assertRaises(MiraError) as error:
            self.memory.repository.save_batch(stale, [{
                "turn_id": turn.turn_id, "kind": "interest", "claim_mode": "asserted",
                "status": "active", "subject": "user", "content": "我喜欢蓝色",
                "evidence": "我喜欢蓝色", "fact_key": None, "topics": [],
                "sensitivity": "ordinary", "importance": 0.8,
            }])
        self.assertEqual(error.exception.code, "memory_source_hidden")
        self.assertEqual(self.memory.repository.list_for_admin("user", "mira"), [])

    def test_cleared_memory_is_not_reintroduced_by_prior_proactive_text(self):
        source = self.add_turn("interview", "明天有面试")
        self.memory.remember(
            self.repository.get_turn(source.turn_id), "明天有面试", "plan"
        )
        self.repository.reserve_opportunity("user", "mira", "old-contact")
        self.repository.finish_opportunity(
            "user", "mira", "old-contact", "sent", text="昨天的面试别紧张"
        )
        self.memory.repository.forget_many("user", "mira")
        self.add_turn("identity", "你是谁呀")
        system = self.provider.calls[-1][0][0]["content"]
        self.assertNotIn("面试", system)
        self.assertIn("上次主动联系时间", system)

    def test_admin_bulk_routes_use_the_current_character(self):
        root = Path(self.temp.name)
        (root / '.env').write_text(
            'MIRA_CHARACTER_PATH=character.json\nMIRA_DATABASE_PATH=memory.sqlite3\n',
            encoding='utf-8',
        )
        first = self.conversation.handle_message(MessageInput(
            "local-user", "mira", "test", "first", "我喜欢蓝色",
            datetime.now(timezone.utc).isoformat(),
        ))
        first_id = self.memory.remember(
            self.repository.get_turn(first.turn_id), "我喜欢蓝色", "interest"
        )
        app = create_app(root, MiraRuntime(root))
        delete = next(route.endpoint for route in app.routes
                      if route.path == '/api/memories/bulk-delete')
        clear = next(route.endpoint for route in app.routes
                     if route.path == '/api/memories/clear')
        self.assertEqual(delete(MemoryBatchInput(ids=[first_id])), {"deleted": 1})
        second = self.conversation.handle_message(MessageInput(
            "local-user", "mira", "test", "second", "我喜欢散步",
            datetime.now(timezone.utc).isoformat(),
        ))
        self.memory.remember(
            self.repository.get_turn(second.turn_id), "我喜欢散步", "interest"
        )
        self.assertEqual(clear(), {"deleted": 1})
        self.assertEqual(self.memory.repository.list_for_admin("local-user", "mira"), [])

    def test_conflicting_fact_is_not_recalled_as_current(self):
        first = self.add_turn("1", "面试在下午三点")
        second = self.add_turn("2", "面试在下午四点")
        for result, text in ((first, "面试在下午三点"), (second, "面试在下午四点")):
            row = self.repository.connection.execute(
                "SELECT t.id AS turn_id,t.user_id,t.character_id,m.text,m.occurred_at "
                "FROM turns t JOIN messages m ON m.turn_id=t.id AND m.role='user' "
                "WHERE t.id=?", (result.turn_id,)
            ).fetchone()
            self.memory.repository.save_batch([row], [{
                "turn_id": result.turn_id, "kind": "important_event",
                "claim_mode": "asserted", "status": "active", "subject": "user",
                "content": text, "evidence": text, "fact_key": "interview_time",
                "topics": ["面试"], "sensitivity": "ordinary", "importance": 0.75,
            }])
        self.assertEqual(self.memory.recall("user", "mira", "面试时间"), [])
        statuses = {row[0] for row in self.repository.connection.execute(
            "SELECT status FROM memory_items"
        )}
        self.assertEqual(statuses, {"disputed"})
        self.assertEqual(len(self.memory.list_memories("user", "mira")), 2)
        repeated = self.add_turn("3", "面试在下午三点")
        repeated_row = self.repository.connection.execute(
            "SELECT t.id AS turn_id,t.user_id,t.character_id,m.text,m.occurred_at "
            "FROM turns t JOIN messages m ON m.turn_id=t.id AND m.role='user' "
            "WHERE t.id=?", (repeated.turn_id,)
        ).fetchone()
        self.memory.repository.save_batch([repeated_row], [{
            "turn_id": repeated.turn_id, "kind": "important_event",
            "claim_mode": "asserted", "status": "active", "subject": "user",
            "content": "面试在下午三点", "evidence": "面试在下午三点",
            "fact_key": "interview_time", "topics": ["面试"],
            "sensitivity": "ordinary", "importance": 0.75,
        }])
        self.assertEqual(self.memory.recall("user", "mira", "面试时间"), [])
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM memory_items"
        ).fetchone()[0], 2)

    def test_same_fact_repeated_on_another_day_gains_bounded_importance(self):
        for day in range(4):
            result = self.conversation.handle_message(MessageInput(
                "user", "mira", "test", str(day), "我在准备面试",
                (datetime.now(timezone.utc) - timedelta(days=4 - day)).isoformat(),
            ))
            row = self.repository.connection.execute(
                "SELECT t.id AS turn_id,t.user_id,t.character_id,m.text,m.occurred_at "
                "FROM turns t JOIN messages m ON m.turn_id=t.id AND m.role='user' "
                "WHERE t.id=?", (result.turn_id,)
            ).fetchone()
            self.memory.repository.save_batch([row], [{
                "turn_id": result.turn_id, "kind": "interest",
                "claim_mode": "asserted", "status": "active", "subject": "user",
                "content": "我在准备面试", "evidence": "我在准备面试",
                "fact_key": "exam_preparation", "topics": ["面试"],
                "sensitivity": "ordinary", "importance": 0.35,
            }])
        items = self.repository.connection.execute(
            "SELECT importance FROM memory_items"
        ).fetchall()
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["importance"], 0.55)

    def test_explicit_remember_is_idempotent(self):
        turn = self.add_turn("1", "请记住我喜欢蓝色")
        row = self.repository.get_turn(turn.turn_id)
        first = self.memory.remember(row, "我喜欢蓝色", "interest")
        self.assertEqual(self.memory.remember(row, "我喜欢蓝色", "interest"), first)
        self.assertEqual(self.repository.connection.execute(
            "SELECT COUNT(*) FROM memory_items"
        ).fetchone()[0], 1)
        self.assertEqual(self.memory.recall("user", "mira", "蓝色呢")[0]["id"], first)
        self.add_turn("2", "蓝色呢")
        self.assertIn("我喜欢蓝色", self.provider.calls[-1][0][0]["content"])

    def test_admin_organization_and_merge_preserve_evidence(self):
        first = self.add_turn("organize-1", "我喜欢蓝色")
        second = self.add_turn("organize-2", "蓝色是我喜欢的颜色")
        first_id = self.memory.remember(
            self.repository.get_turn(first.turn_id), "我喜欢蓝色", "interest"
        )
        second_id = self.memory.remember(
            self.repository.get_turn(second.turn_id), "蓝色是我喜欢的颜色", "interest"
        )
        store = self.memory.repository
        store.organize("user", "mira", first_id, "个人喜好", "user_fact")
        store.organize("user", "mira", second_id, "个人喜好", "user_fact")
        self.assertEqual(store.get_item("user", "mira", first_id)["category"], "个人喜好")
        self.assertEqual(store.get_item("user", "mira", first_id)["importance"], 0.55)
        store.merge("user", "mira", first_id, second_id)
        self.assertEqual(store.get_item("user", "mira", second_id)["status"], "superseded")
        self.assertEqual(len(store.source_texts("user", "mira", first_id)), 2)
        self.assertEqual(len(store.list_for_admin("user", "mira")), 1)
        self.assertEqual(len(self.memory.recall("user", "mira", "我喜欢蓝色")), 1)

    def test_candidate_requires_review_before_confirmation(self):
        turn = self.add_turn("candidate-1", "有人说我喜欢蓝色")
        row = self.repository.connection.execute(
            "SELECT t.id AS turn_id,t.user_id,t.character_id,m.text,m.occurred_at "
            "FROM turns t JOIN messages m ON m.turn_id=t.id AND m.role='user' "
            "WHERE t.id=?", (turn.turn_id,),
        ).fetchone()
        self.memory.repository.save_batch([row], [{
            "turn_id": turn.turn_id, "kind": "interest", "claim_mode": "quote",
            "status": "candidate", "subject": "user", "content": "我喜欢蓝色",
            "evidence": "我喜欢蓝色", "fact_key": None, "topics": ["蓝色"],
            "sensitivity": "ordinary", "importance": 0.35,
        }])
        item = self.memory.repository.list_for_admin("user", "mira")[0]
        self.assertEqual(item["status"], "candidate")
        self.assertEqual(self.memory.recall("user", "mira", "蓝色"), [])
        with self.assertRaisesRegex(MiraError, "invalid_memory_confirmation"):
            self.memory.repository.organize("user", "mira", item["id"], "待核对", "interest", True)
        corrected_id = self.memory.repository.correct_from_admin(
            "user", "mira", item["id"], "我喜欢蓝色"
        )
        self.assertEqual(self.memory.repository.get_item(
            "user", "mira", corrected_id
        )["status"], "active")

    def test_editing_one_memory_keeps_other_memory_from_same_turn(self):
        turn = self.add_turn("shared-source", "我喜欢蓝色，也喜欢散步")
        source = self.repository.get_turn(turn.turn_id)
        first_id = self.memory.remember(source, "我喜欢蓝色", "interest")
        second_id = self.memory.remember(source, "也喜欢散步", "interest")
        self.memory.repository.correct_from_admin(
            "user", "mira", first_id, "我喜欢绿色"
        )
        remaining = self.memory.repository.get_item("user", "mira", second_id)
        self.assertEqual(remaining["status"], "active")
        self.assertEqual(len(self.memory.repository.source_texts(
            "user", "mira", second_id
        )), 1)

    def test_correction_replaces_old_view_and_source(self):
        old_turn = self.add_turn("1", "我喜欢蓝色")
        old_id = self.memory.remember(
            self.repository.get_turn(old_turn.turn_id), "我喜欢蓝色", "interest"
        )
        correction = self.add_turn("2", "更正，我喜欢绿色")
        new_id = self.memory.correct(
            "user", "mira", old_id, correction.turn_id, "我喜欢绿色"
        )
        self.assertEqual([item["id"] for item in self.memory.list_memories(
            "user", "mira"
        )], [new_id])
        self.assertEqual(self.memory.source("user", "mira", new_id)[0]["text"],
                         "更正，我喜欢绿色")
        self.assertEqual(self.repository.user_messages_before(
            self.repository.get_turn(correction.turn_id), 20
        )[0], 0)

    def test_admin_correction_preserves_source_without_entering_chat_history(self):
        original = self.add_turn("admin-source", "我喜欢蓝色")
        old_id = self.memory.remember(
            self.repository.get_turn(original.turn_id), "我喜欢蓝色", "interest"
        )
        new_id = self.memory.repository.correct_from_admin(
            "user", "mira", old_id, "我喜欢绿色"
        )
        self.assertEqual(self.memory.source("user", "mira", new_id)[0]["text"],
                         "我喜欢绿色")
        admin_turn = self.repository.connection.execute(
            "SELECT id FROM turns WHERE source='admin'"
        ).fetchone()
        self.assertIsNotNone(admin_turn)
        self.assertEqual(self.repository.connection.execute(
            "SELECT status FROM memory_jobs WHERE turn_id=?", (admin_turn["id"],)
        ).fetchone()["status"], "completed")
        next_turn = self.add_turn("after-admin", "你还记得吗")
        history = self.repository.user_messages_before(
            self.repository.get_turn(next_turn.turn_id), 20
        )[1]
        self.assertTrue(all(row["text"] != "我喜欢绿色" for row in history))

    def test_old_daily_fragment_fades_but_important_event_remains_recallable(self):
        self.local_now = datetime.now().astimezone()
        for key, content, days, kind, importance in (
            ("daily", "今天买了面包", 7, "daily_fragment", 0.1),
            ("event", "我那次重要面试", 180, "important_event", 0.75),
        ):
            result = self.conversation.handle_message(MessageInput(
                "user", "mira", "test", key, content,
                (self.local_now - timedelta(days=days)).isoformat(),
            ))
            row = self.repository.connection.execute(
                "SELECT t.id AS turn_id,t.user_id,t.character_id,m.text,m.occurred_at "
                "FROM turns t JOIN messages m ON m.turn_id=t.id AND m.role='user' "
                "WHERE t.id=?", (result.turn_id,)
            ).fetchone()
            self.memory.repository.save_batch([row], [{
                "turn_id": result.turn_id, "kind": kind,
                "claim_mode": "asserted", "status": "active", "subject": "user",
                "content": content, "evidence": content, "fact_key": None,
                "topics": [], "sensitivity": "ordinary", "importance": importance,
            }])
        self.assertEqual(self.memory.recall("user", "mira", "今天买了面包"), [])
        self.assertEqual(len(self.memory.recall(
            "user", "mira", "还记得我那次重要面试吗"
        )), 1)

    def test_closing_follow_up_resolves_the_single_source_plan(self):
        turn = self.add_turn("1", "明天要去面试")
        source = self.repository.get_turn(turn.turn_id)
        memory_id = self.memory.remember(source, "明天要去面试", "plan")
        now = datetime.now(timezone.utc)
        follow_up = self.repository.add_follow_up(
            source, "面试", (now + timedelta(hours=1)).isoformat(),
            (now + timedelta(days=1)).isoformat(),
        )
        self.repository.close_follow_up("user", "mira", follow_up["id"], "resolved")
        item = self.memory.repository.get_item("user", "mira", memory_id)
        self.assertEqual(item["status"], "resolved")

    def test_conversation_memory_tools_use_current_turn_evidence(self):
        turn = self.add_turn("1", "请记住我喜欢蓝色")
        row = self.repository.get_turn(turn.turn_id)
        call = {"function": {"name": "remember_memory", "arguments": json.dumps({
            "content": "我喜欢蓝色", "kind": "interest",
        }, ensure_ascii=False)}}
        result = self.conversation._execute_tool(row, call)
        self.assertTrue(result["saved"])
        self.assertEqual(self.conversation._execute_tool(row, {"function": {
            "name": "get_memory_source", "arguments": json.dumps({"id": result["id"]}),
        }})["sources"][0]["text"], "请记住我喜欢蓝色")
        invalid = self.conversation._execute_tool(row, {"function": {
            "name": "remember_memory", "arguments": json.dumps({
                "content": "我喜欢红色", "kind": "interest",
            }, ensure_ascii=False),
        }})
        self.assertEqual(invalid, {"error": "invalid_memory_evidence"})


if __name__ == "__main__":
    unittest.main()
