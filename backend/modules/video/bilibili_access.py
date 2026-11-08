"""Pin one actor's Bilibili credentials to a parse, preview or download."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from fastapi import HTTPException

from backend.modules.accounts import service as accounts
from backend.modules.video import bilibili_session, urls


@dataclass
class Access:
    actor: int
    revision: str
    mode: str = "guest"
    cookies: list[dict] = field(default_factory=list, repr=False)
    expires_at: float | None = None
    checked_at: float = 0

    def check(self, *, force=False):
        if not self.actor:
            return
        if not force and time.monotonic() - self.checked_at < 1:
            return
        value, _ = bilibili_session.session(self.actor, verify=False)
        if revision(self.actor, value) != self.revision:
            raise HTTPException(409, "B站连接状态已变化，请刷新画质后重试。")
        self.checked_at = time.monotonic()

    def ttl(self, maximum: int) -> int:
        return min(maximum, max(0, int(self.expires_at - time.time()))) if self.expires_at else maximum


active: ContextVar[Access | None] = ContextVar("bilibili_access", default=None)


def revision(actor: int, value: dict | None) -> str:
    if not value:
        return f"guest:{actor}"
    # Verification timestamps and randomized ciphertext must not change cache identity.
    stable = {key: value.get(key) for key in ("created_at", "bilibili_uid", "cookies")}
    message = json.dumps([actor, stable], sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(accounts.signing_key().encode(), message, hashlib.sha256).hexdigest()


def capture(url: str, *, verify=True) -> Access | None:
    if not urls._is_bilibili_url(url):
        return None
    actor = accounts.current().id if accounts.principal.get() else 0
    pinned = active.get()
    if pinned is not None and pinned.actor == actor:
        return pinned
    if not actor:
        return Access(0, "guest:0")
    previous, _ = bilibili_session.session(actor, verify=False)
    value, _ = bilibili_session.session(actor) if verify and previous else (previous, None)
    return Access(actor, revision(actor, value), "bound" if value else "expired" if previous else "guest",
                  value["cookies"] if value else [], value["expires_at"] if value else None)


@contextmanager
def scope(url: str, access: Access | None = None):
    access = access or capture(url)
    marker = active.set(access)
    try:
        if access:
            access.check(force=True)
        yield access
    finally:
        active.reset(marker)


def current_revision(url: str) -> str:
    access = capture(url, verify=False)
    return access.revision if access else ""


def validate(url: str, expected: str | None):
    """Check stored preview metadata using the current actor, never stored credentials."""
    access = capture(url, verify=False)
    if access and (expected != access.revision):
        raise HTTPException(410, "B站连接状态已变化，请刷新画质后重新播放。")


def strict_format(url: str, selection: str | None) -> str | None:
    # Existing history includes /best. An explicit selection must not fall back to
    # another video's quality when login or membership has expired.
    if (selection and urls._is_bilibili_url(url) and selection.endswith("+bestaudio/best")
            and not selection.startswith(("bestvideo+", "bv+", "bv*+"))):
        return selection.removesuffix("/best")
    return selection
