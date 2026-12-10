"""screen_ask_owner: a one-time link to this bot's current browser page, sent straight to its owner's chat.

The token never reaches the model: the tool stores its hash with the page's DevTools endpoint in the store the
screen_link server reads, takes the Bot Desktop lease for the coming viewer (so the agent is fenced and the
browser janitor keeps the page alive while the owner gets to it) and posts the link through the profile's own bot.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

STORE = Path("/home/dietpi/.hermes/screen_link/tokens.json")
PUBLIC_BASE = "https://junior-server.taildeb23e.ts.net:8443"
TTL_S = 900


def _secret(name: str) -> str:
    try:
        from agent.secret_scope import get_secret
        return (get_secret(name) or "").strip()
    except Exception:
        return os.environ.get(name, "").strip()


def _owner_bot() -> tuple[str, int]:
    token = _secret("TELEGRAM_BOT_TOKEN")
    chat = _secret("TELEGRAM_HOME_CHANNEL") or _secret("TELEGRAM_ALLOWED_USERS").split(",")[0].strip()
    if not token or ":" not in token or not chat.lstrip("-").isdigit():
        raise RuntimeError("no TELEGRAM_BOT_TOKEN or owner chat for this profile")
    return token, int(chat)


def _cdp_url(task_id: str | None) -> str:
    from browser import session as bs
    from hermes_constants import hermes_home_key
    info = bs.session_for_task(task_id) if task_id else {}
    if not info.get("cdp_url"):
        home = hermes_home_key()
        with bs._cleanup_lock:
            info = next((i for i in bs._active_sessions.values() if i.get("home_key") == home and i.get("cdp_url")), {})
    return str(info.get("cdp_url") or "")


def _store(record_key: str, record: dict) -> None:
    STORE.parent.mkdir(mode=0o700, exist_ok=True)
    with open(STORE.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(STORE.read_text()) if STORE.exists() else {}
        except ValueError:
            data = {}
        data[record_key] = record
        tmp = STORE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, STORE)


def _ask(args: dict, task_id: str | None) -> str:
    from bots.desktop import lease
    from hermes_constants import get_hermes_home
    cdp = _cdp_url(task_id)
    if not cdp.startswith("ws://127.0.0.1:"):
        return "No open local browser page to show. Open the page that needs the person in your browser first, then call this again."
    reason = str(args.get("reason") or "").strip()[:200] or "нужна ваша помощь на странице"
    bot_token, chat = _owner_bot()
    token, viewer = secrets.token_urlsafe(32), "screen-link:" + secrets.token_urlsafe(16)
    home = str(get_hermes_home())
    lease.acquire(viewer, profile_key=home, reason=reason)
    _store(hashlib.sha256(token.encode()).hexdigest(),
           {"home": home, "exp": time.time() + TTL_S, "reason": reason, "cdp": cdp, "viewer": viewer})
    payload = {
        "chat_id": chat,
        "text": f"🧩 Нужна ваша помощь: {reason}\n\nСсылка одноразовая и действует {TTL_S // 60} минут. "
                "Когда закончите, нажмите на странице «Готово» и напишите мне «продолжай».",
        "reply_markup": {"inline_keyboard": [[{"text": "Открыть страницу", "url": f"{PUBLIC_BASE}/s/{token}"}]]},
    }
    req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/sendMessage",
                                 data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.load(resp)
    except urllib.error.HTTPError as exc:
        lease.release(viewer, profile_key=home)
        raise RuntimeError(f"Telegram refused the message: {exc.code}") from None
    return ("A one-time link to your current browser page was sent to your owner's chat. Your browser is paused "
            "for you until they finish. Stop now: in your reply say what they need to do on the page and that you "
            "will continue when they write that they are done.")


def _handler(args: dict, **kw) -> str:
    try:
        return json.dumps({"result": _ask(args or {}, kw.get("task_id"))}, ensure_ascii=False)
    except Exception as exc:
        logger.exception("screen_link: screen_ask_owner failed")
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


SCHEMA = {
    "name": "screen_ask_owner",
    "description": (
        "Ask your owner to act on your current browser page in person: a CAPTCHA, an 'are you human' check, a "
        "login step or a payment confirmation you must not do yourself. Sends them a one-time link that shows "
        "only that page and lets them click and type in it. Open the page first. After calling, end your turn "
        "and wait for them to say they are done; then look at the page again before continuing."
    ),
    "parameters": {
        "type": "object",
        "properties": {"reason": {"type": "string", "description": "What they need to do, in Russian, one short sentence, e.g. \"пройти капчу на сайте silpo.ua\"."}},
        "required": ["reason"],
    },
}


def register(ctx) -> None:
    ctx.register_tool(name=SCHEMA["name"], toolset="screen_link", schema=SCHEMA, handler=_handler, emoji="🧩",
                      default_platforms=("telegram",))
