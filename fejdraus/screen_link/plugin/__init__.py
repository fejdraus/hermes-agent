"""screen_ask_owner: a one-time link to this bot's current browser page, sent straight to its owner's chat.

The token never reaches the model: the tool stores its hash with the page's DevTools endpoint in the store the
screen_link server reads, takes the Bot Desktop lease for the coming viewer (so the agent is fenced and the
browser janitor keeps the page alive while the owner gets to it) and posts the link through the profile's own bot.
"""
from __future__ import annotations

import fcntl
import hashlib
import itertools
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
    if (rejected := _rejection(cdp)):
        return rejected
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
REJECT_WATCH_S = 6.0
_rejected: dict[tuple[str, str], float] = {}


def _rejection(cdp: str) -> str:
    """What to tell the model when Cloudflare turned this browser down, or ``""`` when it did not."""
    from urllib.parse import urlparse
    from hermes_constants import hermes_home_key
    try:
        if not _turnstile_rejected(cdp, REJECT_WATCH_S):
            return ""
        host = urlparse(_page(cdp).get("url", "")).hostname or "?"
    except Exception:
        logger.debug("screen_link: rejection check skipped", exc_info=True)
        return ""
    _rejected[(hermes_home_key(), host)] = time.time()
    logger.info("screen_link: Cloudflare rejected the browser on %s, no link sent", host)
    return (
        f"Cloudflare rejected your browser on {host}. NO link was sent: a person clicking in this same browser is "
        "rejected too. Do not reload, retry, call captcha_solve or ask for a link again, and do not try to get "
        "around the check. Finish now by telling your owner, in their language, that the site does not let your "
        "browser in, and hand over everything needed to do it themselves from their phone: the page address and, "
        "for an order, the exact items, options, quantity, prices, the branch or delivery address. Mark what you "
        "did not verify. Say plainly that nothing has been ordered or submitted. You may still read pages of this "
        "site that open without the check.")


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
    "if(document.querySelector('.geetest_lock_success'))return 0;"
    "return q('iframe[src*=\"recaptcha/api2/anchor\"]:not([src*=\"size=invisible\"]),iframe[src*=\"recaptcha/api2/bframe\"],"
    "iframe[src*=\"hcaptcha.com\"],iframe[src*=\"challenges.cloudflare.com\"],.geetest_holder,.geetest_box,"
    ".geetest_panel_box')?1:0})()"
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
        from hermes_constants import hermes_home_key
        if time.time() - _rejected.get((hermes_home_key(), host), 0) < TRY_WINDOW_S:
            return None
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
SOLVER_STEPS = 8
STT_URL = "https://api.minimax.io/v1/speech_to_text"
SOLVER_PROMPT = (
    "Describe the user interface in this {w}x{h} px screenshot of a web page. Report only what is visible, as JSON, "
    "no prose:\n"
    '{{"widget": "checkbox" | "start" | "pictures" | "ticked" | "text" | "slider" | "audio" | "loading" | "none",\n'
    ' "checkbox": [x, y] or null,\n'
    ' "instruction": "the instruction text shown above the pictures, or null",\n'
    ' "object": "the thing the instruction names, e.g. cars",\n'
    ' "grid": "3x3" or "4x4" or null,\n'
    ' "tiles": [{{"n": 1, "center": [x, y], "shows_object": true, "marked": false}}, ...],\n'
    ' "text_field": [x, y] or null, "text_shown": "distorted text in the picture, or null",\n'
    ' "button": {{"label": "...", "center": [x, y]}} or null,\n'
    ' "handle": [x, y] or null, "piece": [x, y] or null, "target": [x, y] or null}}\n'
    "\"checkbox\": a small square to tick next to a label; \"start\": a box or button that opens a check, labelled "
    "like 'Click to verify' or 'I am human' (give it as button); \"pictures\": a grid of photos with an instruction; "
    "\"ticked\": the square already shows a green tick; \"marked\": the tile already shows a blue tick mark; "
    "\"slider\": a knob to drag along a track, often with a puzzle piece and a matching gap in a picture - give the "
    "knob centre as handle, the piece centre as piece and the gap centre (or the track's right end when there is no "
    "picture) as target; \"audio\": a sound player with an answer field. "
    "Number tiles left to right, top to bottom, list every tile, and give centre pixel coordinates of this screenshot. "
    "When the pictures are one image (no grid) where named objects or icons must be clicked, list each of those "
    "objects as a tile in the order the instruction names them, with shows_object true. "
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


def _drag(ws_url: str, x0: float, y0: float, x1: float, y1: float) -> None:
    import math
    import random

    def move(typ: str, x: float, y: float) -> None:
        _cdp_call(ws_url, "Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left",
                                                       "buttons": 0 if typ == "mouseReleased" else 1, "clickCount": 1})

    _cdp_call(ws_url, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 - 3, "y": y0 + 2, "button": "none"})
    time.sleep(random.uniform(0.15, 0.35))
    move("mousePressed", x0, y0)
    time.sleep(random.uniform(0.1, 0.25))
    over = random.uniform(3, 7) * (1 if x1 >= x0 else -1)
    steps = random.randint(28, 42)
    bend = random.uniform(-6, 6)
    for i in range(1, steps + 1):
        t = i / steps
        ease = 1 - (1 - t) ** 3
        x = x0 + (x1 + over - x0) * ease
        y = y0 + (y1 - y0) * ease + bend * math.sin(math.pi * t) + random.uniform(-0.8, 0.8)
        move("mouseMoved", x, y)
        time.sleep(random.uniform(0.012, 0.03) * (1 + 2 * t))
    for i in range(1, 5):
        move("mouseMoved", x1 + over * (1 - i / 4), y1 + random.uniform(-0.5, 0.5))
        time.sleep(random.uniform(0.03, 0.06))
    time.sleep(random.uniform(0.1, 0.3))
    move("mouseReleased", x1, y1)


