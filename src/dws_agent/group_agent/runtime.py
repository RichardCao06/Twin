"""Run one allowlisted group; only this runtime can authorize its two replies."""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import unicodedata
import uuid

from dws_agent.executor.executor import Executor
from dws_agent.executor.inbox import Intent
from dws_agent.policy import confirm
from dws_agent.policy.classifier import normalize_argv
from dws_agent.store.audit import get_audit_logger

from .ingress import Account, identity, poll
from .processor import Result

INTERRUPTED = "处理进程中断，未取得结果。请重新 @ 发起任务。"
ACK = "已接单，正在处理。"
LABELS = {"completed": "处理完成", "needs_input": "需要补充", "blocked": "未执行", "failed": "处理失败"}


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def plain_markdown(text: str) -> str:
    # DWS bot sends Markdown; do not let generated text add images, links or mentions.
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))
    text = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "[链接已省略]", text)
    text = html.escape(text.replace("@", "＠"), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~])", r"\\\1", text)


class GroupSender:
    def __init__(self, paths, gate, group: str, robot: str):
        if not identity(group) or not identity(robot):
            raise ValueError("invalid group or robot identifier")
        self.paths, self.gate, self.group, self.robot = paths, gate, group, robot
        self.executor = Executor(paths, policy=gate, gate=self)

    def verify(self, action_id, argv, now=None):
        return confirm.verify_token(action_id, argv, self.paths, now=now).ok

    def send(self, task_key: str, label: str, text: str) -> tuple[str, str | None]:
        created = now()
        title = f"群助手 · {task_key[:12]}"
        message = f"**{title}：{label}**\n\n{plain_markdown(text)}\n\n（由 AI 发送，非本人发言）"
        argv = ["dws", "chat", "message", "send-by-bot", "--group", self.group,
                "--robot-code", self.robot, "--title", title, "--text", message, "--format", "json", "--yes"]
        action_id = f"AI-{created:%Y%m%d}-{uuid.uuid4().hex[:8]}"
        intent = Intent.from_obj({"action_id": action_id, "created_at": created.isoformat(), "source": "work",
                                  "argv": argv, "meta": {"group_task": task_key, "label": label},
                                  "semantic_labels": {"commit_class": "none", "taint": "INTERNAL", "public_ok": False}})
        decision = self.gate.evaluate(intent.raw)
        if decision.decision != "HUMAN_CONFIRM" or decision.level != "R3":
            return "blocked", None
        # Only reachable from the explicitly armed single-group CLI. The token
        # authorizes this exact robot, group and message, not a general R3 action.
        get_audit_logger(self.paths).log({
            "event": "confirm_issued", "actor": "cli", "action_id": action_id,
            "reason": "explicitly armed group-agent reply",
            "detail": {"group_task": task_key, "label": label},
        })
        confirm.issue_token(action_id, normalize_argv(argv), self.gate.policy.confirm_ttl_seconds, self.paths)
        result = self.executor.execute_intent(intent, confirm_token="preauthorized-group-reply")
        if result.decision in ("DENY", "DRAFT"):
            return "blocked", None
        if result.exit_code != 0:
            return "unknown", None
        try:
            response = json.loads(result.stdout_tail)
        except (TypeError, ValueError):
            return "unknown", None
        if not isinstance(response, dict) or response.get("_mock") or response.get("success") is not True:
            return "unknown", None
        envelope = response.get("result", response)
        receipt = envelope.get("processQueryKey") if isinstance(envelope, dict) else None
        return ("accepted", receipt) if identity(receipt) else ("unknown", None)


class Runtime:
    def __init__(self, store, gate):
        self.store, self.gate = store, gate

    def ingest(self, reader, account: Account, group: str) -> int:
        if self.gate.check_kill_switch():
            return 0
        end = now()
        enabled, checkpoint = self.store.window(end)
        start = max(enabled, checkpoint - dt.timedelta(minutes=5))
        return self.store.receive(poll(reader, account, group, start, end), end)

    def step(self, agent, sender: GroupSender, report) -> bool:
        if self.gate.check_kill_switch():
            return False
        task = self.store.next_task()
        if task is None:
            return False
        key = task["key"]
        if task["ack"] == "pending" and self.store.begin_send(key, "ack"):
            self._send(sender, key, "ack", "接单", ACK, report)
        if self.gate.check_kill_switch():
            return True
        if task["work"] == "queued" and self.store.begin_work(key):
            try:
                result = agent.run(self.store.open_text(task["request"]), sensitive=bool(task["sensitive"]))
            except Exception as exc:
                report("processor", exc)
                result = Result("failed", "处理服务出错，未取得结果。请稍后重新发起。")
            self.store.finish_work(key, result.status, result.text)
            return True
        if task["work"] not in LABELS:
            raise RuntimeError("unexpected task work state")
        if task["feedback"] == "pending" and self.store.begin_send(key, "feedback"):
            self._send(sender, key, "feedback", LABELS[task["work"]], self.store.open_text(task["result"]), report)
        return True

    def _send(self, sender, key, phase, label, text, report):
        try:
            status, receipt = sender.send(key, label, text)
        except Exception as exc:
            report("delivery", exc)
            status, receipt = "unknown", None
        self.store.finish_send(key, phase, status, receipt)
