"""Privacy classes S / P / X and the field whitelist for shared exports.

S  shared        team ops repository
P  profile       only in the owner's private store (``morfe-memory-<person>``)
X  never stored  secrets, tokens, webhook URLs, off-platform contact data

Rules:
* An event's class is decided by its producer, and a store refuses anything above its scope.
* Anything that looks like a secret or a contact handle is class X and is refused everywhere.
* Moving P data to S needs an explicit export through ``export_shared`` with a whitelist
  approved by the profile holder.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

_SECRET = re.compile(
    r"(hooks\.slack\.com/services/|xox[abprs]-[0-9A-Za-z-]+|gh[pousr]_[0-9A-Za-z]{20,}|"
    r"sk-[0-9A-Za-z]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16})"
)
# phone numbers need phone formatting (+country code, or grouped with separators): bare digit runs
# such as Upwork job ids or Slack message timestamps are identifiers, not contacts
_CONTACT = re.compile(
    r"[\w.+-]+@[\w-]+\.[a-z]{2,}"
    r"|\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}"
    r"|\(\d{3}\)\s?\d{3}[\s.-]\d{4}|(?<!\d)\d{3}[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
    r"|(?:wa\.me|t\.me|skype:)\S+", re.I)

ORDER = {"S": 0, "P": 1, "X": 2}


class PrivacyError(ValueError):
    pass


def scan(value: Any) -> list[str]:
    """Return the kinds of class-X content found anywhere inside ``value``."""
    found: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, BaseModel):
            walk(v.model_dump(mode="json"))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple, set)):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            if _SECRET.search(v):
                found.append("secret")
            if _CONTACT.search(v):
                found.append("contact")

    walk(value)
    return sorted(set(found))


def assert_storable(event, scope: str) -> None:
    if event.privacy == "X":
        raise PrivacyError(f"event {event.type} is class X and may not be stored")
    if ORDER[event.privacy] > ORDER[scope]:
        raise PrivacyError(f"event {event.type} is class {event.privacy}; this store only holds {scope}")
    bad = scan(event.payload)
    if bad:
        raise PrivacyError(f"event {event.type} payload contains class-X content: {', '.join(bad)}")


def export_shared(record: dict, whitelist: list[str]) -> dict:
    """Project a private record onto the fields its owner agreed to share."""
    out = {}
    for key in whitelist:
        node, src = out, record
        parts = key.split(".")
        for p in parts[:-1]:
            if not isinstance(src, dict) or p not in src:
                break
            src = src[p]
            node = node.setdefault(p, {})
        else:
            if isinstance(src, dict) and parts[-1] in src:
                node[parts[-1]] = src[parts[-1]]
    if scan(out):
        raise PrivacyError("export contains class-X content")
    return out