class _Frame:
    """One DevTools session on the frame whose URL contains ``needle``: a cross-site frame is its own target
    (frame-local coordinates), a same-site one lives in the page and is reached through an isolated world,
    with clicks offset by the frame element's box."""

    def __init__(self, cdp: str, needle: str):
        from urllib.parse import urlparse
        from websockets.sync.client import connect
        port = urlparse(cdp).port
        targets = _http_json(f"http://127.0.0.1:{port}/json/list")
        own = next((t for t in targets if t.get("type") == "iframe" and needle in t.get("url", "")), None)
        page = next((t for t in targets if t.get("type") == "page"), None)
        target = own or page
        if not target:
            raise LookupError("no page")
        self._ws = connect(target["webSocketDebuggerUrl"], open_timeout=3, close_timeout=1, max_size=None, proxy=None)
        self._ids = itertools.count(1)
        self.ctx, self.dx, self.dy = None, 0.0, 0.0
        if own:
            return
        frame = self._find(self.call("Page.getFrameTree")["frameTree"], needle)
        if not frame:
            self.close()
            raise LookupError(f"no frame with {needle}")
        self.ctx = self.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": "screen_link"})["executionContextId"]
        self.call("DOM.getDocument", {"depth": 0})
        owner = self.call("DOM.getFrameOwner", {"frameId": frame})
        quad = self.call("DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]})["model"]["content"]
        self.dx, self.dy = quad[0], quad[1]

    def _find(self, node: dict, needle: str):
        if needle in node["frame"].get("url", ""):
            return node["frame"]["id"]
        for child in node.get("childFrames") or []:
            if found := self._find(child, needle):
                return found
        return None

    def call(self, method: str, params: dict | None = None) -> dict:
        n = next(self._ids)
        self._ws.send(json.dumps({"id": n, "method": method, "params": params or {}}))
        deadline = time.time() + 10
        while time.time() < deadline:
            msg = json.loads(self._ws.recv(timeout=max(0.1, deadline - time.time())))
            if msg.get("id") == n:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result") or {}
        raise TimeoutError(method)

    def js(self, expr: str):
        params = {"expression": expr, "returnByValue": True}
        if self.ctx is not None:
            params["contextId"] = self.ctx
        return self.call("Runtime.evaluate", params).get("result", {}).get("value")

    def click(self, selector: str) -> bool:
        rect = self.js(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return null;"
                       "const r=e.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()")
        if not rect:
            return False
        x, y = rect[0] + self.dx, rect[1] + self.dy
        for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left",
                                                   "buttons": 1 if typ == "mousePressed" else 0, "clickCount": 1})
            time.sleep(0.08)
        return True

    def close(self) -> None:
        self._ws.close()


