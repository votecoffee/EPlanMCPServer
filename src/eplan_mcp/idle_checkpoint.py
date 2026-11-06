"""Private relay checkpoint for an XML-only EPLAN session."""

import base64
import json
import os
import re

from .config import LOCAL_READERS_PROFILE
from .owned_processes import snapshot

MAX_RESUME_BYTES = 16000


class IdleCheckpoint:
    def __init__(self, nonce, front, resume):
        self.nonce, self.front = nonce, front
        self.pending = {}
        self.sending = 0
        self.initialize_seen = self.initialized = False
        self.ready = self.blocked = self.frozen = False
        self.history = []
        self.previous_work = None
        if resume:
            raw = base64.b64decode(resume, validate=True)
            if len(raw) > MAX_RESUME_BYTES:
                raise ValueError("Idle observation state exceeds its bound")
            saved = json.loads(raw)
            front.scheduler.completed = saved["completed"]
            front.scheduler.rejected = saved["rejected"]
            self.history = saved["recent"]
            self.previous_work = saved["last_work"]

    @classmethod
    def configure(cls, front):
        nonce = os.environ.pop("EPLAN_STAGE_IDLE_NONCE", "")
        resume = os.environ.pop("EPLAN_STAGE_IDLE_RESUME", "")
        if not nonce and not resume:
            return None
        if front.config.profile != LOCAL_READERS_PROFILE or not re.fullmatch("[0-9a-f]{32}", nonce):
            raise ValueError("Invalid XML-only idle checkpoint binding")
        return cls(nonce, front, resume)

    @staticmethod
    def key(identifier):
        return type(identifier), identifier

    def received(self, message):
        if self.frozen:
            raise RuntimeError("Input arrived after the XML idle fence")
        method, identifier = getattr(message, "method", None), getattr(message, "id", None)
        if (
            method == "notifications/initialized"
            and self.initialize_seen
            and not self.initialized
            and identifier is None
        ):
            self.initialized = True
            return
        key = self.key(identifier)
        if identifier is None or key in self.pending:
            self.blocked = True
            return
        params = getattr(message, "params", None)
        is_xml = (
            self.initialized
            and method == "tools/call"
            and isinstance(params, dict)
            and params.get("name") == "eplan_read_xml"
        )
        if method == "initialize" and not self.initialize_seen and not self.initialized and not self.pending:
            self.initialize_seen = True
        elif not is_xml:
            self.blocked = True
        self.pending[key] = is_xml

    def output(self, message, flushed):
        is_xml = self.pending.pop(self.key(getattr(message, "id", None)), None)
        if getattr(message, "method", None) or not flushed or is_xml is None:
            self.blocked = True
        if is_xml:
            result = getattr(message, "result", None)
            if isinstance(result, dict) and not result.get("isError") and "structuredContent" in result:
                self.ready = True
            else:
                self.blocked = True

    def ownership(self):
        current = snapshot()
        active = current["active_trees"]
        current["items"] = current["items"][:active] + (self.history + current["items"][active:])[-16:]
        return current

    def work_status(self):
        status = self.front.work.status()
        if status["record"] is None:
            status["record"] = self.previous_work
        return status

    def check(self):
        if self.frozen or self.blocked:
            return {"state": "protected"}
        if not self.ready or self.pending or self.sending:
            return {"state": "busy"}
        status = self.front.scheduler.status()
        if any(status[k] for k in ("active", "queued", "control_requests")):
            return {"state": "busy"}
        work = self.front.work
        with work.guard:
            ownership = self.ownership()
            record = work.record
            if (
                work.retained is not None
                or ownership["active_trees"]
                or ownership["shared_ledger"].get("unresolved_claims", 0)
                or not record
                or record.get("operation") != "eplan_read_xml"
                or record.get("state") != "drained-demoted"
                or record.get("owner") != work.budget.root_identity
            ):
                return {"state": "protected"}
            original = record.get("demotion", {}).get("original_worker_exits", ())
            if not original or any(
                row.get("exit_code") != 0 or not row.get("terminal") or row["terminal"][-1].get("raw") != 0
                for row in original
            ):
                return {"state": "protected"}
            carry = {
                "completed": status["completed"],
                "rejected": status["rejected"],
                "recent": ownership["items"],
                "last_work": record,
            }
            raw = json.dumps(carry, ensure_ascii=True, separators=(",", ":")).encode()
            if len(raw) > MAX_RESUME_BYTES:
                return {"state": "protected"}
            self.frozen = True
            return {"state": "quiescent", "resume": base64.b64encode(raw).decode("ascii")}
