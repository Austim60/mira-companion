"""Implement conversation tools behind the shared registry interface."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from uuid import uuid4

import httpx

from .context import local_time
from .model_tools import (APPEND_TEXT_FILE_TOOL, CHAT_TOOLS, CREATE_TEXT_FILE_TOOL,
                          QQ_QUOTE_TOOL, UPDATE_TODO_TOOL, WEB_RESEARCH_TOOL)
from .models import MiraError
from .scheduled import ScheduledTaskService
from .tool_registry import RegisteredTool, ToolRegistry


def build_conversation_registry(service):
    """Bind every model-visible conversation tool to its matching handler."""
    handlers = ConversationTools(service)
    tools = [RegisteredTool(spec, getattr(handlers, spec["function"]["name"]))
             for spec in CHAT_TOOLS]
    tools.append(RegisteredTool(QQ_QUOTE_TOOL, handlers.quote_current_message, ("qq",)))
    tools.append(RegisteredTool(UPDATE_TODO_TOOL, handlers.update_todo))
    tools.append(RegisteredTool(CREATE_TEXT_FILE_TOOL, handlers.create_text_file,
                                ("cli", "test", "qq"), ("file.create.text",)))
    tools.append(RegisteredTool(APPEND_TEXT_FILE_TOOL, handlers.append_text_file,
                                ("cli", "test", "qq"), ("file.append.text",)))
    tools.append(RegisteredTool(WEB_RESEARCH_TOOL, handlers.web_research,
                                capabilities=("web.search",),
                                enabled=lambda: bool(service.settings.web_search_api_key)))
    return ToolRegistry(tools)


class ConversationTools:
    """Keep domain actions separate from the model execution loop."""

    def __init__(self, service):
        self.settings = service.settings
        self.repository = service.repository
        self.memory = service.memory
        self.task_state = service.task_state
        self.on_progress = service.on_progress
        self.save_preference = service.set_preference

    def create_scheduled_task(self, turn, arguments):
        if (set(arguments) - {"origin", "kind", "instruction", "run_at", "fixed_text",
                             "recurrence", "missed_policy", "timezone_name"} or
            not all(isinstance(arguments.get(key), str) for key in
                    ("origin", "kind", "instruction", "run_at"))):
            raise MiraError("invalid_tool_arguments")
        task = ScheduledTaskService(self.settings, self.repository).create(
            turn["user_id"], turn["character_id"], arguments["kind"],
            arguments["instruction"], arguments["run_at"],
            arguments.get("fixed_text"), source_turn=turn,
            origin=arguments["origin"],
            recurrence=arguments.get("recurrence", "once"),
            missed_policy=arguments.get("missed_policy"),
            timezone_name=arguments.get("timezone_name"),
        )
        return {"saved": True, "id": task["id"], "kind": task["kind"],
                "run_at": task["local_at"], "instruction": task["instruction"],
                "recurrence": task["recurrence"], "missed_policy": task["missed_policy"]}

    def list_scheduled_tasks(self, turn, arguments):
        if arguments:
            raise MiraError("invalid_tool_arguments")
        rows = ScheduledTaskService(self.settings, self.repository).list(
            turn["user_id"], turn["character_id"])
        return {"tasks": [{"id": row["id"], "kind": row["kind"],
                            "recurrence": row["recurrence"],
                            "missed_policy": row["missed_policy"],
                            "run_at": row["local_at"], "status": row["status"],
                            "instruction": row["instruction"]} for row in rows[:20]]}

    def cancel_scheduled_task(self, turn, arguments):
        if set(arguments) != {"id"} or not isinstance(arguments["id"], str):
            raise MiraError("invalid_tool_arguments")
        ScheduledTaskService(self.settings, self.repository).cancel(
            turn["user_id"], turn["character_id"], arguments["id"])
        return {"cancelled": True, "id": arguments["id"]}

    def quote_current_message(self, turn, arguments):
        if arguments or not turn["source"].startswith("qq:"):
            raise MiraError("invalid_tool_arguments")
        return {"quote_current_message": True}

    def list_memories(self, turn, arguments):
        if set(arguments) - {"query"} or not isinstance(arguments.get("query", ""), str):
            raise MiraError("invalid_tool_arguments")
        return {"memories": self.memory.list_memories(
            turn["user_id"], turn["character_id"], arguments.get("query"))}

    def get_memory_source(self, turn, arguments):
        if set(arguments) != {"id"} or not isinstance(arguments["id"], str):
            raise MiraError("invalid_tool_arguments")
        return {"sources": self.memory.source(
            turn["user_id"], turn["character_id"], arguments["id"])}

    def remember_memory(self, turn, arguments):
        if (set(arguments) != {"content", "kind"} or
            not isinstance(arguments["content"], str) or
            not isinstance(arguments["kind"], str)):
            raise MiraError("invalid_tool_arguments")
        memory_id = self.memory.remember(turn, arguments["content"], arguments["kind"])
        return {"saved": True, "id": memory_id}

    def correct_memory(self, turn, arguments):
        if (set(arguments) != {"id", "content"} or
            any(not isinstance(value, str) for value in arguments.values())):
            raise MiraError("invalid_tool_arguments")
        memory_id = self.memory.correct(
            turn["user_id"], turn["character_id"], arguments["id"],
            turn["id"], arguments["content"],
        )
        return {"corrected": True, "id": memory_id}

    def forget_memory(self, turn, arguments):
        if set(arguments) != {"id"} or not isinstance(arguments["id"], str):
            raise MiraError("invalid_tool_arguments")
        self.memory.forget(turn["user_id"], turn["character_id"],
                           arguments["id"], turn["id"])
        return {"forgotten": True}

    def get_recent_user_messages(self, turn, arguments):
        if arguments:
            raise MiraError("invalid_tool_arguments")
        total, rows = self.repository.user_messages_before(turn, 20)
        return {"total": total, "older_count": total - len(rows),
                "covers_all_saved_messages_in_current_database": total == len(rows),
                "messages": [
                    {"occurred_at": local_time(row["occurred_at"]),
                     "text": row["text"][:500], "truncated": len(row["text"]) > 500}
                    for row in rows
                ]}

    def list_preferences(self, turn, arguments):
        if arguments:
            raise MiraError("invalid_tool_arguments")
        return {"preferences": [
            {"position": position, "kind": row["kind"],
             "key": row["preference_key"], "value": row["value"]}
            for position, row in enumerate(
                self.repository.list_preferences(turn["user_id"], turn["character_id"]), 1
            )
        ]}

    def set_preference(self, turn, arguments):
        if set(arguments) - {"kind", "value", "key"}:
            raise MiraError("invalid_tool_arguments")
        kind, value, key = arguments.get("kind"), arguments.get("value"), arguments.get("key")
        if (not isinstance(kind, str) or not isinstance(value, str) or
            (key is not None and not isinstance(key, str)) or
            (kind == "correction") != (key is not None)):
            raise MiraError("invalid_tool_arguments")
        row = self.save_preference(turn["user_id"], turn["character_id"],
                                   kind, value, key, source="model:" + turn["id"])
        return {"saved": True, "kind": row["kind"], "value": row["value"]}

    def remove_preference(self, turn, arguments):
        if (set(arguments) != {"position"} or type(arguments["position"]) is not int or
            arguments["position"] < 1):
            raise MiraError("invalid_tool_arguments")
        removed = self.repository.remove_preference_at(
            turn["user_id"], turn["character_id"], arguments["position"])
        return {"removed": True, "position": arguments["position"],
                "kind": removed["kind"], "value": removed["value"]}

    def pause_contact(self, turn, arguments):
        if set(arguments) != {"period"} or arguments["period"] not in {
            "today", "this_week", "indefinite"
        }:
            raise MiraError("invalid_tool_arguments")
        period = arguments["period"]
        paused_until = None
        if period != "indefinite":
            now = datetime.now().astimezone()
            days = 1 if period == "today" else 7 - now.weekday()
            end = (now + timedelta(days=days)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            paused_until = end.astimezone(timezone.utc).isoformat()
        self.repository.set_contact_pause(
            turn["user_id"], turn["character_id"], paused_until,
            "model:" + turn["id"],
        )
        return {"paused": True, "period": period, "until": paused_until}

    def resume_contact(self, turn, arguments):
        if arguments:
            raise MiraError("invalid_tool_arguments")
        self.repository.resume_contact(
            turn["user_id"], turn["character_id"], "model:" + turn["id"])
        return {"paused": False}

    def create_follow_up(self, turn, arguments):
        if set(arguments) != {"topic", "due_at", "expires_at"} or any(
            not isinstance(arguments[key], str) for key in arguments
        ):
            raise MiraError("invalid_tool_arguments")
        topic = arguments["topic"].strip()
        due = datetime.fromisoformat(arguments["due_at"])
        expires = datetime.fromisoformat(arguments["expires_at"])
        if (not topic or len(topic) > 160 or due.tzinfo is None or
            expires.tzinfo is None or due <= datetime.now(timezone.utc) or
            expires <= due or expires - due > timedelta(days=7)):
            raise MiraError("invalid_tool_arguments")
        if not self.repository.proactive_enabled(turn["user_id"], turn["character_id"]):
            raise MiraError("proactive_disabled")
        row = self.repository.add_follow_up(
            turn, topic, due.astimezone(timezone.utc).isoformat(),
            expires.astimezone(timezone.utc).isoformat(),
        )
        return {"saved": row["status"] == "pending", "id": row["id"],
                "topic": row["topic"], "due_at": row["due_at"],
                "expires_at": row["expires_at"]}

    def list_follow_ups(self, turn, arguments):
        if arguments:
            raise MiraError("invalid_tool_arguments")
        return {"follow_ups": [
            {"id": row["id"], "topic": row["topic"],
             "due_at": row["due_at"], "expires_at": row["expires_at"]}
            for row in self.repository.list_follow_ups(
                turn["user_id"], turn["character_id"]
            )
        ]}

    def close_follow_up(self, turn, arguments):
        if (set(arguments) != {"id", "status"} or
            not isinstance(arguments["id"], str) or
            arguments["status"] not in {"resolved", "cancelled"}):
            raise MiraError("invalid_tool_arguments")
        self.repository.close_follow_up(
            turn["user_id"], turn["character_id"],
            arguments["id"], arguments["status"],
        )
        return {"closed": True, "id": arguments["id"],
                "status": arguments["status"]}

    def update_todo(self, turn, arguments):
        if set(arguments) != {"items"} or not isinstance(arguments["items"], list):
            raise MiraError("invalid_tool_arguments")
        items = arguments["items"]
        if not 1 <= len(items) <= 8:
            raise MiraError("invalid_tool_arguments")
        ids = set()
        for item in items:
            if (not isinstance(item, dict) or
                set(item) - {"id", "outcome", "done_when", "status", "evidence"} or
                not all(isinstance(item.get(key), str) and item[key].strip() for key in
                        ("id", "outcome", "done_when", "status")) or
                item["status"] not in {"pending", "active", "completed", "blocked"} or
                ("evidence" in item and not isinstance(item["evidence"], str)) or
                (item["status"] == "completed" and not self.task_state.has_evidence(
                    turn["id"], item.get("evidence", ""))) or
                item["id"] in ids):
                raise MiraError("invalid_tool_arguments")
            ids.add(item["id"])
        previous = {item["id"]: item["status"] for item in
                    (self.task_state.load(turn["id"]) or {}).get("todo", [])}
        self.task_state.set_todo(turn["id"], items)
        completed = [item["outcome"] for item in items
                     if item["status"] == "completed" and
                     previous.get(item["id"]) != "completed"]
        if completed and self.on_progress is not None:
            try:
                self.on_progress("已完成：" + "；".join(completed[:2]))
            except Exception:
                pass
        return {"updated": True, "items": items}

    def create_text_file(self, turn, arguments):
        if (set(arguments) != {"filename", "content"} or
            not all(isinstance(value, str) for value in arguments.values())):
            raise MiraError("invalid_tool_arguments")
        filename, content = arguments["filename"], arguments["content"]
        if (not filename or len(filename) > 100 or
            any(char in filename for char in '<>:"|?*') or
            any(ord(char) < 32 for char in filename) or
            filename.endswith((" ", ".")) or filename != Path(filename).name or
            "/" in filename or "\\" in filename or
            Path(filename).suffix.lower() not in {".md", ".txt"} or
            not content.strip() or len(content) > 100_000):
            raise MiraError("invalid_tool_arguments")
        directory = Path(self.settings.database_path).parent / "artifacts" / turn["id"]
        path = directory / (uuid4().hex + Path(filename).suffix.lower())
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, path)
            artifact_id = self.task_state.add_artifact(
                turn["id"], filename, path,
                "text/markdown" if path.suffix == ".md" else "text/plain",
            )
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise MiraError("artifact_write_failed") from exc
        return {"created": True, "artifact_id": artifact_id,
                "filename": filename, "path": str(path)}

    def append_text_file(self, turn, arguments):
        if (set(arguments) != {"artifact_id", "content"} or
            not all(isinstance(value, str) for value in arguments.values()) or
            not arguments["content"] or len(arguments["content"]) > 100_000):
            raise MiraError("invalid_tool_arguments")
        artifact = self.task_state.valid_artifact(turn["id"], arguments["artifact_id"])
        if artifact is None or artifact["media_type"] not in {"text/plain", "text/markdown"}:
            raise MiraError("unknown_artifact")
        path = Path(artifact["path"])
        if path.stat().st_size + len(arguments["content"].encode("utf-8")) > 300_000:
            raise MiraError("artifact_too_large")
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            temporary.write_text(path.read_text(encoding="utf-8") +
                                 arguments["content"], encoding="utf-8")
            os.replace(temporary, path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise MiraError("artifact_write_failed") from exc
        return {"appended": True, "artifact_id": artifact["id"],
                "bytes": path.stat().st_size}

    def web_research(self, turn, arguments):
        if (set(arguments) != {"query"} or
            not isinstance(arguments["query"], str) or
            not 0 < len(arguments["query"].strip()) <= 600):
            raise MiraError("invalid_tool_arguments")
        try:
            response = httpx.get(
                "https://api.search.brave.com/res/v1/llm/context",
                params={"q": arguments["query"].strip(),
                        "maximum_number_of_tokens": 1800},
                headers={"Accept": "application/json",
                         "X-Subscription-Token": self.settings.web_search_api_key},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            sources = payload.get("sources") or {}
            rows = (payload.get("grounding") or {}).get("generic") or []
            results = []
            for row in rows[:4]:
                url = row.get("url")
                if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                    continue
                metadata = sources.get(url) or {}
                age = metadata.get("age") or []
                snippets = row.get("snippets") or []
                results.append({
                    "title": str(row.get("title") or "")[:200], "url": url,
                    "snippets": [str(item)[:400] for item in snippets[:2]],
                    "source_date": age[1] if len(age) > 1 else None,
                })
            return {"query": arguments["query"], "results": results,
                    "retrieved_at": datetime.now(timezone.utc).isoformat()}
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            raise MiraError("web_search_failed") from exc