def _turnstile_rejected(cdp: str, wait_s: float = 0.0) -> bool:
    """Whether the Cloudflare widget on the page shows its "verification failed" state. Its texts are localized
    and its ids random, so the state is told by layout: the failure text is the first paragraph of the widget,
    the expired and timed-out ones follow it. The widget retries by itself, hence ``wait_s``."""
    from urllib.parse import urlparse
    port = urlparse(cdp).port
    deadline = time.time() + wait_s
    while True:
        widgets = [t for t in _http_json(f"http://127.0.0.1:{port}/json/list")
                   if t.get("type") == "iframe" and "challenges.cloudflare.com" in t.get("url", "")]
        for widget in widgets:
            snap = _cdp_call(widget["webSocketDebuggerUrl"], "DOMSnapshot.captureSnapshot", {"computedStyles": []})
            strings = snap.get("strings") or []
            for doc in snap.get("documents") or []:
                shown = set(doc["layout"]["nodeIndex"])
                first = next((i for i, name in enumerate(doc["nodes"]["nodeName"]) if strings[name] == "P"), None)
                if first in shown:
                    return True
        if not widgets or time.time() >= deadline:
            return False
        time.sleep(0.5)


def _js(ws_url: str, expr: str):
    return _cdp_call(ws_url, "Runtime.evaluate", {"expression": expr, "returnByValue": True}).get("result", {}).get("value")


def _transcribe(key: str, audio: bytes) -> str:
    import re
    import requests
    resp = requests.post(STT_URL, headers={"Authorization": f"Bearer {key}"}, data={"model": "asr-1.0"},
                         files={"file": ("audio.mp3", audio, "audio/mpeg")}, timeout=60)
    text = str((resp.json() if resp.ok else {}).get("text") or "")
    return re.sub(r"[^\w\s]", "", text).strip().lower()


def _recaptcha_audio(cdp: str, key: str) -> tuple[bool, str]:
    try:
        frame = _Frame(cdp, "/bframe")
    except LookupError:
        return False, "no reCAPTCHA challenge frame for the audio route"
    try:
        if not frame.js("!!document.querySelector('#audio-source')"):
            if not frame.click("#recaptcha-audio-button"):
                return False, "no audio button"
            time.sleep(2.5)
        src = frame.js("(document.querySelector('#audio-source')||{}).src||''")
        if not src:
            blocked = frame.js("(document.querySelector('.rc-doscaptcha-header-text')||{}).textContent||''")
            return False, f"audio not offered{': ' + blocked if blocked else ''}"
        opener = urllib.request.build_opener()
        opener.addheaders = [("User-Agent", "Mozilla/5.0")]
        words = _transcribe(key, opener.open(src, timeout=20).read())
        if not words:
            return False, "the audio could not be transcribed"
        frame.js("document.querySelector('#audio-response').focus()")
        frame.call("Input.insertText", {"text": words})
        time.sleep(0.4)
        if frame.js("document.querySelector('#audio-response').value") != words:
            return False, "could not type the answer"
        for typ in ("rawKeyDown", "char", "keyUp"):
            frame.call("Input.dispatchKeyEvent", {"type": typ, "key": "Enter", "code": "Enter",
                                                  "windowsVirtualKeyCode": 13, **({"text": "\r"} if typ == "char" else {})})
        time.sleep(3)
        if frame.js("(document.querySelector('#audio-response')||{}).value") == words:
            frame.click("#recaptcha-verify-button")
            time.sleep(3)
        return True, f"answered the audio challenge ({len(words.split())} words)"
    finally:
        frame.close()


GEETEST_JS = (
    "(()=>{const q=s=>document.querySelector(s);const bg=q('.geetest_bg'),sl=q('.geetest_slice_bg'),bt=q('.geetest_btn');"
    "if(!bg||!sl||!bt)return null;const u=e=>(getComputedStyle(e).backgroundImage.match(/url\\(\"?([^\")]+)/)||[])[1];"
    "const r=e=>{const b=e.getBoundingClientRect();return [b.x,b.y,b.width,b.height]};"
    "if(!r(bg)[2])return null;return {bg:u(bg),slice:u(sl),bgr:r(bg),slr:r(sl),btr:r(bt)}})()"
)


def _gap_x(bg_png: bytes, slice_png: bytes, top: int) -> int:
    """Left x (bg pixels) where the piece's outline best matches the background's edges, on the piece's own row."""
    import io
    import numpy as np
    from PIL import Image
    bg = np.asarray(Image.open(io.BytesIO(bg_png)).convert("L"), dtype=np.float32)
    piece = np.asarray(Image.open(io.BytesIO(slice_png)).convert("RGBA"))
    alpha = piece[..., 3] > 128
    ys, xs = np.nonzero(alpha)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    mask = alpha[y0:y1, x0:x1]
    inner = mask.copy()
    inner[1:-1, 1:-1] = mask[1:-1, 1:-1] & mask[:-2, 1:-1] & mask[2:, 1:-1] & mask[1:-1, :-2] & mask[1:-1, 2:]
    edge = mask & ~inner
    gy, gx = np.gradient(bg)
    grad = np.hypot(gx, gy)
    h, w = mask.shape
    row = top + y0
    best, best_x = -1.0, 0
    for x in range(int(w * 0.6), bg.shape[1] - w):
        window = grad[row:row + h, x:x + w]
        if window.shape != mask.shape:
            continue
        score = window[edge].mean()
        if score > best:
            best, best_x = score, x
    return best_x - x0


