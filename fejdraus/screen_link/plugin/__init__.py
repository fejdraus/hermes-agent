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


_tries: dict[tuple[str, str], list[float]] = {}
TRY_WINDOW_S = 1800


def _captcha_settings() -> tuple[bool, int]:
    from hermes_cli.config import load_config_readonly
    cfg = (load_config_readonly().get("plugins") or {}).get("screen_link") or {}
    return bool(cfg.get("captcha_self_solve")), max(1, min(int(cfg.get("captcha_max_attempts") or 3), 5))


def _captcha_try(args: dict) -> str:
    from urllib.parse import urlparse
    from hermes_constants import hermes_home_key
    enabled, limit = _captcha_settings()
    if not enabled:
        return "Solving CAPTCHAs yourself is off for this bot. Call screen_ask_owner now."
    host = urlparse(str(args.get("url") or "")).hostname or "?"
    now = time.time()
    key = (hermes_home_key(), host)
    recent = [t for t in _tries.get(key, []) if now - t < TRY_WINDOW_S]
    if len(recent) >= limit:
        _tries[key] = recent
        return f"Attempt limit reached ({limit} on {host} in 30 minutes). Do not try again: call screen_ask_owner now."
    recent.append(now)
    _tries[key] = recent
    return (f"Go: attempt {len(recent)} of {limit} on {host}. Try once (tick the checkbox, read the text, or pick the "
            "tiles from a screenshot), then check the page. If it is still there, call captcha_try again before the "
            "next attempt.")


GRANT_S = 120
BROWSER_ACTS = frozenset({"browser_exec", "browser_cdp"})
CARD_TOOLS = frozenset({"browser_exec", "browser_cdp", "browser_dialog", "browser_vault"})
CARD_EVERY_S = 3.0
CAPTCHA_JS = (
    "(()=>{const v=e=>{const r=e.getBoundingClientRect();return r.width>20&&r.height>20};"
    "const q=s=>[...document.querySelectorAll(s)].some(v);"
    "if(/^just a moment/i.test(document.title))return 1;"
    "return q('iframe[src*=\"recaptcha/api2/anchor\"]:not([src*=\"size=invisible\"]),iframe[src*=\"recaptcha/api2/bframe\"],"
    "iframe[src*=\"hcaptcha.com\"],iframe[src*=\"challenges.cloudflare.com\"]')?1:0})()"
)
_cards: dict[str, dict] = {}


def _http_json(url: str):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=3) as r:
        return json.load(r)


def _page(cdp: str) -> dict:
    from urllib.parse import urlparse
    port = urlparse(cdp).port
    return next((t for t in _http_json(f"http://127.0.0.1:{port}/json/list")
                 if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), {})


def _cdp_call(page_ws: str, method: str, params: dict) -> dict:
    from websockets.sync.client import connect
    with connect(page_ws, open_timeout=3, close_timeout=1, max_size=None, proxy=None) as ws:
        ws.send(json.dumps({"id": 1, "method": method, "params": params}))
        deadline = time.time() + 8
        while time.time() < deadline:
            msg = json.loads(ws.recv(timeout=max(0.1, deadline - time.time())))
            if msg.get("id") == 1:
                return msg.get("result") or {}
    return {}


def _granted(host: str) -> bool:
    from hermes_constants import hermes_home_key
    return any(time.time() - t < GRANT_S for t in _tries.get((hermes_home_key(), host), []))


def _guard(tool_name: str = "", task_id: str = "", **_kw):
    if tool_name not in BROWSER_ACTS:
        return None
    try:
        from bots.desktop import lease
        if lease.human_holds():
            return None
        cdp = _cdp_url(task_id or None)
        if not cdp.startswith("ws://127.0.0.1:"):
            return None
        page = _page(cdp)
        if not page:
            return None
        found = _cdp_call(page["webSocketDebuggerUrl"], "Runtime.evaluate",
                          {"expression": CAPTCHA_JS, "returnByValue": True}).get("result", {}).get("value")
        if not found:
            return None
        from urllib.parse import urlparse
        host = urlparse(page.get("url", "")).hostname or "?"
        if _granted(host):
            return None
        return {"action": "block", "message": (
            f"A CAPTCHA is on {host}. Browser actions there are paused: call captcha_try with the page URL first "
            "and follow its answer (it may tell you to call screen_ask_owner).")}
    except Exception:
        logger.debug("screen_link: captcha guard skipped", exc_info=True)
        return None


