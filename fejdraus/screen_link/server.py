"""Public one-time links to a bot's current browser page, and nothing else of the host.

GET /s/<token>  spends a token the screen_ask_owner tool stored, sets a session cookie and redirects so the
                token leaves the address bar.
GET /s/view     the viewer page.
GET /s/ws       the page itself over the Chrome DevTools protocol: JPEG screencast frames out, a fixed set of
                pointer, wheel and key events in. No address bar, tabs, browser UI, desktop or file chooser
                exist on this path, so the person can act only inside the page.
POST /s/done    ends the session and hands the browser back to the bot.
The tool took the Bot Desktop lease for the viewer; this server releases it on done, on session end, when nobody
has watched the page for UNWATCHED_S, or when an unopened token expires.
"""
from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import itertools
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiohttp import WSMsgType, web

from bots.desktop import lease

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "tokens.json"
SESSION_S = 1800
UNWATCHED_S = 120
COOKIE = "sl"
ORIGIN = "https://junior-server.taildeb23e.ts.net:8443"
KEYS = {"Backspace": 8, "Tab": 9, "Enter": 13, "Escape": 27, "Delete": 46,
        "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40}
MOUSE = {"mousePressed", "mouseReleased", "mouseMoved", "mouseWheel"}
log = logging.getLogger("screen_link")
sessions: dict[str, dict] = {}


def _locked_store(mutate):
    with open(STORE.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(STORE.read_text())
        except (OSError, ValueError):
            data = {}
        result = mutate(data)
        tmp = STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.chmod(0o600)
        tmp.replace(STORE)
        return result


def _spend(token: str) -> dict | None:
    record = _locked_store(lambda d: d.pop(hashlib.sha256(token.encode()).hexdigest(), None))
    if not record:
        return None
    if record.get("exp", 0) < time.time():
        lease.release(record["viewer"], profile_key=record["home"])
        return None
    return record


def _session(request: web.Request) -> tuple[str, dict] | tuple[None, None]:
    sid = request.cookies.get(COOKIE, "")
    s = sessions.get(sid)
    if not s or s["exp"] < time.time():
        return None, None
    return sid, s


def _end(sid: str) -> None:
    s = sessions.pop(sid, None)
    if not s:
        return
    lease.release(s["viewer"], profile_key=s["home"])
    for ws in list(s["sockets"]):
        asyncio.ensure_future(ws.close())


def _page(title: str, body: str, status: int = 200) -> web.Response:
    html = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{title}</title><body style='font:16px system-ui;background:#111;color:#eee;padding:24px'>{body}")
    return web.Response(text=html, content_type="text/html", status=status, headers={"Cache-Control": "no-store"})


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


async def open_link(request: web.Request) -> web.Response:
    record = _spend(request.match_info["token"])
    if not record:
        return _page("Ссылка недействительна", "<h2>Ссылка недействительна</h2><p>Она уже открыта, устарела или неверна. "
                     "Попросите бота прислать новую.</p>", 410)
    sid = secrets.token_urlsafe(32)
    sessions[sid] = {**record, "exp": time.time() + SESSION_S, "sockets": set(),
                     "unwatched": time.time()}
    resp = web.HTTPSeeOther("/s/view")
    resp.set_cookie(COOKIE, sid, max_age=SESSION_S, path="/s/", secure=True, httponly=True, samesite="Lax")
    raise resp


async def view(request: web.Request) -> web.Response:
    _, s = _session(request)
    if not s:
        return _page("Сеанс закончился", "<h2>Сеанс закончился</h2><p>Попросите бота прислать новую ссылку.</p>", 403)
    html = (ROOT / "view.html").read_text().replace("{{REASON}}", _escape(s["reason"]))
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def _active_page(cdp: str) -> str:
    port = urlparse(cdp).port
    async with aiohttp.ClientSession() as http:
        async with http.get(f"http://127.0.0.1:{port}/json/list") as r:
            targets = await r.json(content_type=None)
    page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
    if not page:
        raise OSError("no open page")
    return page["webSocketDebuggerUrl"]


def _mouse(ev: dict) -> dict | None:
    if ev.get("type") not in MOUSE:
        return None
    out = {"type": ev["type"], "x": float(ev.get("x", 0)), "y": float(ev.get("y", 0)),
           "button": ev.get("button") if ev.get("button") in ("left", "none") else "none",
           "buttons": 1 if ev.get("button") == "left" and ev["type"] != "mouseReleased" else 0,
           "clickCount": min(int(ev.get("clickCount", 0) or 0), 2)}
    if ev["type"] == "mouseWheel":
        out.update(deltaX=0, deltaY=max(-2000.0, min(2000.0, float(ev.get("deltaY", 0)))))
    return out


async def page_ws(request: web.Request) -> web.WebSocketResponse:
    sid, s = _session(request)
    if not s or request.headers.get("Origin", "") != ORIGIN:
        raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=1 << 20, heartbeat=20)
    await ws.prepare(request)
    try:
        page_ws = await _active_page(s["cdp"])
    except (OSError, aiohttp.ClientError, ValueError):
        await ws.close(code=4001, message=b"page is gone")
        return ws
    s["sockets"].add(ws)
    ids = itertools.count(1)
    async with aiohttp.ClientSession() as http, http.ws_connect(page_ws, max_msg_size=0) as cdp:
        async def call(method: str, params: dict | None = None) -> None:
            await cdp.send_json({"id": next(ids), "method": method, "params": params or {}})

        await call("Page.enable")
        await call("Page.setInterceptFileChooserDialog", {"enabled": True})
        await call("Page.bringToFront")
        await call("Page.startScreencast", {"format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 1600})

        async def from_page() -> None:
            async for msg in cdp:
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                if data.get("method") == "Page.screencastFrame":
                    p = data["params"]
                    await call("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
                    m = p["metadata"]
                    await ws.send_bytes(json.dumps({"w": m["deviceWidth"], "h": m["deviceHeight"]}).encode()
                                        + b"\n" + base64.b64decode(p["data"]))
            await ws.close()

        pump = asyncio.ensure_future(from_page())
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT or len(msg.data) > 4096:
                    continue
                try:
                    ev = json.loads(msg.data)
                except ValueError:
                    continue
                kind = ev.get("t")
                if kind == "mouse" and (m := _mouse(ev)):
                    await call("Input.dispatchMouseEvent", m)
                elif kind == "text" and isinstance(ev.get("text"), str):
                    await call("Input.insertText", {"text": ev["text"][:500]})
                elif kind == "key" and ev.get("key") in KEYS:
                    code = KEYS[ev["key"]]
                    for typ in ("rawKeyDown", "keyUp"):
                        await call("Input.dispatchKeyEvent", {"type": typ, "key": ev["key"], "code": ev["key"],
                                                              "windowsVirtualKeyCode": code})
                    if ev["key"] == "Enter":
                        await call("Input.dispatchKeyEvent", {"type": "char", "text": "\r"})
        finally:
            pump.cancel()
            s["sockets"].discard(ws)
            s["unwatched"] = time.time()
    return ws


async def done(request: web.Request) -> web.Response:
    if request.headers.get("Origin", "") != ORIGIN:
        raise web.HTTPForbidden()
    _end(request.cookies.get(COOKIE, ""))
    resp = _page("Готово", "<h2>Страница возвращена боту</h2><p>Напишите ему «продолжай». Эту вкладку можно закрыть.</p>")
    resp.del_cookie(COOKIE, path="/s/")
    return resp


def _expired_tokens() -> list[dict]:
    now = time.time()

    def take(data: dict) -> list[dict]:
        gone = [k for k, v in data.items() if v.get("exp", 0) < now]
        return [data.pop(k) for k in gone]
    return _locked_store(take)


async def reaper(_app: web.Application) -> None:
    while True:
        await asyncio.sleep(15)
        now = time.time()
        for sid in [k for k, v in sessions.items()
                    if v["exp"] < now or not v["sockets"] and now - v["unwatched"] > UNWATCHED_S]:
            _end(sid)
        for record in _expired_tokens():
            lease.release(record["viewer"], profile_key=record["home"])


def _release_orphans() -> None:
    pending = {r["viewer"] for r in _locked_store(lambda d: list(d.values()))}
    for home in [Path("/home/dietpi/.hermes"), *Path("/home/dietpi/.hermes/profiles").iterdir()]:
        held = lease.get(str(home))
        if held.holder == lease.HUMAN and (held.viewer_id or "").startswith("screen-link:") and held.viewer_id not in pending:
            lease.release(held.viewer_id, profile_key=str(home))
            log.info("released an orphaned screen-link lease of %s", home.name)


async def start_reaper(app: web.Application) -> None:
    _release_orphans()
    app["reaper"] = asyncio.ensure_future(reaper(app))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = web.Application()
    app.router.add_get("/s/view", view)
    app.router.add_get("/s/ws", page_ws)
    app.router.add_post("/s/done", done)
    app.router.add_get("/s/{token}", open_link)
    app.on_startup.append(start_reaper)
    web.run_app(app, host="127.0.0.1", port=9131, access_log=None)


if __name__ == "__main__":
    main()
