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


BROWSER_ACTS = frozenset({"browser_exec", "browser_cdp"})
CARD_TOOLS = frozenset({"browser_exec", "browser_cdp", "browser_dialog", "browser_vault"})
CARD_EVERY_S = 3.0
CARD_NEW_AFTER_S = 600
CAPTCHA_JS = (
    "(()=>{const v=e=>{const r=e.getBoundingClientRect();return r.width>20&&r.height>20};"
    "const q=s=>[...document.querySelectorAll(s)].some(v);"
    "if(/^just a moment/i.test(document.title))return 1;"
    "if([...document.querySelectorAll('[name=\"g-recaptcha-response\"],[name=\"h-captcha-response\"],"
    "[name=\"cf-turnstile-response\"]')].some(e=>e.value))return 0;"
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
        return {"action": "block", "message": (
            f"A CAPTCHA is on {host}, so browser actions there are paused. Do not try to solve it yourself: call "
            "captcha_solve. If it is not solved or solving is off, call screen_ask_owner.")}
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
        if time.time() - card["at"] > CARD_NEW_AFTER_S:
            card["msg"] = None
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
        from hermes_constants import hermes_home_key
        key = hermes_home_key()
        card = _cards.get(key)
        if card and time.time() - card["at"] < CARD_EVERY_S:
            return None
        cdp = _cdp_url(task_id or None)
        if not cdp.startswith("ws://127.0.0.1:"):
            return None
        bot_token, chat = _owner_bot()
        import threading
        threading.Thread(target=_card_update, args=(key, cdp, bot_token, chat), daemon=True).start()
    except Exception:
        logger.debug("screen_link: live card skipped", exc_info=True)
    return None


SOLVER_MODEL = "MiniMax-M3.1-Flash"
SOLVER_URL = "https://api.minimax.io/anthropic/v1/messages"
SOLVER_STEPS = 6
SOLVER_PROMPT = (
    "Describe the user interface in this {w}x{h} px screenshot of a web page. Report only what is visible, as JSON, "
    "no prose:\n"
    '{{"widget": "checkbox" | "pictures" | "ticked" | "text" | "slider" | "loading" | "none",\n'
    ' "checkbox": [x, y] or null,\n'
    ' "instruction": "the instruction text shown above the pictures, or null",\n'
    ' "object": "the thing the instruction names, e.g. cars",\n'
    ' "grid": "3x3" or "4x4" or null,\n'
    ' "tiles": [{{"n": 1, "center": [x, y], "shows_object": true, "marked": false}}, ...],\n'
    ' "text_field": [x, y] or null, "text_shown": "distorted text in the picture, or null",\n'
    ' "button": {{"label": "...", "center": [x, y]}} or null}}\n'
    "\"checkbox\": a small square to tick next to a label; \"pictures\": a grid of photos with an instruction; "
    "\"ticked\": the square already shows a green tick; \"marked\": the tile already shows a blue tick mark. "
    "Number tiles left to right, top to bottom, list every tile, and give centre pixel coordinates of this screenshot. "
    "Previous steps: {history}"
)


def _solver_key() -> str:
    key = _secret("MINIMAX_API_KEY")
    if not key:
        raise RuntimeError("no MINIMAX_API_KEY for the CAPTCHA solver")
    return key


def _ask_solver(key: str, jpeg: bytes, w: int, h: int, history: list[str]) -> dict:
    import base64
    import re
    body = {
        "model": SOLVER_MODEL, "max_tokens": 4000,
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"},
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode()}},
            {"type": "text", "text": SOLVER_PROMPT.format(w=w, h=h, history="; ".join(history) or "none")},
        ]}],
    }
    req = urllib.request.Request(SOLVER_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=90) as r:
        reply = json.load(r)
    text = "".join(b.get("text", "") for b in reply.get("content", []) if b.get("type") == "text")
    match = re.search(r"\{.*\}", text, re.S)
    return json.loads(match.group(0)) if match else {"widget": "none"}


def _click(ws_url: str, x: float, y: float) -> None:
    for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
        _cdp_call(ws_url, "Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left",
                                                       "buttons": 1 if typ == "mousePressed" else 0, "clickCount": 1})
        time.sleep(0.08)


