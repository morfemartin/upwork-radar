"""Slack Intelligence without a server.

* One updatable alert per job: the first message is sent with ``chat.postMessage``; its
  ``ts`` is stored in the state (``slack_ts`` / ``slack_channel``) and every later stage
  (announced -> drafted -> decision) edits the same message with ``chat.update``.
* Decisions come back as reactions, read by polling ``reactions.get`` (no public endpoint,
  no server): ✅ go · ❌ pass · 👀 watch · 🔍 research · 📨 sent.
  Each reaction becomes an append-only Event with an idempotency key
  ``hash(<ts>:<reaction>:<user>)``, so polling twice never duplicates a decision.
* Without a bot token everything falls back to the incoming webhook (post only).

The token is read only from ``SLACK_BOT_TOKEN``; tokens and webhook URLs are never
printed, logged or stored (``redact`` scrubs them from any error text).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

from .contracts import Event

REACTIONS = {
    "white_check_mark": "decision_go",
    "heavy_check_mark": "decision_go",
    "x": "decision_pass",
    "eyes": "decision_watch",
    "mag": "decision_research",
    "incoming_envelope": "decision_sent",
}

_REDACT = re.compile(r"(xox[abprs]-[0-9A-Za-z-]+|https://hooks\.slack\.com/\S+)")


def redact(text: object) -> str:
    return _REDACT.sub("[redacted]", str(text))


class SlackError(RuntimeError):
    def __init__(self, message: str):
        super().__init__(redact(message))


class Transport(Protocol):
    def __call__(self, method: str, payload: dict) -> dict: ...


class UrllibTransport:
    """Real Slack Web API. The token never leaves this object."""

    def __init__(self, token: str | None = None, timeout: float = 15.0):
        self._token = token or os.environ.get("SLACK_BOT_TOKEN", "")
        self.timeout = timeout

    def __bool__(self) -> bool:
        return bool(self._token)

    def __repr__(self) -> str:
        return "UrllibTransport(token=[redacted])"

    def __call__(self, method: str, payload: dict) -> dict:
        if not self._token:
            raise SlackError("SLACK_BOT_TOKEN is not set")
        if method == "reactions.get":
            from urllib.parse import urlencode
            req = urllib.request.Request(f"https://slack.com/api/{method}?{urlencode(payload)}",
                                         headers={"Authorization": f"Bearer {self._token}"})
        else:
            req = urllib.request.Request(f"https://slack.com/api/{method}", data=json.dumps(payload).encode(),
                                         headers={"Authorization": f"Bearer {self._token}",
                                                  "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:  # never let the request (with its header) surface
            raise SlackError(f"{method} failed: {exc}") from None


class FakeTransport:
    """Test double: answers from JSON fixtures and records every call."""

    def __init__(self, responses: dict[str, list[dict] | dict] | None = None):
        self.responses = responses or {}
        self.calls: list[tuple[str, dict]] = []

    @classmethod
    def from_dir(cls, directory: str | Path) -> "FakeTransport":
        resp = {}
        for f in Path(directory).glob("*.json"):
            resp[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        return cls(resp)

    def __call__(self, method: str, payload: dict) -> dict:
        self.calls.append((method, payload))
        r = self.responses.get(method, {"ok": True})
        if isinstance(r, list):
            return r.pop(0) if r else {"ok": True}
        if method == "chat.postMessage" and r.get("ok") and "ts" not in r:
            return {"ok": True, "ts": f"1700000000.{len(self.calls):06d}", "channel": payload.get("channel")}
        return r


class SlackClient:
    def __init__(self, transport: Transport, channel: str):
        self.t = transport
        self.channel = channel

    def _call(self, method: str, payload: dict) -> dict:
        r = self.t(method, payload)
        if not r.get("ok"):
            raise SlackError(f"{method}: {r.get('error', 'unknown error')}")
        return r

    def post_or_update(self, job_id: str, text: str, blocks: list | None, state) -> str:
        """Send the job's alert, or edit it in place if it was already sent. Returns the ts.

        ``state`` is a radar.state.State opened under lock (``State.open``)."""
        info = state.seen.get(job_id) or {}
        ts, channel = info.get("slack_ts"), info.get("slack_channel") or self.channel
        payload = {"channel": channel, "text": text}
        if blocks:
            payload["blocks"] = blocks
        if ts:
            self._call("chat.update", {**payload, "ts": ts})
            return ts
        r = self._call("chat.postMessage", payload)
        ts = r["ts"]
        state.mark(job_id, slack_ts=ts, slack_channel=r.get("channel") or channel)
        return ts

    def reactions(self, ts: str, channel: str | None = None) -> list[tuple[str, str]]:
        """(reaction name, user id) pairs on one message."""
        r = self._call("reactions.get", {"channel": channel or self.channel, "timestamp": ts, "full": "true"})
        out = []
        for rx in (r.get("message") or {}).get("reactions") or []:
            for user in rx.get("users") or []:
                out.append((rx["name"], user))
        return out


def reaction_key(ts: str, name: str, user: str) -> str:
    """Idempotency key for one reaction. Hashed: long digit runs (Slack ts) trip the
    class-X contact detector, and the raw ts adds nothing to the decision."""
    digest = hashlib.sha256(f"{ts}:{name}:{user}".encode()).hexdigest()[:24]
    return "rx_" + digest.translate(str.maketrans("0123456789", "ghijklmnop"))   # letters only


def poll_reactions(client: SlackClient, messages: dict[str, tuple[str, str]],
                   people: dict[str, str] | None = None,
                   now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> list[Event]:
    """messages: job_id -> (channel, ts). people: slack user id -> person key."""
    people = people or {}
    events = []
    for job_id, (channel, ts) in sorted(messages.items()):
        for name, user in client.reactions(ts, channel):
            etype = REACTIONS.get(name.split("::")[0])
            if not etype:
                continue
            events.append(Event(ts=now(), producer="slack", type=etype, job_id=job_id,
                                profile=people.get(user),
                                payload={"key": reaction_key(ts, name, user), "reaction": name,
                                         "slack_user": user}))
    return events


def webhook_post(payload: dict, poster: Callable[[dict], None] | None = None) -> None:
    """Fallback when no bot token: the incoming webhook used by `radar notify`."""
    if poster is None:
        from .notify import post as poster
    try:
        poster(payload)
    except Exception as exc:
        raise SlackError(str(exc)) from None
