"""User-authorized one-shot messages at absolute times."""

import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import format_character_card, load_character
from .models import MiraError
from .memory import MemoryService
from .memory_storage import MemoryRepository
from .storage import utc_now


def utc_stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


class ScheduledTaskService:
    def __init__(self, settings, repository, provider=None, deliver=None, clock=None):
        self.settings = settings
        self.repository = repository
        self.provider = provider
        self.deliver = deliver
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def create(self, user_id, character_id, kind, instruction, run_at, fixed_text=None,
               source_turn=None, origin=None, recurrence="once", missed_policy=None,
               timezone_name=None):
        origin = origin or ("user_request" if source_turn is not None else "admin")
        if origin not in {"user_request", "model_plan", "admin"} or (origin == "admin") != (source_turn is None):
            raise MiraError("invalid_scheduled_source")
        if kind not in {"fixed", "generate"} or not isinstance(instruction, str):
            raise MiraError("invalid_scheduled_task")
        instruction = instruction.strip()
        if (not instruction or len(instruction) > 300 or
            (kind == "fixed" and (not isinstance(fixed_text, str) or
                                  not fixed_text.strip() or len(fixed_text) > 300)) or
            (kind == "generate" and fixed_text is not None)):
            raise MiraError("invalid_scheduled_task")
        if origin == "model_plan" and kind != "generate":
            raise MiraError("invalid_scheduled_task")
        if recurrence not in {"once", "daily", "weekly"}:
            raise MiraError("invalid_scheduled_task")
        if missed_policy is None:
            missed_policy = "latest" if recurrence == "weekly" else "skip"
        if missed_policy not in {"skip", "latest"} or (origin == "model_plan" and recurrence != "once"):
            raise MiraError("invalid_scheduled_task")
        if recurrence == "once" and (missed_policy != "skip" or timezone_name is not None):
            raise MiraError("invalid_scheduled_task")
        if timezone_name is not None:
            try:
                zone = ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, TypeError, ValueError):
                raise MiraError("invalid_scheduled_time") from None
        try:
            at = datetime.fromisoformat(run_at)
        except (ValueError, TypeError):
            raise MiraError("invalid_scheduled_time") from None
        if at.tzinfo is None or at.utcoffset() is None:
            raise MiraError("invalid_scheduled_time")
        if timezone_name is not None and at.utcoffset() != at.astimezone(zone).utcoffset():
            raise MiraError("invalid_scheduled_time")
        now = self.clock().astimezone(timezone.utc)
        if at <= now or at > now + timedelta(days=365):
            raise MiraError("invalid_scheduled_time")
        source_id = None
        if source_turn is not None:
            if (source_turn["user_id"] != user_id or source_turn["character_id"] != character_id or
                source_turn["status"] != "pending"):
                raise MiraError("invalid_scheduled_source")
            source = self.repository.user_message(source_turn["id"])
            original = source["text"]
            explicit = any(word in original for word in
                           ("提醒", "定时", "到时", "到时候", "发我", "给我发", "叫我", "联系我"))
            if origin == "user_request" and not explicit:
                recurring_words = ("\u6bcf\u5929", "\u6bcf\u665a", "\u6bcf\u5468")
                request_words = ("\u5e2e\u6211", "\u7ed9\u6211", "\u63d0\u9192\u6211")
                if recurrence == "once" or not (any(w in original for w in recurring_words)
                                                  and any(w in original for w in request_words)):
                    raise MiraError("invalid_scheduled_source")
            requested = (("\u6bcf\u5929", "\u6bcf\u665a") if recurrence == "daily"
                         else ("\u6bcf\u5468",))
            if recurrence != "once" and not any(w in original for w in requested):
                raise MiraError("invalid_scheduled_source")
            if origin == "model_plan":
                if not self.repository.proactive_enabled(user_id, character_id):
                    raise MiraError("proactive_disabled")
                if not any(word in original for word in ("今天", "明天", "后天")):
                    raise MiraError("invalid_scheduled_source")
            source_at = datetime.fromisoformat(source["occurred_at"]).astimezone(at.tzinfo)
            relative = {"今天": 0, "明天": 1, "后天": 2}
            for word, days in relative.items():
                if word in original and at.date() != (source_at + timedelta(days=days)).date():
                    raise MiraError("invalid_scheduled_time")
            source_id = source_turn["id"]
        key = hashlib.sha256("\0".join((origin, kind, instruction, utc_stamp(at),
                                        fixed_text or "", recurrence, missed_policy,
                                        timezone_name or "")).encode("utf-8")).hexdigest() if source_id else None
        with self.repository.connection:
            self.repository.connection.execute(
                "INSERT OR IGNORE INTO scheduled_tasks "
                "(id,user_id,character_id,source_turn_id,source_key,origin,kind,recurrence,"
                "missed_policy,timezone_name,anchor_at,instruction,fixed_text,"
                "local_at,run_at,expires_at,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                (str(uuid4()), user_id, character_id, source_id, key, origin, kind,
                 recurrence, missed_policy, timezone_name, at.isoformat(), instruction,
                 fixed_text.strip() if fixed_text else None, at.isoformat(), utc_stamp(at),
                 utc_stamp(at + timedelta(minutes=10)), utc_now(), utc_now()),
            )
            if source_id:
                existing = self.repository.connection.execute(
                    "SELECT * FROM scheduled_tasks WHERE source_turn_id=? AND source_key=?",
                    (source_id, key),
                ).fetchone()
                if existing:
                    return existing
            return self.repository.connection.execute(
                "SELECT * FROM scheduled_tasks WHERE user_id=? AND character_id=? "
                "AND kind=? AND instruction=? AND run_at=? AND IFNULL(fixed_text,'')=? "
                "AND recurrence=? AND missed_policy=? AND IFNULL(timezone_name,'')=? "
                "AND status='pending' ORDER BY created_at LIMIT 1",
                (user_id, character_id, kind, instruction, utc_stamp(at),
                 fixed_text.strip() if fixed_text else "", recurrence, missed_policy,
                 timezone_name or ""),
            ).fetchone()

    def list(self, user_id, character_id):
        return self.repository.connection.execute(
            "SELECT t.*,r.status AS run_status,r.error_code AS run_error,"
            "r.text AS sent_text FROM scheduled_tasks t "
            "LEFT JOIN scheduled_task_runs r ON r.id=(SELECT id FROM scheduled_task_runs "
            "WHERE task_id=t.id ORDER BY scheduled_for DESC LIMIT 1) "
            "WHERE t.user_id=? AND t.character_id=? ORDER BY t.run_at DESC LIMIT 100",
            (user_id, character_id),
        ).fetchall()

    def list_recurring_runs(self, user_id, character_id):
        return self.repository.connection.execute(
            "SELECT t.id,t.origin,t.kind,t.recurrence,t.missed_policy,t.instruction,"
            "r.id AS run_id,r.scheduled_for AS local_at,r.scheduled_for AS run_at,"
            "r.updated_at AS history_at,"
            "r.status,r.error_code AS run_error,r.text AS sent_text "
            "FROM scheduled_task_runs r JOIN scheduled_tasks t ON t.id=r.task_id "
            "WHERE t.user_id=? AND t.character_id=? AND t.recurrence<>'once' "
            "AND r.status IN ('submitted','unknown','failed','skipped') "
            "ORDER BY r.scheduled_for DESC LIMIT 100",
            (user_id, character_id),
        ).fetchall()

    def cancel(self, user_id, character_id, task_id):
        with self.repository.connection:
            changed = self.repository.connection.execute(
                "UPDATE scheduled_tasks SET status='cancelled',version=version+1,updated_at=? "
                "WHERE id=? AND user_id=? AND character_id=? AND status='pending' "
                "AND NOT EXISTS (SELECT 1 FROM scheduled_task_runs r WHERE r.task_id=scheduled_tasks.id "
                "AND r.status='sending')",
                (utc_now(), task_id, user_id, character_id),
            ).rowcount
            if changed != 1:
                raise MiraError("scheduled_task_not_cancellable")

    def run_due(self, user_id, character_id, limit=10):
        now = utc_stamp(self.clock())
        with self.repository.connection:
            self.repository.connection.execute(
                "UPDATE scheduled_tasks SET status='missed',updated_at=? "
                "WHERE user_id=? AND character_id=? AND status='pending' "
                "AND recurrence='once' AND expires_at<=?",
                (utc_now(), user_id, character_id, now),
            )
        recurring = self.repository.connection.execute(
            "SELECT * FROM scheduled_tasks WHERE user_id=? AND character_id=? "
            "AND status='pending' AND recurrence<>'once' AND run_at<=?",
            (user_id, character_id, now),
        ).fetchall()
        for task in recurring:
            self._normalize_recurring(task)
        if self.deliver is None:
            return 0
        rows = self.repository.connection.execute(
            "SELECT * FROM scheduled_tasks WHERE user_id=? AND character_id=? "
            "AND status='pending' AND run_at<=? AND expires_at>? "
            "AND (source_turn_id IS NULL OR EXISTS "
            "(SELECT 1 FROM turns WHERE id=source_turn_id AND status='completed')) "
            "ORDER BY run_at LIMIT ?",
            (user_id, character_id, now, now, limit),
        ).fetchall()
        completed = 0
        for task in rows:
            if self._execute(task):
                completed += 1
        return completed

    def _occurrence(self, task, after, latest=False):
        """Find the nearest occurrence around after using the task's local wall clock."""
        local = datetime.fromisoformat(task["anchor_at"] or task["local_at"])
        zone = ZoneInfo(task["timezone_name"]) if task["timezone_name"] else local.tzinfo
        now_local = after.astimezone(zone)
        step = 1 if task["recurrence"] == "daily" else 7
        count = max(0, (now_local.date() - local.date()).days // step)

        def occurrence(index):
            date = local.date() + timedelta(days=step * index)
            value = datetime.combine(date, local.timetz().replace(tzinfo=None)).replace(tzinfo=zone)
            if task["timezone_name"]:
                # Normalize wall times that do not exist when a clock jumps forward.
                value = value.astimezone(timezone.utc).astimezone(zone)
            return value

        candidate = occurrence(count)
        while candidate.astimezone(timezone.utc) > after and count > 0:
            count -= 1
            candidate = occurrence(count)
        if latest:
            return candidate
        while candidate.astimezone(timezone.utc) <= after:
            count += 1
            candidate = occurrence(count)
        return candidate

    def _move_recurring(self, task, occurrence, expires):
        with self.repository.connection:
            self.repository.connection.execute(
                "UPDATE scheduled_tasks SET local_at=?,run_at=?,expires_at=?,version=version+1,"
                "updated_at=? WHERE id=? AND status='pending' AND version=?",
                (occurrence.isoformat(), utc_stamp(occurrence), utc_stamp(expires),
                 utc_now(), task["id"], task["version"]),
            )

    def _normalize_recurring(self, task):
        now = self.clock().astimezone(timezone.utc)
        run = self.repository.connection.execute(
            "SELECT status FROM scheduled_task_runs WHERE task_id=? AND scheduled_for=?",
            (task["id"], task["run_at"]),
        ).fetchone()
        if run and run["status"] in {"claimed", "sending"}:
            return
        if run:
            latest = self._occurrence(task, now, latest=True)
            if utc_stamp(latest) > task["run_at"] and (
                task["missed_policy"] == "latest" or
                utc_stamp(latest + timedelta(minutes=10)) > utc_stamp(now)
            ):
                expires = (self._occurrence(task, now) if task["missed_policy"] == "latest"
                           else latest + timedelta(minutes=10))
                self._move_recurring(task, latest, expires)
                return
            next_at = self._occurrence(task, now)
            self._move_recurring(task, next_at, next_at + timedelta(minutes=10))
        elif task["missed_policy"] == "skip" and task["expires_at"] <= utc_stamp(now):
            next_at = self._occurrence(task, now)
            self._move_recurring(task, next_at, next_at + timedelta(minutes=10))
        elif task["missed_policy"] == "latest":
            latest = self._occurrence(task, now, latest=True)
            if utc_stamp(latest) != task["run_at"] or task["expires_at"] <= utc_stamp(now):
                next_at = self._occurrence(task, now)
                self._move_recurring(task, latest, next_at)

    def _finish(self, task, status):
        if task["recurrence"] == "once":
            self.repository.connection.execute(
                "UPDATE scheduled_tasks SET status=?,updated_at=? WHERE id=? AND status='pending'",
                (status, utc_now(), task["id"]),
            )
        else:
            next_at = self._occurrence(task, self.clock().astimezone(timezone.utc))
            self.repository.connection.execute(
                "UPDATE scheduled_tasks SET local_at=?,run_at=?,expires_at=?,"
                "version=version+1,updated_at=? WHERE id=? AND status='pending' AND version=?",
                (next_at.isoformat(), utc_stamp(next_at),
                 utc_stamp(next_at + timedelta(minutes=10)), utc_now(), task["id"], task["version"]),
            )

    def _execute(self, task):
        if task["origin"] == "model_plan" and self._model_plan_gate(task) != "allowed":
            return False
        now = utc_stamp(self.clock())
        with self.repository.connection:
            current = self.repository.connection.execute(
                "SELECT status,version,expires_at FROM scheduled_tasks WHERE id=?", (task["id"],)
            ).fetchone()
            if (current["status"] != "pending" or current["version"] != task["version"] or
                current["expires_at"] <= now):
                return False
            claimed = self.repository.connection.execute(
                "INSERT OR IGNORE INTO scheduled_task_runs "
                "(id,task_id,scheduled_for,status,claimed_at,updated_at) "
                "VALUES (?,?,?,'claimed',?,?)",
                (str(uuid4()), task["id"], task["run_at"], now, now),
            ).rowcount
            if not claimed:
                return False
        try:
            text = task["fixed_text"] if task["kind"] == "fixed" else self._generate(task)
        except Exception as exc:
            with self.repository.connection:
                self.repository.connection.execute(
                    "UPDATE scheduled_task_runs SET status='failed',error_code=?,updated_at=? "
                    "WHERE task_id=? AND status='claimed'",
                    (getattr(exc, "code", type(exc).__name__), utc_now(), task["id"]),
                )
                self._finish(task, "failed")
            return False
        if task["origin"] == "model_plan" and self._is_avoided(task, text):
            with self.repository.connection:
                self.repository.connection.execute(
                    "UPDATE scheduled_task_runs SET status='skipped',error_code='avoided_topic',updated_at=? "
                    "WHERE task_id=? AND status='claimed'", (utc_now(), task["id"]),
                )
                self._finish(task, "missed")
            return False
        with self.repository.connection:
            if task["origin"] == "model_plan" and (
                self._model_plan_gate(task) != "allowed" or self._is_avoided(task, text)
            ):
                self.repository.connection.execute(
                    "UPDATE scheduled_task_runs SET status='skipped',updated_at=? WHERE task_id=?",
                    (utc_now(), task["id"]),
                )
                self._finish(task, "missed")
                return False
            ready = self.repository.connection.execute(
                "UPDATE scheduled_task_runs SET status='sending',text=?,updated_at=? "
                "WHERE task_id=? AND status='claimed' AND EXISTS "
                "(SELECT 1 FROM scheduled_tasks WHERE id=? AND status='pending' "
                "AND version=? AND expires_at>?)",
                (text, utc_now(), task["id"], task["id"], task["version"], utc_stamp(self.clock())),
            ).rowcount
            if not ready:
                self.repository.connection.execute(
                    "UPDATE scheduled_task_runs SET status='skipped',updated_at=? WHERE task_id=?",
                    (utc_now(), task["id"]),
                )
                return False
        try:
            self.deliver(text)
        except Exception:
            status = "unknown"
        else:
            status = "completed"
        with self.repository.connection:
            self.repository.connection.execute(
                "UPDATE scheduled_task_runs SET status=?,error_code=?,updated_at=? WHERE task_id=?",
                ("submitted" if status == "completed" else "unknown",
                 None if status == "completed" else "delivery_unknown", utc_now(), task["id"]),
            )
            self._finish(task, status)
        return status == "completed"

    def _model_plan_gate(self, task):
        from .proactive import ProactiveService
        return ProactiveService(
            self.settings, self.repository, self.provider, self.deliver, self.clock
        )._allowed(task["user_id"], task["character_id"], self.clock().astimezone())

    def _is_avoided(self, task, text):
        return any(row["kind"] == "avoid_topic" and row["value"].casefold() in text.casefold()
                   for row in self.repository.list_preferences(task["user_id"], task["character_id"]))

    def _generate(self, task):
        if self.provider is None:
            raise MiraError("model_not_configured")
        character = load_character(self.settings.character_path)
        character = MemoryRepository(self.repository).effective_character(
            character, task["user_id"], task["character_id"]
        )
        source = "管理端明确设置"
        if task["source_turn_id"]:
            row = self.repository.user_message(task["source_turn_id"])
            source = "[" + row["occurred_at"] + "] " + row["text"][:400]
        prefs = self.repository.list_preferences(task["user_id"], task["character_id"])
        system = ("你是" + character["display_name"] + "。性格：" + character["personality"] +
                  "；说话方式：" + character["speaking_style"] + "。现在是" +
                  self.clock().astimezone().isoformat() + "。执行预先确定的单次文字任务，"
                  "原定时间是" + task["local_at"] + "。只生成一条不超过300字的可发送文字；"
                  "不要重新解释原话里的相对日期，不要改时间，不要声称做了现实操作。"
                  "任务目标：" + task["instruction"] + "。创建来源：" + source)
        system += format_character_card(character)
        if prefs:
            system += "。当前偏好：" + "；".join(row["kind"] + "=" + row["value"] for row in prefs)
        memories = MemoryService(self.settings, self.repository, self.provider, self.clock).recall(
            task["user_id"], task["character_id"], task["instruction"], limit=2,
            proactive=True)
        for item in memories:
            system += "。相关记忆[" + item["id"] + "]（" + item["occurred_at"] + "）：" + item["text"][:250]
        messages = [{"role": "system", "content": system}]
        window_end = (datetime.fromisoformat(task["run_at"]) if task["recurrence"] == "weekly"
                      else self.clock().astimezone(timezone.utc))
        window_start = window_end - timedelta(days=7 if task["recurrence"] == "weekly" else 1)
        if task["recurrence"] == "weekly":
            messages[0]["content"] += (
                "\nReview only the period " + window_start.isoformat() + " to " +
                window_end.isoformat() + ". Base the recap on the conversation evidence below. "
                "If evidence is sparse, say so and invite the user to recap. "
                "Do not present older memories as events in this period."
            )
        rows = self.repository.recent_completed_messages(
            task["user_id"], task["character_id"],
            30 if task["recurrence"] == "weekly" else 3, for_context=True)
        for row in reversed(rows):
            occurred = datetime.fromisoformat(row["user_at"]).astimezone(timezone.utc)
            if occurred < window_start or occurred > window_end:
                continue
            messages.append({"role": "user", "content": "[" + row["user_at"] + "] " + row["user_text"][:250]})
            messages.append({"role": "assistant", "content": row["assistant_text"][:250]})
        assistant, _, _ = self.provider.generate(messages)
        text = assistant.get("content")
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise MiraError("invalid_scheduled_output")
        return text.strip()