def _geetest_slide(ws_url: str) -> str:
    import io
    from PIL import Image
    info = _js(ws_url, GEETEST_JS)
    if not info or not info.get("bg") or not info.get("slice"):
        return ""
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    bg_png = opener.open(info["bg"], timeout=15).read()
    slice_png = opener.open(info["slice"], timeout=15).read()
    scale = info["bgr"][2] / Image.open(io.BytesIO(bg_png)).size[0]
    top = round((info["slr"][1] - info["bgr"][1]) / scale)
    gap = _gap_x(bg_png, slice_png, top)
    dx = gap * scale - (info["slr"][0] - info["bgr"][0])
    bx, by, bw, bh = info["btr"]
    _drag(ws_url, bx + bw / 2, by + bh / 2, bx + bw / 2 + dx, by + bh / 2)
    return f"slid the GeeTest piece {dx:.0f}px"


GEETEST_CLICK_JS = (
    "(()=>{const q=s=>document.querySelector(s);const bg=q('.geetest_bg'),ok=q('.geetest_submit'),tips=q('.geetest_ques_tips');"
    "if(!bg||!ok||!tips||q('.geetest_slice_bg'))return null;const b=bg.getBoundingClientRect();if(!b.width)return null;"
    "const u=(getComputedStyle(bg).backgroundImage.match(/url\\(\"?([^\")]+)/)||[])[1];const o=ok.getBoundingClientRect();"
    "return {bg:u,bgr:[b.x,b.y,b.width,b.height],ok:[o.x+o.width/2,o.y+o.height/2],"
    "icons:[...tips.querySelectorAll('img')].map(i=>i.src),text:tips.textContent.trim()}})()"
)
CLICK_PROMPT_ICONS = (
    "Image 1 shows {n} small symbols, numbered 1 to {n} from left to right. Image 2 is a {w}x{h} px picture with "
    "drawings of these symbols on it, possibly rotated, recoloured or textured, among other shapes. For each symbol "
    "of image 1, find the same symbol in image 2. Answer JSON only: {{\"points\": [[x, y], ...]}} - the centre "
    "pixel in image 2 of symbol 1, then symbol 2, and so on."
)
CLICK_PROMPT_TEXT = (
    "This is a {w}x{h} px picture with characters drawn on it. Find these characters: {text}. Answer JSON only: "
    "{{\"points\": [[x, y], ...]}} - the centre pixel of each character in that order."
)


def _ask_points(key: str, images: list[bytes], prompt: str) -> list:
    import base64
    import re
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(i).decode()}}
               for i in images] + [{"type": "text", "text": prompt}]
    body = {"model": SOLVER_MODEL, "max_tokens": 4000, "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"}, "messages": [{"role": "user", "content": content}]}
    req = urllib.request.Request(SOLVER_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=90) as r:
        reply = json.load(r)
    text = "".join(b.get("text", "") for b in reply.get("content", []) if b.get("type") == "text")
    match = re.search(r"\{.*\}", text, re.S)
    points = (json.loads(match.group(0)) if match else {}).get("points") or []
    return [p for p in points if isinstance(p, list) and len(p) == 2]


