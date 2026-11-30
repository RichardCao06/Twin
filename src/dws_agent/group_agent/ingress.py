"""Poll structured @me events for one group using the current DWS identity."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass

from dws_agent.privacy.redaction import redact

_CST = dt.timezone(dt.timedelta(hours=8))


class IngressError(RuntimeError):
    pass


def digest(*fields: str) -> str:
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def identity(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isascii() and value.isprintable() and not any(
        ch.isspace() for ch in value
    ) and not value.startswith("-")


@dataclass(frozen=True)
class Account:
    corp: str
    user: str
    sender: str
    display_name: str

    @classmethod
    def read(cls, reader, expected_user: str) -> Account:
        payload = reader.self_employee()
        result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
        if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
            raise IngressError("unverified DWS account or ambiguous organization")
        employee = result[0].get("orgEmployeeModel")
        if not isinstance(employee, dict):
            raise IngressError("missing DWS employee identity")
        corp, user, sender = (employee.get(k) for k in ("corpId", "userId", "openDingTalkId"))
        display_name = employee.get("orgUserName")
        if not all(map(identity, (corp, user, sender))) or user != expected_user:
            raise IngressError("DWS account does not match the configured user")
        if not isinstance(display_name, str) or not display_name.strip():
            raise IngressError("DWS account has no display name")
        return cls(corp, user, sender, display_name.strip())


def _message_time(raw: object) -> dt.datetime:
    if not isinstance(raw, str) or not raw:
        raise IngressError("missing mention timestamp")
    try:
        value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IngressError("invalid mention timestamp") from exc
    # DWS list-mentions emits timezone-less local time in UTC+8.
    return value if value.tzinfo else value.replace(tzinfo=_CST)


@dataclass(frozen=True)
class Mention:
    key: str
    request: str
    sensitive: bool


def poll(reader, account: Account, group: str, start: dt.datetime, end: dt.datetime) -> list[Mention]:
    cursor = "0"
    cursors = set()
    mentions = []
    name = re.escape(account.display_name)
    leading_at = re.compile(rf"^[@＠]\s*{name}(?:\s*[（(]{name}[）)])?\s*")
    while cursor not in cursors:
        cursors.add(cursor)
        payload = reader.chat_mentions_page(group, start=start.isoformat(), end=end.isoformat(), cursor=cursor)
        result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
        if not isinstance(result, dict) or not isinstance(result.get("hasMore"), bool):
            raise IngressError("invalid DWS mention response")
        conversations = result.get("conversationMessagesList")
        if not isinstance(conversations, list):
            raise IngressError("missing DWS conversation list")
        for conv in conversations:
            if not isinstance(conv, dict):
                raise IngressError("invalid DWS conversation record")
            if conv.get("openConversationId") != group or conv.get("singleChat") is not False:
                continue
            messages = conv.get("messages")
            if not isinstance(messages, list):
                raise IngressError("invalid DWS message list")
            for msg in messages:
                if not isinstance(msg, dict):
                    raise IngressError("invalid DWS message record")
                if msg.get("openConversationId", group) != group or msg.get("sendType") != "user":
                    continue
                sender, mid = msg.get("senderOpenDingTalkId"), msg.get("openMessageId")
                if not identity(sender) or not identity(mid) or sender == account.sender:
                    continue
                when = _message_time(msg.get("createTime"))
                if not start <= when <= end:
                    continue
                content = msg.get("content")
                screened = redact(leading_at.sub("", content.lstrip()) if isinstance(content, str) else "")
                mentions.append(Mention(digest(account.corp, group, mid), screened.text, screened.max_taint == "SENSITIVE"))
        if not result["hasMore"]:
            return mentions
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            raise IngressError("missing DWS mention cursor")
    raise IngressError("repeated DWS mention cursor")
