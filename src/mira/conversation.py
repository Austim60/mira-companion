"""Channel-independent orchestration of one conversation turn."""

import json
import re
import sqlite3
from datetime import datetime, timezone

from .config import load_character
from .context import build_context
from .conversation_tools import build_conversation_registry
from .memory import MemoryService
from .models import ConversationResult, MiraError
from .scheduled import ScheduledTaskService
from .task_state import TaskStateStore


FILE_REQUEST = re.compile(
    r"(?:生成|制作|创建|输出|导出|发送|发给我).{0,20}(?:文件|文档|PDF|DOCX|Markdown|TXT)",
    re.IGNORECASE,
)
FILE_FORMAT = re.compile(r"\b(?:PDF|DOCX|Markdown|TXT)\b|(?:\.md|\.txt)", re.IGNORECASE)
RESUME_CONTACT_REQUEST = re.compile(
    r"^\s*(?:可以|请|现在|帮我)?\s*恢复主动联系(?:了|吧)?[。！!?？\s]*$"
)


class ConversationService:
    """Persist input before generation and expose explicit failure and retry states."""

    def __init__(self, settings, repository, provider, on_progress=None):
        self.settings = settings
        self.repository = repository
        self.provider = provider
        self.on_progress = on_progress
        self.memory = MemoryService(settings, repository, provider)
        self.task_state = TaskStateStore(repository)
        self.tools = build_conversation_registry(self)

    def _character(self, user_id=None):
        character = load_character(self.settings.character_path)
        self.repository.bind_character(character["character_id"], self.settings.character_path)
        if user_id is not None:
            character = self.memory.repository.effective_character(
                character, user_id, character["character_id"]
            )
        return character

    def recover(self):
        try:
            self.repository.recover_pending()
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def prepare(self):
        """Validate the configured character and bind its stable identity."""
        try:
            return self._character()
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def handle_message(self, message):
        if not all((message.user_id.strip(), message.character_id.strip(),
                    message.source.strip(), message.source_message_id.strip(), message.text.strip())):
            raise MiraError("invalid_message")
        try:
            when = datetime.fromisoformat(message.occurred_at)
        except ValueError as exc:
            raise MiraError("invalid_message") from exc
        if when.tzinfo is None or when.utcoffset() is None:
            raise MiraError("invalid_message")
        character = self._character(message.user_id)
        if message.character_id != character["character_id"]:
            raise MiraError("character_id_mismatch")
        try:
            turn, created = self.repository.create_or_get(message)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc
        if not created:
            return self._result(turn)
        try:
            return self._generate(turn, character)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def retry_turn(self, turn_id, user_id, character_id):
        character = self._character(user_id)
        if character_id != character["character_id"]:
            raise MiraError("character_id_mismatch")
        self.task_state.assert_retry_safe(turn_id)
        try:
            turn = self.repository.start_retry(turn_id, user_id, character_id)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc
        self.task_state.reset_for_retry(turn_id)
        try:
            return self._generate(turn, character)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def latest_turn(self, user_id, character_id):
        try:
            return self.repository.latest_turn(user_id, character_id)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def resume_turn(self, turn_id, user_id, character_id):
        """Continue a safely interrupted task from its saved model context."""
        character = self._character(user_id)
        turn = self.repository.get_turn(turn_id)
        state = self.task_state.load(turn_id)
        if (turn is None or turn["user_id"] != user_id or
            turn["character_id"] != character_id or
            turn["status"] != "pending" or state is None or
            state["status"] != "waiting"):
            raise MiraError("resume_not_allowed")
        if self.task_state.has_unknown_tool_call(turn_id):
            raise MiraError("tool_result_unknown")
        self.task_state.set_status(turn_id, "running")
        return self._generate(turn, character)

    def list_preferences(self, user_id, character_id):
        self._check_character_id(character_id)
        try:
            return self.repository.list_preferences(user_id, character_id)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def set_preference(self, user_id, character_id, kind, value, key=None, source="cli"):
        """Save one explicit user rule for the current character."""
        self._check_character_id(character_id)
        if kind not in {"nickname", "reply_style", "avoid_topic", "correction"}:
            raise MiraError("invalid_preference")
        value = value.strip()
        key = key.strip() if key is not None else (kind if kind in {"nickname", "reply_style"} else value)
        if not value or not key or len(value) > 200 or len(key) > 200:
            raise MiraError("invalid_preference")
        try:
            return self.repository.set_preference(
                user_id, character_id, kind, key, value, source
            )
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def remove_preference(self, user_id, character_id, preference_id):
        self._check_character_id(character_id)
        try:
            self.repository.remove_preference(user_id, character_id, preference_id)
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def is_contact_paused(self, user_id, character_id, now=None):
        """Return whether an explicit user pause blocks proactive contact now."""
        self._check_character_id(character_id)
        try:
            return self.repository.get_contact_pause(
                user_id, character_id, now or datetime.now(timezone.utc)
            ) is not None
        except sqlite3.Error as exc:
            raise MiraError("storage_error") from exc

    def _check_character_id(self, character_id):
        character = self.prepare()
        if character_id != character["character_id"]:
            raise MiraError("character_id_mismatch")

    def _result(self, turn):
        text = None
        artifacts = ()
        if turn["status"] == "completed":
            text = self.repository.assistant_message(turn["id"])["text"]
            artifacts = tuple(row["path"] for row in self.task_state.artifacts(turn["id"])
                              if self.task_state.valid_artifact(turn["id"], row["id"]))
        return ConversationResult(turn["id"], turn["status"], text,
                                  turn["error_code"], turn["status"] == "failed",
                                  artifacts=artifacts)

    def _execute_tool(self, turn, call):
        return self.tools.execute(turn, call)

    def _generate(self, turn, character):
        turn_id = turn["id"]
        try:
            history = self.repository.history_before(turn, self.settings.history_turns)
            user_message = self.repository.user_message(turn_id)
            preferences = self.repository.list_preferences(turn["user_id"], turn["character_id"])
            contact_pause = self.repository.get_contact_pause(
                turn["user_id"], turn["character_id"], datetime.now(timezone.utc)
            )
            last_contact = self.repository.recent_proactive(
                turn["user_id"], turn["character_id"]
            )
            follow_ups = self.repository.list_follow_ups(
                turn["user_id"], turn["character_id"]
            )
            tasks = ScheduledTaskService(self.settings, self.repository).list(
                turn["user_id"], turn["character_id"]
            )
            sent_tasks = self.repository.recent_scheduled_messages(
                turn["user_id"], turn["character_id"]
            )
            memories = self.memory.recall(
                turn["user_id"], turn["character_id"], user_message["text"], turn_id
            )
            handoff = self.memory.handoff(turn["user_id"], turn["character_id"])
            messages = build_context(character, history, user_message["text"],
                                     user_message["occurred_at"], self.settings.char_budget,
                                     preferences, contact_pause, last_contact, follow_ups,
                                     memories, handoff, tasks, sent_tasks)
        except MiraError as exc:
            self.repository.mark_failed(turn_id, exc.code)
            if self.task_state.load(turn_id) is not None:
                self.task_state.set_status(turn_id, "failed")
            return self._result(self.repository.get_turn(turn_id))
        tools = self.tools.definitions(turn)
        file_requested = bool(FILE_REQUEST.search(user_message["text"]))
        if "file.create.text" in self.tools.capabilities(turn):
            messages[0]["content"] += ("\n若用户明确要求 Markdown 或纯文本文件，可在内容准备好后"
                                      "调用 create_text_file；只有工具成功才能说文件已生成。"
                                      "文件是否送达仍以平台投递结果为准。")
            if file_requested:
                messages[0]["content"] += (
                    "\n本轮用户明确要求文件。不要把整篇文件内容写在普通回复里；"
                    "调用 create_text_file 保存首段，较长内容再用 append_text_file 分段追加。"
                    "单次工具参数中的正文尽量控制在约一千汉字以内。"
                )
        if "web.search" not in self.tools.capabilities(turn):
            messages[0]["content"] += ("\n当前没有可用的网页检索工具。涉及实时信息时说明无法核实，"
                                      "不要编造已检索的来源或最新价格。")
        messages[0]["content"] += ("\n只有多阶段目标才使用 update_todo 维护一层结果清单；"
                                  "每项写目标结果与完成条件，完成时引用已成功的工具调用 ID。"
                                  "工具调用后继续判断，不要把工具执行当作最终回复。")
        state = self.task_state.start(turn_id, messages)
        if self.task_state.has_unknown_tool_call(turn_id):
            self.repository.mark_failed(turn_id, "tool_result_unknown")
            self.task_state.set_status(turn_id, "failed")
            return self._result(self.repository.get_turn(turn_id))
        messages = state["messages"]
        quote_current_message = any(
            message.get("role") == "tool" and
            json.loads(message["content"]).get("quote_current_message", False)
            for message in messages if message.get("role") == "tool"
        )
        rounds = 0
        while rounds < (20 if self.task_state.load(turn_id)["todo"] else 4):
            if self._cancelled(turn_id):
                return self._result(self.repository.get_turn(turn_id))
            rounds += 1
            attempt = self.repository.begin_attempt(turn_id, "openai_compatible", self.settings.model)
            try:
                output_limit = max(self.settings.max_output_tokens, 4096) if file_requested else None
                if output_limit is None:
                    assistant, input_tokens, output_tokens = self.provider.generate(
                        messages, tools,
                    )
                else:
                    assistant, input_tokens, output_tokens = self.provider.generate(
                        messages, tools, max_output_tokens=output_limit,
                    )
            except MiraError as exc:
                self.repository.finish(turn_id, "failed", "openai_compatible",
                                       self.settings.model, attempt, error_code=exc.code)
                self.task_state.set_status(turn_id, "failed")
                return self._result(self.repository.get_turn(turn_id))
            if self._cancelled(turn_id):
                self.repository.complete_attempt(turn_id, attempt, input_tokens, output_tokens)
                return self._result(self.repository.get_turn(turn_id))
            calls = assistant.get("tool_calls") or []
            if calls:
                self.repository.complete_attempt(turn_id, attempt, input_tokens, output_tokens)
                history_assistant = self.tools.compact_assistant(assistant)
                self.task_state.append_message(turn_id, history_assistant)
                messages.append(history_assistant)
                try:
                    for call in calls:
                        if self._cancelled(turn_id):
                            return self._result(self.repository.get_turn(turn_id))
                        result = self.task_state.begin_tool_call(turn_id, call)
                        if result is None:
                            result = self._execute_tool(turn, call)
                            message = self.task_state.finish_tool_call(turn_id, call["id"], result)
                        else:
                            message = {"role": "tool", "tool_call_id": call["id"],
                                       "content": json.dumps(result, ensure_ascii=False)}
                            self.task_state.append_message(turn_id, message)
                        quote_current_message |= result.get("quote_current_message", False)
                        messages.append(message)
                except (sqlite3.Error, MiraError) as exc:
                    code = exc.code if isinstance(exc, MiraError) else "storage_error"
                    self.repository.mark_failed(turn_id, code)
                    self.task_state.set_status(turn_id, "failed")
                    return self._result(self.repository.get_turn(turn_id))
                continue
            text = assistant["content"]
            if not isinstance(text, str) or not text.strip():
                self.repository.finish(turn_id, "failed", "openai_compatible",
                                       self.settings.model, attempt, error_code="empty_response")
                self.task_state.set_status(turn_id, "failed")
                return self._result(self.repository.get_turn(turn_id))
            # Keep an explicit resume request from being acknowledged without changing state.
            if (RESUME_CONTACT_REQUEST.fullmatch(user_message["text"]) and
                self.repository.get_contact_pause(
                    turn["user_id"], turn["character_id"], datetime.now(timezone.utc)
                ) is not None):
                resumed = self._execute_tool(turn, {"function": {
                    "name": "resume_contact", "arguments": "{}",
                }})
                if resumed != {"paused": False}:
                    self.repository.finish(turn_id, "failed", "openai_compatible",
                                           self.settings.model, attempt,
                                           error_code=resumed.get("error", "contact_resume_failed"))
                    self.task_state.set_status(turn_id, "failed")
                    return self._result(self.repository.get_turn(turn_id))
                text = "主动联系已恢复。"
            artifact_rows = [row for row in self.task_state.artifacts(turn_id)
                             if self.task_state.valid_artifact(turn_id, row["id"])]
            artifacts = tuple(row["path"] for row in artifact_rows)
            requested = FILE_FORMAT.search(user_message["text"])
            requested_suffix = ({"pdf": ".pdf", "docx": ".docx",
                                 "markdown": ".md", "txt": ".txt"}
                                .get(requested.group().lower(), requested.group().lower())
                                if requested else None)
            if FILE_REQUEST.search(user_message["text"]) and (
                not artifacts or (requested_suffix and not any(
                    row["filename"].lower().endswith(requested_suffix)
                    for row in artifact_rows
                ))
            ):
                text = "本轮未生成所要求格式的可交付文件，当前无法完成文件交付。"
                if artifacts:
                    text += "已生成的文本文件仅作为替代材料。"
            todo = self.task_state.load(turn_id)["todo"]
            remaining = [item["outcome"] for item in todo
                         if item["status"] != "completed"]
            if remaining:
                text += "\n\n尚未完成：" + "；".join(remaining[:4])
            if turn["source"].startswith("qq:"):
                self.task_state.queue_outbound(turn_id, [row["id"] for row in artifact_rows])
            self.repository.finish(turn_id, "completed", "openai_compatible",
                                   self.settings.model, attempt, text=text,
                                   input_tokens=input_tokens, output_tokens=output_tokens)
            self.task_state.set_status(turn_id, "completed")
            return ConversationResult(turn_id, "completed", text,
                                      quote_current_message=quote_current_message,
                                      artifacts=artifacts)
        self.repository.mark_failed(turn_id, "tool_round_limit")
        self.task_state.set_status(turn_id, "failed")
        return self._result(self.repository.get_turn(turn_id))

    def _cancelled(self, turn_id):
        if not self.task_state.load(turn_id)["cancel_requested"]:
            return False
        self.repository.mark_failed(turn_id, "cancelled")
        self.task_state.set_status(turn_id, "failed")
        return True