def _geetest_click(ws_url: str, key: str) -> str:
    import io
    import random
    from PIL import Image
    info = _js(ws_url, GEETEST_CLICK_JS)
    if not info or not info.get("bg") or not (info.get("icons") or info.get("text")):
        return ""
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    bg = Image.open(io.BytesIO(opener.open(info["bg"], timeout=15).read())).convert("RGB")
    w, h = bg.size
    out = io.BytesIO()
    bg.save(out, "PNG")
    if info.get("icons"):
        icons = [Image.open(io.BytesIO(opener.open(u, timeout=15).read())).convert("RGBA") for u in info["icons"]]
        size = 96
        strip = Image.new("RGB", (size * len(icons) + 16 * (len(icons) + 1), size + 32), "white")
        for i, icon in enumerate(icons):
            icon = icon.resize((size, size))
            strip.paste(icon, (16 + i * (size + 16), 16), icon)
        sbuf = io.BytesIO()
        strip.save(sbuf, "PNG")
        images, n = [sbuf.getvalue(), out.getvalue()], len(icons)
        prompt = CLICK_PROMPT_ICONS.format(n=n, w=w, h=h)
    else:
        text = info["text"].replace("Select in this order", "").replace("请依次点击", "").strip()
        images, n = [out.getvalue()], len(text.replace(" ", ""))
        prompt = CLICK_PROMPT_TEXT.format(w=w, h=h, text=" ".join(text.replace(" ", "")))
    points = _ask_points(key, images, prompt)[:n]
    if len(points) < n:
        return f"found {len(points)} of {n} symbols"
    bx, by, bw, bh = info["bgr"]
    for x, y in points:
        _click(ws_url, bx + x * bw / w + random.uniform(-2, 2), by + y * bh / h + random.uniform(-2, 2))
        time.sleep(random.uniform(0.4, 0.9))
    _click(ws_url, *info["ok"])
    return f"clicked {n} symbol(s) in order"


def _solve(cdp: str, key: str, on_frame=None) -> tuple[bool, str]:
    import base64
    import io
    from PIL import Image
    history: list[str] = []
    picture_rounds = 0
    tried_audio = False
    pt = lambda p: isinstance(p, list) and len(p) == 2
    for step in range(SOLVER_STEPS):
        page = _page(cdp)
        ws_url = page["webSocketDebuggerUrl"]
        if step and not _js(ws_url, CAPTCHA_JS) and history and history[-1] != "waited":
            return True, f"passed after {step} step(s)"
        if (picked := _geetest_click(ws_url, key)):
            history.append(picked)
            time.sleep(3)
            continue
        if (slid := _geetest_slide(ws_url)):
            history.append(slid)
            time.sleep(3)
            continue
        css = _cdp_call(ws_url, "Page.getLayoutMetrics", {}).get("cssVisualViewport", {})
        jpeg = base64.b64decode(_cdp_call(ws_url, "Page.captureScreenshot", {"format": "jpeg", "quality": 70})["data"])
        w, h = Image.open(io.BytesIO(jpeg)).size
        sx, sy = css.get("clientWidth", w) / w, css.get("clientHeight", h) / h
        if on_frame:
            on_frame()
        seen = _ask_solver(key, jpeg, w, h, history)
        widget = seen.get("widget")
        if widget in ("none", "ticked") and not _js(ws_url, CAPTCHA_JS):
            return (True, f"passed after {step} step(s)") if step else (False, "no check is visible on the page")
        if widget == "start" and pt((seen.get("button") or {}).get("center")):
            _click(ws_url, seen["button"]["center"][0] * sx, seen["button"]["center"][1] * sy)
            history.append("opened the check")
        elif widget == "checkbox" and pt(seen.get("checkbox")):
            _click(ws_url, seen["checkbox"][0] * sx, seen["checkbox"][1] * sy)
            history.append("ticked the checkbox")
        elif widget in ("pictures", "audio") and (widget == "audio" or picture_rounds >= 3) and not tried_audio:
            tried_audio = True
            ok, detail = _recaptcha_audio(cdp, key)
            history.append(detail)
            if not ok and widget == "audio":
                return False, detail
        elif widget == "pictures":
            picture_rounds += 1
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
        elif widget == "slider" and pt(seen.get("handle")) and pt(seen.get("target")):
            hx, hy = seen["handle"]
            start_x = seen["piece"][0] if pt(seen.get("piece")) else hx
            dx = (seen["target"][0] - start_x) * sx
            _drag(ws_url, hx * sx, hy * sy, hx * sx + dx, hy * sy)
            history.append(f"dragged the knob by {dx:.0f}px")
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
    gone = not _js(page["webSocketDebuggerUrl"], CAPTCHA_JS)
    return gone, "passed" if gone else f"still there after {SOLVER_STEPS} steps"


def _captcha_solve(args: dict, kw: dict) -> str:
    from urllib.parse import urlparse
    from hermes_constants import hermes_home_key
    enabled, limit = _captcha_settings()
    if not enabled:
        return "Solving CAPTCHAs automatically is off for this bot. Call screen_ask_owner now."
    cdp = _cdp_url(kw.get("task_id"))
    if not cdp.startswith("ws://127.0.0.1:"):
        return "No open local browser page. Open the page with the CAPTCHA first."
    if (rejected := _rejection(cdp)):
        return rejected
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