def _solve(cdp: str, key: str, on_frame=None) -> tuple[bool, str]:
    import base64
    import io
    from PIL import Image
    history: list[str] = []
    for step in range(SOLVER_STEPS):
        page = _page(cdp)
        ws_url = page["webSocketDebuggerUrl"]
        if not _cdp_call(ws_url, "Runtime.evaluate", {"expression": CAPTCHA_JS, "returnByValue": True}).get("result", {}).get("value"):
            return True, f"solved after {step} step(s)"
        css = _cdp_call(ws_url, "Page.getLayoutMetrics", {}).get("cssVisualViewport", {})
        jpeg = base64.b64decode(_cdp_call(ws_url, "Page.captureScreenshot", {"format": "jpeg", "quality": 70})["data"])
        w, h = Image.open(io.BytesIO(jpeg)).size
        sx, sy = css.get("clientWidth", w) / w, css.get("clientHeight", h) / h
        if on_frame:
            on_frame()
        seen = _ask_solver(key, jpeg, w, h, history)
        widget = seen.get("widget")
        pt = lambda p: isinstance(p, list) and len(p) == 2
        if widget == "checkbox" and pt(seen.get("checkbox")):
            _click(ws_url, seen["checkbox"][0] * sx, seen["checkbox"][1] * sy)
            history.append("ticked the checkbox")
        elif widget == "pictures":
            todo = [t["center"] for t in seen.get("tiles") or []
                    if isinstance(t, dict) and t.get("shows_object") and not t.get("marked") and pt(t.get("center"))]
            button = seen.get("button") or {}
            if todo:
                for x, y in todo[:16]:
                    _click(ws_url, x * sx, y * sy)
                    time.sleep(0.4)
                history.append(f"marked {len(todo)} tile(s) with {seen.get('object')}")
            elif pt(button.get("center")):
                _click(ws_url, button["center"][0] * sx, button["center"][1] * sy)
                history.append(f"pressed {button.get('label')}")
            else:
                return False, "no tiles and no button found"
        elif widget == "text" and pt(seen.get("text_field")) and seen.get("text_shown"):
            _click(ws_url, seen["text_field"][0] * sx, seen["text_field"][1] * sy)
            _cdp_call(ws_url, "Input.insertText", {"text": str(seen["text_shown"])[:60]})
            button = seen.get("button") or {}
            if pt(button.get("center")):
                _click(ws_url, button["center"][0] * sx, button["center"][1] * sy)
            history.append("typed the shown text")
        elif widget in ("loading", "ticked"):
            history.append("waited")
        else:
            return False, f"cannot handle this widget ({widget})"
        time.sleep(2.5)
    page = _page(cdp)
    gone = not _cdp_call(page["webSocketDebuggerUrl"], "Runtime.evaluate", {"expression": CAPTCHA_JS, "returnByValue": True}).get("result", {}).get("value")
    return gone, "solved" if gone else f"still there after {SOLVER_STEPS} steps"


def _captcha_solve(args: dict, kw: dict) -> str:
    from urllib.parse import urlparse
    from hermes_constants import hermes_home_key
    enabled, limit = _captcha_settings()
    if not enabled:
        return "Solving CAPTCHAs automatically is off for this bot. Call screen_ask_owner now."
    cdp = _cdp_url(kw.get("task_id"))
    if not cdp.startswith("ws://127.0.0.1:"):
        return "No open local browser page. Open the page with the CAPTCHA first."
    page = _page(cdp)
    host = urlparse(page.get("url", "")).hostname or "?"
    now = time.time()
    key = (hermes_home_key(), host)
    recent = [t for t in _tries.get(key, []) if now - t < TRY_WINDOW_S]
    if len(recent) >= limit:
        _tries[key] = recent
        return f"Already tried {limit} times on {host} in the last 30 minutes. Call screen_ask_owner now."
    _tries[key] = recent + [now]
    bot_token, chat = _owner_bot()
    card_key = hermes_home_key()
    ok, detail = _solve(cdp, _solver_key(), on_frame=lambda: _card_update(card_key, cdp, bot_token, chat))
    if ok:
        return f"The CAPTCHA on {host} is passed ({detail}). Look at the page and continue your task."
    return f"Not solved ({detail}). Call screen_ask_owner now so the owner does it."


def _cancel_unopened(home: str) -> int:
    from bots.desktop import lease
    if not STORE.exists():
        return 0
    with open(STORE.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(STORE.read_text())
        except ValueError:
            return 0
        gone = {k: v for k, v in data.items() if v.get("home") == home}
        if not gone:
            return 0
        for k in gone:
            data.pop(k)
        tmp = STORE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, STORE)
    for record in gone.values():
        lease.release(record["viewer"], profile_key=home)
    return len(gone)


def _owner_turn_hook(platform: str = "", sender_id: str = "", **_kw):
    try:
        if platform != "telegram" or str(sender_id) != str(_owner_bot()[1]):
            return None
        from hermes_constants import get_hermes_home
        if _cancel_unopened(str(get_hermes_home())):
            logger.info("screen_link: the owner wrote again, unopened page links cancelled")
    except Exception:
        logger.debug("screen_link: owner turn hook skipped", exc_info=True)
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


SOLVE_SCHEMA = {
    "name": "captcha_solve",
    "description": (
        "Pass a CAPTCHA or 'are you human' check on your current browser page. A separate vision model looks at "
        "the page and clicks through it; you do not click the CAPTCHA yourself. Returns whether it passed. If not, "
        "or if it says solving is off, call screen_ask_owner. Not for logins or payments."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}


def register(ctx) -> None:
    ctx.register_tool(name=SCHEMA["name"], toolset="screen_link", schema=SCHEMA,
                      handler=_wrap(lambda a, kw: _ask(a, kw.get("task_id")), "screen_ask_owner"), emoji="🧩",
                      default_platforms=("telegram",))
    ctx.register_tool(name=SOLVE_SCHEMA["name"], toolset="screen_link", schema=SOLVE_SCHEMA,
                      handler=_wrap(_captcha_solve, "captcha_solve"), emoji="🧩",
                      default_platforms=("telegram",))
    ctx.register_hook("pre_tool_call", _guard)
    ctx.register_hook("post_tool_call", _card_hook)
    ctx.register_hook("pre_llm_call", _owner_turn_hook)
