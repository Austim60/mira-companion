"""Durable state for one model-driven conversation task."""

import json
from pathlib import Path
from uuid import uuid4

from .models import MiraError
from .storage import utc_now


class TaskStateStore:
    """Persist model context, results, checklist and file artifacts per turn."""

    def __init__(self, repository):
        self.repository = repository
        self.connection = repository.connection

    def load(self, turn_id):
        row = self.connection.execute(
            "SELECT * FROM task_runs WHERE turn_id=?", (turn_id,)
        ).fetchone()
        if row is None:
            return None
        return {"status": row["status"], "messages": json.loads(row["messages_json"]),
                "todo": json.loads(row["todo_json"]),
                "cancel_requested": bool(row["cancel_requested"])}

    def start(self, turn_id, messages):
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO task_runs(turn_id,status,messages_json,updated_at) "
                "VALUES (?,'running',?,?)",
                (turn_id, json.dumps(messages, ensure_ascii=False), utc_now()),
            )
        return self.load(turn_id)

    def append_message(self, turn_id, message):
        with self.connection:
            row = self.connection.execute(
                "SELECT messages_json FROM task_runs WHERE turn_id=?", (turn_id,)
            ).fetchone()
            messages = json.loads(row[0])
            messages.append(message)
            self.connection.execute(
                "UPDATE task_runs SET messages_json=?,updated_at=? WHERE turn_id=?",
                (json.dumps(messages, ensure_ascii=False), utc_now(), turn_id),
            )

    def begin_tool_call(self, turn_id, call):
        call_id = call["id"]
        row = self.connection.execute(
            "SELECT status,result_json FROM task_tool_calls WHERE turn_id=? AND call_id=?",
            (turn_id, call_id),
        ).fetchone()
        if row is not None:
            if row["status"] != "completed":
                raise MiraError("tool_result_unknown")
            return json.loads(row["result_json"])
        with self.connection:
            self.connection.execute(
                "INSERT INTO task_tool_calls VALUES (?,?,?,'pending',NULL,?)",
                (turn_id, call_id, call["function"]["name"], utc_now()),
            )
        return None

    def finish_tool_call(self, turn_id, call_id, result):
        message = {"role": "tool", "tool_call_id": call_id,
                   "content": json.dumps(result, ensure_ascii=False)}
        with self.connection:
            changed = self.connection.execute(
                "UPDATE task_tool_calls SET status='completed',result_json=? "
                "WHERE turn_id=? AND call_id=? AND status='pending'",
                (message["content"], turn_id, call_id),
            ).rowcount
            if changed != 1:
                raise MiraError("invalid_call_state")
            row = self.connection.execute(
                "SELECT messages_json FROM task_runs WHERE turn_id=?", (turn_id,)
            ).fetchone()
            messages = json.loads(row[0])
            messages.append(message)
            self.connection.execute(
                "UPDATE task_runs SET messages_json=?,updated_at=? WHERE turn_id=?",
                (json.dumps(messages, ensure_ascii=False), utc_now(), turn_id),
            )
        return message

    def has_unknown_tool_call(self, turn_id):
        return self.connection.execute(
            "SELECT 1 FROM task_tool_calls WHERE turn_id=? AND status='pending' LIMIT 1",
            (turn_id,),
        ).fetchone() is not None

    def set_todo(self, turn_id, items):
        with self.connection:
            self.connection.execute(
                "UPDATE task_runs SET todo_json=?,updated_at=? WHERE turn_id=?",
                (json.dumps(items, ensure_ascii=False), utc_now(), turn_id),
            )

    def add_artifact(self, turn_id, filename, path, media_type):
        artifact_id = str(uuid4())
        with self.connection:
            self.connection.execute(
                "INSERT INTO task_artifacts VALUES (?,?,?,?,?,?)",
                (artifact_id, turn_id, filename, str(path), media_type, utc_now()),
            )
        return artifact_id

    def artifacts(self, turn_id):
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM task_artifacts WHERE turn_id=? ORDER BY created_at", (turn_id,)
        )]

    def valid_artifact(self, turn_id, artifact_id):
        row = self.connection.execute(
            "SELECT * FROM task_artifacts WHERE turn_id=? AND id=?", (turn_id, artifact_id)
        ).fetchone()
        return dict(row) if row is not None and Path(row["path"]).is_file() else None

    def has_evidence(self, turn_id, evidence_id):
        if self.valid_artifact(turn_id, evidence_id):
            return True
        row = self.connection.execute(
            "SELECT result_json FROM task_tool_calls WHERE turn_id=? AND call_id=? "
            "AND status='completed' AND name<>'update_todo'", (turn_id, evidence_id),
        ).fetchone()
        return row is not None and "error" not in json.loads(row["result_json"])

    def set_status(self, turn_id, status):
        with self.connection:
            self.connection.execute(
                "UPDATE task_runs SET status=?,updated_at=? WHERE turn_id=?",
                (status, utc_now(), turn_id),
            )

    def request_cancel(self, turn_id):
        """Ask the running turn to stop at its next safe boundary."""
        with self.connection:
            return self.connection.execute(
                "UPDATE task_runs SET cancel_requested=1,updated_at=? "
                "WHERE turn_id=? AND status IN ('running','waiting')",
                (utc_now(), turn_id),
            ).rowcount == 1

    def queue_outbound(self, turn_id, artifact_ids):
        now = utc_now()
        with self.connection:
            for part in ("text", *artifact_ids):
                self.connection.execute(
                    "INSERT OR IGNORE INTO task_outbound VALUES (?,?,'pending',?,?)",
                    (turn_id, part, now, now),
                )

    def claim_outbound(self, turn_id, part):
        with self.connection:
            return self.connection.execute(
                "UPDATE task_outbound SET status='sending',updated_at=? "
                "WHERE turn_id=? AND part=? AND status='pending'",
                (utc_now(), turn_id, part),
            ).rowcount == 1

    def finish_outbound(self, turn_id, part, status):
        if status not in {"submitted", "unknown"}:
            raise ValueError("invalid outbound status")
        with self.connection:
            self.connection.execute(
                "UPDATE task_outbound SET status=?,updated_at=? "
                "WHERE turn_id=? AND part=? AND status='sending'",
                (status, utc_now(), turn_id, part),
            )

    def assert_retry_safe(self, turn_id):
        if self.connection.execute(
            "SELECT 1 FROM task_tool_calls WHERE turn_id=? LIMIT 1", (turn_id,)
        ).fetchone() is not None:
            raise MiraError("retry_not_allowed")

    def reset_for_retry(self, turn_id):
        with self.connection:
            self.connection.execute("DELETE FROM task_runs WHERE turn_id=?", (turn_id,))