def _multipart(fields: dict, photo: bytes) -> tuple[bytes, str]:
    boundary = secrets.token_hex(16)
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="page.jpg"\r\n'
                 "Content-Type: image/jpeg\r\n\r\n".encode() + photo + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def _tg(bot_token: str, method: str, fields: dict, photo: bytes) -> dict:
    body, ctype = _multipart(fields, photo)
    req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/{method}", data=body,
                                 headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _card_update(key: str, cdp: str, bot_token: str, chat: int) -> None:
    import base64
    card = _cards.setdefault(key, {"lock": __import__("threading").Lock(), "msg": None, "at": 0.0})
    if not card["lock"].acquire(blocking=False):
        return
    try:
        page = _page(cdp)
        if not page:
            return
        shot = _cdp_call(page["webSocketDebuggerUrl"], "Page.captureScreenshot", {"format": "jpeg", "quality": 55})
        if not shot.get("data"):
            return
        photo = base64.b64decode(shot["data"])
        from urllib.parse import urlparse
        caption = f"🌐 {urlparse(page.get('url', '')).hostname or ''} — {page.get('title', '')}"[:200]
        if card["msg"] is None:
            sent = _tg(bot_token, "sendPhoto", {"chat_id": chat, "caption": caption, "disable_notification": "true"}, photo)
            card["msg"] = sent.get("result", {}).get("message_id")
        else:
            media = json.dumps({"type": "photo", "media": "attach://photo", "caption": caption})
            _tg(bot_token, "editMessageMedia", {"chat_id": chat, "message_id": card["msg"], "media": media}, photo)
        card["at"] = time.time()
    except Exception:
        logger.debug("screen_link: live card update failed", exc_info=True)
    finally:
        card["lock"].release()


def _card_hook(tool_name: str = "", task_id: str = "", turn_id: str = "", **_kw):
    if tool_name not in CARD_TOOLS:
        return None
    try:
        from hermes_cli.config import load_config_readonly
        if ((load_config_readonly().get("plugins") or {}).get("screen_link") or {}).get("live_card") is False:
            return None
        from bots.desktop import lease
        if lease.human_holds():
            return None
        key = turn_id or task_id or "default"
        card = _cards.get(key)
        if card and time.time() - card["at"] < CARD_EVERY_S:
            return None
        cdp = _cdp_url(task_id or None)
        if not cdp.startswith("ws://127.0.0.1:"):
            return None
        bot_token, chat = _owner_bot()
        import threading
        threading.Thread(target=_card_update, args=(key, cdp, bot_token, chat), daemon=True).start()
        if len(_cards) > 200:
            for old in sorted(_cards, key=lambda k: _cards[k]["at"])[:100]:
                _cards.pop(old, None)
    except Exception:
        logger.debug("screen_link: live card skipped", exc_info=True)
    return None


def _wrap(fn, name: str):
    def handler(args: dict, **kw) -> str:
        try:
            return json.dumps({"result": fn(args or {}, kw)}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("screen_link: %s failed", name)
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
    return handler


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


TRY_SCHEMA = {
    "name": "captcha_try",
    "description": (
        "Call before EVERY attempt to solve a CAPTCHA or 'are you human' check yourself. It says whether this bot "
        "may solve CAPTCHAs on its own and counts attempts per site; follow its answer. Not for logins or payments: "
        "those always go to screen_ask_owner."
    ),
    "parameters": {
        "type": "object",
        "properties": {"url": {"type": "string", "description": "URL of the page with the CAPTCHA."}},
        "required": ["url"],
    },
}


def register(ctx) -> None:
    ctx.register_tool(name=SCHEMA["name"], toolset="screen_link", schema=SCHEMA,
                      handler=_wrap(lambda a, kw: _ask(a, kw.get("task_id")), "screen_ask_owner"), emoji="🧩",
                      default_platforms=("telegram",))
    ctx.register_tool(name=TRY_SCHEMA["name"], toolset="screen_link", schema=TRY_SCHEMA,
                      handler=_wrap(lambda a, kw: _captcha_try(a), "captcha_try"), emoji="🧩",
                      default_platforms=("telegram",))
    ctx.register_hook("pre_tool_call", _guard)
    ctx.register_hook("post_tool_call", _card_hook)
