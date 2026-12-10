"""mailbridge: mail, calendars and contacts for one owner, run as its own Linux user.

Accounts are described in ``accounts.json`` (no secrets); passwords and OAuth tokens live in
``secrets.json`` (0600) under this user's home, which the bot's user cannot read. The bot reaches
the service only through a Unix socket and gets data back, never credentials. Sign-in happens on a
one-time web page (password form, or Google/Microsoft OAuth with Thunderbird's public clients),
served on 127.0.0.1 and published by Tailscale Funnel under ``/m``.
"""
from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import html
import imaplib
import json
import logging
import os
import re
import secrets as pysecrets
import select
import smtplib
import socket
import socketserver
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

HOME = Path(os.environ.get("MAILBRIDGE_HOME", Path.home()))
ACCOUNTS = HOME / "accounts.json"
SECRETS = HOME / "secrets.json"
STATE = HOME / "state.json"
SOCKET = Path(os.environ.get("MAILBRIDGE_SOCKET", "/run/mailbridge/mailbridge.sock"))
WEB_PORT = int(os.environ.get("MAILBRIDGE_WEB_PORT", "9132"))
TZ = ZoneInfo(os.environ.get("MAILBRIDGE_TZ", "Europe/Kyiv"))
LINK_TTL_S = 900
POLL_S = 60
PENDING_TTL_S = 7 * 86400
REDIRECT = "http://127.0.0.1:8597/"

OAUTH = {
    "google": {
        "client_id": "406964657835-aq8lmia8j95dhl1a2bvharmfk3t1hgqj.apps.googleusercontent.com",
        "client_secret": "kSmqreRr0qwBWJgbf5Y-PjSU",
        "auth": "https://accounts.google.com/o/oauth2/auth",
        "token": "https://www.googleapis.com/oauth2/v3/token",
        "scope": "https://mail.google.com/ https://www.googleapis.com/auth/calendar "
                 "https://www.googleapis.com/auth/carddav",
        "extra": {"access_type": "offline", "prompt": "consent"},
        "label": "Google",
    },
    "microsoft": {
        "client_id": "9e5f94bc-e8a4-4e73-b8be-63364c29d753",
        "client_secret": None,
        "auth": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "scope": "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send "
                 "offline_access",
        "extra": {"prompt": "select_account"},
        "label": "Microsoft",
    },
}

CODE_HINT = re.compile(r"code|код|kod|verif|верифік|верифик|підтвердж|подтвержд|one-time|otp|\bpin\b|"
                       r"security|безпек|безопас|пароль|password|login|вход|вхід", re.I)
CODE_RE = re.compile(r"(?<![\w./:-])(?:G-)?(\d{4,8})(?!\w)(?![.,/:-]\w)")
BULK_FROM = re.compile(r"no-?reply|do-?not-?reply|mailer-daemon|notifications?@|newsletter|news@|marketing", re.I)

log = logging.getLogger("mailbridge")
_lock = threading.RLock()
_links: dict[str, dict] = {}
_watchers: list[socket.socket] = []


class BridgeError(Exception):
    pass


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _config() -> dict:
    return _read_json(ACCOUNTS, {"accounts": []})


def _account(account_id: str) -> dict:
    for acc in _config().get("accounts", []):
        if acc["id"] == account_id:
            return acc
    ids = ", ".join(a["id"] for a in _config().get("accounts", []))
    raise BridgeError(f"unknown account {account_id!r}; accounts: {ids}")


def _secret(account_id: str) -> dict:
    with _lock:
        return _read_json(SECRETS, {}).get(account_id) or {}


def _save_secret(account_id: str, value: dict | None) -> None:
    with _lock:
        data = _read_json(SECRETS, {})
        if value is None:
            data.pop(account_id, None)
        else:
            data[account_id] = value
        _write_json(SECRETS, data)


def _state() -> dict:
    return _read_json(STATE, {})


def _update_state(fn) -> None:
    with _lock:
        data = _state()
        fn(data)
        _write_json(STATE, data)


def _connected(acc: dict) -> bool:
    sec = _secret(acc["id"])
    return bool(sec.get("password") or sec.get("refresh_token"))


def _http(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None,
          timeout: int = 30) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def _oauth_post(provider: str, fields: dict) -> dict:
    conf = OAUTH[provider]
    body = {"client_id": conf["client_id"], **fields}
    if conf["client_secret"]:
        body["client_secret"] = conf["client_secret"]
    status, raw, _ = _http(conf["token"], urllib.parse.urlencode(body).encode(),
                           {"Content-Type": "application/x-www-form-urlencoded"})
    data = json.loads(raw or b"{}")
    if status != 200 or "access_token" not in data:
        raise BridgeError(f"{conf['label']} token endpoint: {data.get('error_description') or data.get('error') or status}")
    return data


def _access_token(acc: dict) -> str:
    with _lock:
        sec = _secret(acc["id"])
        if not sec.get("refresh_token"):
            raise BridgeError(f"account {acc['id']} is not connected")
        if sec.get("access_token") and sec.get("expires", 0) > time.time() + 60:
            return sec["access_token"]
        data = _oauth_post(acc["auth"], {"grant_type": "refresh_token", "refresh_token": sec["refresh_token"]})
        sec.update(access_token=data["access_token"], expires=time.time() + int(data.get("expires_in", 3600)))
        if data.get("refresh_token"):
            sec["refresh_token"] = data["refresh_token"]
        _save_secret(acc["id"], sec)
        return sec["access_token"]


def _xoauth2(acc: dict) -> bytes:
    return f"user={acc['email']}\x01auth=Bearer {_access_token(acc)}\x01\x01".encode()


def _imap(acc: dict) -> imaplib.IMAP4_SSL:
    if not _connected(acc):
        raise BridgeError(f"account {acc['id']} is not connected; call mail_connect to send the owner a sign-in link")
    conf = acc["imap"]
    conn = imaplib.IMAP4_SSL(conf["host"], conf.get("port", 993), ssl_context=ssl.create_default_context(),
                             timeout=30)
    try:
        if acc["auth"] == "password":
            conn.login(acc.get("login") or acc["email"], _secret(acc["id"])["password"])
        else:
            conn.authenticate("XOAUTH2", lambda _c: _xoauth2(acc))
    except imaplib.IMAP4.error as exc:
        conn.shutdown()
        raise BridgeError(f"IMAP sign-in failed for {acc['id']}: {exc}") from None
    conn.mb_acc = acc
    return conn


def _smtp_send(acc: dict, msg: EmailMessage) -> None:
    conf = acc["smtp"]
    ctx = ssl.create_default_context()
    if conf.get("security") == "ssl":
        server = smtplib.SMTP_SSL(conf["host"], conf.get("port", 465), context=ctx, timeout=60)
    else:
        server = smtplib.SMTP(conf["host"], conf.get("port", 587), timeout=60)
        server.starttls(context=ctx)
    with server:
        if acc["auth"] == "password":
            server.login(acc.get("login") or acc["email"], _secret(acc["id"])["password"])
        else:
            token = _xoauth2(acc)
            server.ehlo()
            server.auth("XOAUTH2", lambda _c=None: token.decode(), initial_response_ok=True)
        server.send_message(msg)


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _decode_utf7(name: str) -> str:
    def repl(m):
        chunk = m.group(1)
        if not chunk:
            return "&"
        b = chunk.replace(",", "/")
        b += "=" * (-len(b) % 4)
        return base64.b64decode(b).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", repl, name)


def _encode_utf7(name: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            raw = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()
    for ch in name:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def _folders(conn) -> list[dict]:
    typ, data = conn.list()
    result = []
    for line in data or []:
        if not line:
            continue
        text = line.decode() if isinstance(line, bytes) else line
        m = re.match(r'\((?P<flags>[^)]*)\) (?:"(?P<d>[^"]*)"|NIL) (?P<name>.+)$', text)
        if not m:
            continue
        name = m.group("name").strip()
        if name.startswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        result.append({"name": _decode_utf7(name), "flags": m.group("flags").split()})
    return result


def _special(conn, flag: str, names: tuple[str, ...]) -> str | None:
    folders = _folders(conn)
    for f in folders:
        if flag in f["flags"]:
            return f["name"]
    lowered = {f["name"].lower(): f["name"] for f in folders}
    for n in names:
        for key, real in lowered.items():
            if key == n or key.endswith("/" + n) or key.endswith("." + n):
                return real
    return None


FOLDER_MODES = ("watch", "read", "hidden")


def _gmail(acc: dict) -> bool:
    return "gmail" in acc["imap"]["host"]


def _norm(name: str) -> str:
    return "INBOX" if name.upper() in ("INBOX", "\\INBOX") else name


def _policy(acc_id: str) -> dict:
    return _state().get("folders", {}).get(acc_id, {})


def _under(name: str, parent: str) -> bool:
    name, parent = _norm(name), _norm(parent)
    return name == parent or name.startswith(parent + "/") or name.startswith(parent + ".")


def _mode(acc_id: str, folder: str) -> str:
    folder = _norm(folder)
    policy = _policy(acc_id)
    best = None
    for name, mode in policy.items():
        if _under(folder, name) and (best is None or len(name) > len(best)):
            best = name
    if best is not None and policy[best] == "hidden":
        return "hidden"
    if any(m == "hidden" and _under(folder, n) for n, m in policy.items()):
        return "hidden"
    if best is not None:
        return policy[best]
    return "watch" if folder == "INBOX" else "read"


def _hidden(acc_id: str, folder: str) -> bool:
    return _mode(acc_id, folder) == "hidden"


def _watched(acc_id: str) -> list[str]:
    folders = [n for n, m in _policy(acc_id).items() if m == "watch"]
    if _mode(acc_id, "INBOX") == "watch" and "INBOX" not in folders:
        folders.insert(0, "INBOX")
    return folders


def _labels(conn, uids: list[str]) -> dict[str, list[str]]:
    if not uids:
        return {}
    typ, data = conn.uid("FETCH", ",".join(uids), "(X-GM-LABELS)")
    out = {}
    for item in data or []:
        raw = item if isinstance(item, bytes) else item[0]
        text = raw.decode(errors="replace")
        uid = re.search(r"UID (\d+)", text)
        m = re.search(r'X-GM-LABELS \(((?:[^()"]|"(?:[^"\\]|\\.)*")*)\)', text)
        if not uid:
            continue
        labels = []
        for quoted, bare in re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', m.group(1) if m else ""):
            label = quoted.replace('\\"', '"').replace("\\\\", "\\") if quoted else bare
            labels.append(_norm(_decode_utf7(label)))
        out[uid.group(1)] = labels
    return out


def _drop_hidden(conn, uids: list[str]) -> list[str]:
    acc = getattr(conn, "mb_acc", None)
    if not acc or not _gmail(acc) or not uids or not any(m == "hidden" for m in _policy(acc["id"]).values()):
        return uids
    labels = _labels(conn, uids)
    return [u for u in uids if not any(_hidden(acc["id"], lb) for lb in labels.get(u, []))]


def _select(conn, folder: str, readonly: bool = True) -> None:
    acc = getattr(conn, "mb_acc", None)
    if acc and _hidden(acc["id"], folder):
        raise BridgeError(f"folder {folder!r} is not available")
    typ, data = conn.select(_quote(_encode_utf7(folder)), readonly=readonly)
    if typ != "OK":
        raise BridgeError(f"no folder {folder!r}: {data[0].decode(errors='replace') if data else ''}")


def _hdr(value) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").strip()


def _has_code(msg) -> bool:
    return bool(CODE_HINT.search(_hdr(msg.get("Subject")) + " " + _body_text(msg)[:4000]))


def _mask(text: str) -> str:
    return CODE_RE.sub("[code hidden: mail_get_code]", text)


def _summary(uid: str, msg, flags: str) -> dict:
    code = _has_code(msg)
    subject = _hdr(msg.get("Subject"))
    return {
        "uid": uid,
        "from": _hdr(msg.get("From")),
        "to": _hdr(msg.get("To")),
        "subject": _mask(subject) if code else subject,
        "date": _hdr(msg.get("Date")),
        "unread": "\\Seen" not in flags,
        "flagged": "\\Flagged" in flags,
        "attachments": [p.get_filename() for p in msg.walk() if p.get_filename()],
        "may_contain_code": code,
        "is_reply": bool(msg.get("In-Reply-To") or msg.get("References")),
    }


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t\xa0]+", " ", raw)
    return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


def _body_text(msg) -> str:
    plain, rich = None, None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and rich is None:
            rich = content
    if plain and plain.strip():
        return plain.strip()
    return _html_to_text(rich or "")


def _fetch(conn, uids: list[str], full: bool) -> list[tuple[str, object, str]]:
    uids = _drop_hidden(conn, uids)
    if not uids:
        return []
    what = "(UID FLAGS BODY.PEEK[])" if full else "(UID FLAGS BODY.PEEK[]<0.40000>)"
    typ, data = conn.uid("FETCH", ",".join(uids), what)
    out = []
    pending_flags = {}
    last_uid = None
    for item in data or []:
        if isinstance(item, bytes):
            m = re.search(rb"UID (\d+)", item)
            f = re.search(rb"FLAGS \(([^)]*)\)", item)
            target = m.group(1).decode() if m else last_uid
            if f and target:
                pending_flags[target] = f.group(1).decode()
            continue
        last_uid = (re.search(r"UID (\d+)", item[0].decode(errors="replace")) or [None, None])[1]
        meta = item[0].decode(errors="replace")
        uid = re.search(r"UID (\d+)", meta)
        if not uid:
            continue
        flags = re.search(r"FLAGS \(([^)]*)\)", meta)
        msg = email.message_from_bytes(item[1], policy=email.policy.default)
        out.append((uid.group(1), msg, flags.group(1) if flags else None))
    out = [(u, m, f if f is not None else pending_flags.get(u, "")) for u, m, f in out]
    out.sort(key=lambda t: int(t[0]), reverse=True)
    return out


def _search_uids(conn, criteria: list[str], limit: int) -> list[str]:
    typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria) if any(not c.isascii() for c in criteria) \
        else conn.uid("SEARCH", *criteria)
    if typ != "OK":
        raise BridgeError(f"search failed: {data}")
    uids = (data[0] or b"").decode().split()
    return uids[-limit:][::-1]


def _imap_date(value: str) -> str:
    d = date.fromisoformat(value[:10])
    return d.strftime("%d-%b-%Y")


def _imap_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def op_accounts(_req) -> list[dict]:
    out = []
    for acc in _config().get("accounts", []):
        out.append({
            "id": acc["id"], "email": acc["email"], "sign_in": acc["auth"], "connected": _connected(acc),
            "new_mail_notice": _notify(acc["id"]),
            "calendars": [{k: c[k] for k in ("name", "mode", "lead_min", "edit", "read_only")} for c in _calendars(acc)],
            "hidden_calendars": len(_calendars(acc, include_hidden=True)) - len(_calendars(acc)),
            "address_books": [b["name"] for b in acc.get("addressbooks", [])],
        })
    return out


def op_folders(req) -> dict:
    acc = _account(req["account"])
    conn = _imap(acc)
    try:
        folders = _folders(conn)
    finally:
        conn.logout()
    visible = [{"name": f["name"], "mode": _mode(acc["id"], f["name"])} for f in folders
               if "\\Noselect" not in f["flags"] and not _hidden(acc["id"], f["name"])]
    return {"folders": visible, "hidden_count": len(folders) - len(visible)}


def _apply_folder_mode(acc_id: str, folder: str, mode: str) -> None:
    def put(st):
        st.setdefault("folders", {}).setdefault(acc_id, {})[_norm(folder)] = mode
    _update_state(put)


def op_folder_mode(req) -> dict:
    acc = _account(req["account"])
    folder, mode = _norm(req["folder"]), req["mode"]
    if mode not in FOLDER_MODES:
        raise BridgeError("mode must be watch, read or hidden")
    conn = _imap(acc)
    try:
        names = [_norm(f["name"]) for f in _folders(conn)]
    finally:
        conn.logout()
    if folder not in names:
        raise BridgeError(f"no folder {folder!r} in {acc['id']}")
    if _hidden(acc["id"], folder) and mode != "hidden":
        return {"pending": _new_pending("folder_mode", {"account": acc["id"], "folder": folder, "mode": mode})}
    _apply_folder_mode(acc["id"], folder, mode)
    return {"account": acc["id"], "folder": folder, "mode": mode}


def _do_folder_mode(payload: dict) -> str:
    _apply_folder_mode(payload["account"], payload["folder"], payload["mode"])
    return "applied"


def op_list(req) -> list[dict]:
    req = dict(req)
    req.setdefault("unread_only", False)
    return op_search(req)


def op_search(req) -> list[dict]:
    acc = _account(req["account"])
    limit = max(1, min(int(req.get("limit") or 20), 50))
    crit: list[str] = []
    for key, word in (("from", "FROM"), ("to", "TO"), ("subject", "SUBJECT"), ("text", "TEXT")):
        if req.get(key):
            crit += [word, _imap_str(req[key])]
    if req.get("since"):
        crit += ["SINCE", _imap_date(req["since"])]
    if req.get("before"):
        crit += ["BEFORE", _imap_date(req["before"])]
    if req.get("unread_only"):
        crit.append("UNSEEN")
    conn = _imap(acc)
    try:
        _select(conn, req.get("folder") or "INBOX")
        uids = _search_uids(conn, crit or ["ALL"], limit)
        return [_summary(u, m, f) for u, m, f in _fetch(conn, uids, full=False)]
    finally:
        conn.logout()


def _get_message(acc: dict, folder: str, uid: str):
    conn = _imap(acc)
    try:
        _select(conn, folder)
        got = _fetch(conn, [str(int(uid))], full=True)
        if not got:
            raise BridgeError(f"no message uid {uid} in {folder}")
        return got[0]
    finally:
        conn.logout()


def op_read(req) -> dict:
    acc = _account(req["account"])
    uid, msg, flags = _get_message(acc, req.get("folder") or "INBOX", req["uid"])
    info = _summary(uid, msg, flags)
    body = _body_text(msg)
    if info["may_contain_code"]:
        body = _mask(body)
    max_chars = int(req.get("max_chars") or 20000)
    info.update(cc=_hdr(msg.get("Cc")), message_id=_hdr(msg.get("Message-ID")),
                in_reply_to=_hdr(msg.get("In-Reply-To")),
                body=body[:max_chars], truncated=len(body) > max_chars)
    return info


QUOTE_START = re.compile(r"^(>|-{2,}\s*(original message|исходное сообщение|пересылаемое сообщение)|on .{4,120} wrote:\s*$|"
                         r".{4,120}(пишет|писал\(а\)|написал|написав\(ла\)|написала):\s*$|from: .+@)", re.I)
MSGID_RE = re.compile(r"<[^<>\s]+>")


def _strip_quotes(text: str) -> str:
    out = []
    for line in text.splitlines():
        if QUOTE_START.match(line.strip()):
            break
        out.append(line)
    return "\n".join(out).strip() or text.strip()


def _thread_ids(msg) -> list[str]:
    ids = []
    for h in ("References", "In-Reply-To", "Message-ID"):
        ids += MSGID_RE.findall(_hdr(msg.get(h)))
    return list(dict.fromkeys(ids))[-10:]


def op_thread(req) -> dict:
    acc = _account(req["account"])
    folder = req.get("folder") or "INBOX"
    limit = max(2, min(int(req.get("limit") or 15), 30))
    conn = _imap(acc)
    found: dict[str, object] = {}
    try:
        _select(conn, folder)
        if req.get("uid"):
            got = _fetch(conn, [str(int(req["uid"]))], full=True)
        else:
            mid = req.get("message_id") or ""
            typ, data = conn.uid("SEARCH", "HEADER", "Message-ID", _imap_str(mid))
            got = _fetch(conn, (data[0] or b"").decode().split()[-1:], full=True) if typ == "OK" else []
        if not got:
            raise BridgeError("message not found; pass uid from mail_list/mail_search or the Message-ID")
        base = got[0][1]
        if "gmail" in acc["imap"]["host"]:
            typ, data = conn.uid("FETCH", got[0][0], "(X-GM-THRID)")
            thrid = re.search(rb"X-GM-THRID (\d+)", b" ".join(d if isinstance(d, bytes) else d[0] for d in data if d))
            allmail = _special(conn, "\\All", ("[gmail]/all mail", "[gmail]/вся почта"))
            if thrid and allmail:
                _select(conn, allmail)
                typ, data = conn.uid("SEARCH", "X-GM-THRID", thrid.group(1).decode())
                uids = (data[0] or b"").decode().split()[-limit:]
                for _u, m, _f in _fetch(conn, uids, full=True):
                    found[_hdr(m.get("Message-ID")) or _u] = m
        if not found:
            ids = _thread_ids(base)
            folders = [folder, "INBOX", _special(conn, "\\Sent", ("sent", "sent items", "sent messages",
                                                                     "отправленные", "надіслані"))]
            for f in dict.fromkeys(x for x in folders if x and not _hidden(acc["id"], x)):
                _select(conn, f)
                uids: set[str] = set()
                for mid in ids:
                    for header in ("Message-ID", "In-Reply-To", "References"):
                        typ, data = conn.uid("SEARCH", "HEADER", header, _imap_str(mid))
                        if typ == "OK":
                            uids.update((data[0] or b"").decode().split())
                for _u, m, _f in _fetch(conn, sorted(uids, key=int)[-limit:], full=True):
                    found[_hdr(m.get("Message-ID")) or f"{f}:{_u}"] = m
    finally:
        conn.logout()

    def when(m):
        try:
            return parsedate_to_datetime(_hdr(m.get("Date"))).timestamp()
        except Exception:
            return 0
    msgs = sorted(found.values(), key=when)[-limit:]
    out = []
    for m in msgs:
        body = _strip_quotes(_body_text(m))
        if _has_code(m):
            body = _mask(body)
        out.append({"date": _hdr(m.get("Date")), "from": _hdr(m.get("From")), "to": _hdr(m.get("To")),
                    "subject": _hdr(m.get("Subject")), "message_id": _hdr(m.get("Message-ID")),
                    "mine": acc["email"].lower() in _hdr(m.get("From")).lower(), "body": body[:2000]})
    return {"messages": out, "count": len(out)}


def op_code(req) -> dict:
    acc = _account(req["account"])
    uid, msg, _flags = _get_message(acc, req.get("folder") or "INBOX", req["uid"])
    text = _hdr(msg.get("Subject")) + "\n" + _body_text(msg)
    codes = list(dict.fromkeys(m.group(0) for m in CODE_RE.finditer(text)))
    return {"from": _hdr(msg.get("From")), "subject": _hdr(msg.get("Subject")), "codes": codes[:5]}


def op_mark(req) -> str:
    acc = _account(req["account"])
    action = {"read": ("+FLAGS", "\\Seen"), "unread": ("-FLAGS", "\\Seen"),
              "flag": ("+FLAGS", "\\Flagged"), "unflag": ("-FLAGS", "\\Flagged")}.get(req["action"])
    if not action:
        raise BridgeError("action must be read, unread, flag or unflag")
    uids = [str(int(u)) for u in req["uids"]]
    conn = _imap(acc)
    try:
        _select(conn, req.get("folder") or "INBOX", readonly=False)
        conn.uid("STORE", ",".join(uids), action[0], f"({action[1]})")
        return f"{len(uids)} message(s) marked {req['action']}"
    finally:
        conn.logout()


def _build_message(acc: dict, req: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((acc.get("name") or "", acc["email"]))
    msg["To"] = ", ".join(req.get("to") or [])
    if req.get("cc"):
        msg["Cc"] = ", ".join(req["cc"])
    msg["Subject"] = req.get("subject") or ""
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=acc["email"].split("@")[1])
    if req.get("in_reply_to"):
        msg["In-Reply-To"] = req["in_reply_to"]
        msg["References"] = ((req.get("references") or "") + " " + req["in_reply_to"]).strip()
    msg.set_content(req.get("body") or "")
    return msg


def _append(conn, folder: str, msg: EmailMessage, flags: str) -> None:
    conn.append(_quote(_encode_utf7(folder)), flags, imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(policy=email.policy.SMTP))


def op_draft(req) -> dict:
    acc = _account(req["account"])
    if not req.get("to"):
        raise BridgeError("a draft needs at least one recipient in 'to'")
    reply_info = {}
    if req.get("reply_to_uid"):
        _uid, orig, _f = _get_message(acc, req.get("folder") or "INBOX", req["reply_to_uid"])
        reply_info = {"in_reply_to": _hdr(orig.get("Message-ID")), "references": _hdr(orig.get("References"))}
    data = {**req, **reply_info}
    msg = _build_message(acc, data)
    drafts = None
    conn = _imap(acc)
    try:
        drafts = _special(conn, "\\Drafts", ("drafts", "черновики", "чернетки", "[gmail]/drafts", "draft"))
        if drafts:
            _append(conn, drafts, msg, "(\\Draft \\Seen)")
    finally:
        conn.logout()
    pending = _new_pending("send", {"account": acc["id"], "draft": {k: data.get(k) for k in (
        "to", "cc", "subject", "body", "in_reply_to", "references")}, "message_id": msg["Message-ID"],
        "drafts_folder": drafts})
    return {"pending": pending, "drafts_folder": drafts, "from": acc["email"]}


def _delete_by_message_id(conn, folder: str, message_id: str) -> None:
    _select(conn, folder, readonly=False)
    typ, data = conn.uid("SEARCH", "HEADER", "Message-ID", _imap_str(message_id))
    uids = (data[0] or b"").decode().split() if typ == "OK" else []
    if uids:
        conn.uid("STORE", ",".join(uids), "+FLAGS", "(\\Deleted)")
        conn.expunge()


def _do_send(payload: dict) -> str:
    acc = _account(payload["account"])
    msg = _build_message(acc, payload["draft"])
    del msg["Message-ID"]
    msg["Message-ID"] = payload["message_id"]
    _smtp_send(acc, msg)
    conn = _imap(acc)
    try:
        if payload.get("drafts_folder"):
            _delete_by_message_id(conn, payload["drafts_folder"], payload["message_id"])
        if acc.get("save_sent"):
            sent = _special(conn, "\\Sent", ("sent", "sent items", "sent messages", "отправленные", "надіслані"))
            if sent:
                _append(conn, sent, msg, "(\\Seen)")
    finally:
        conn.logout()
    return "sent"


def _do_drop_draft(payload: dict) -> str:
    acc = _account(payload["account"])
    if payload.get("drafts_folder"):
        conn = _imap(acc)
        try:
            _delete_by_message_id(conn, payload["drafts_folder"], payload["message_id"])
        finally:
            conn.logout()
    return "draft deleted"


def _dav_auth(acc: dict, url: str) -> dict:
    if acc["auth"] == "password":
        sec = _secret(acc["id"])
        if not sec.get("password"):
            raise BridgeError(f"account {acc['id']} is not connected")
        user = acc.get("dav_login") or acc.get("login") or acc["email"]
        token = base64.b64encode(f"{user}:{sec['password']}".encode()).decode()
        return {"Authorization": f"Basic {token}"}
    return {"Authorization": f"Bearer {_access_token(acc)}"}


def _dav(acc: dict, url: str, method: str, body: str | None = None, depth: str | None = "1",
         ctype: str = "application/xml; charset=utf-8", extra: dict | None = None) -> tuple[int, bytes, dict]:
    headers = {**_dav_auth(acc, url), "Content-Type": ctype, **(extra or {})}
    if depth is not None:
        headers["Depth"] = depth
    status, raw, hdrs = _http(url, body.encode() if body is not None else None, headers, method, timeout=60)
    if status in (401, 403):
        raise BridgeError(f"{acc['id']}: server refused access to {url} ({status})")
    return status, raw, hdrs


NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "a": "urn:ietf:params:xml:ns:carddav"}


def _multistatus(raw: bytes, prop: str) -> list[tuple[str, str]]:
    out = []
    root = ET.fromstring(raw)
    for resp in root.findall("d:response", NS):
        href = resp.findtext("d:href", default="", namespaces=NS)
        data = resp.find(f".//{prop}", NS)
        if data is not None and data.text:
            out.append((href, data.text))
    return out


CAL_MODES = ("remind", "read", "hidden")
DISCOVERY_TTL_S = 86400
ALLDAY_REMIND_HOUR = 9


def _cal_key(url: str) -> str:
    return urllib.parse.unquote(url).rstrip("/")


def _propfind(acc: dict, url: str, props: str, depth: str) -> ET.Element | None:
    body = (f'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" '
            f'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>{props}</d:prop></d:propfind>')
    status, raw, _ = _dav(acc, url, "PROPFIND", body, depth=depth)
    if status != 207:
        log.warning("PROPFIND %s returned %s", url, status)
        return None
    return ET.fromstring(raw)


def _discover(acc: dict) -> list[dict] | None:
    root_url = acc.get("caldav_discovery")
    if not root_url:
        return None
    tree = _propfind(acc, root_url, "<d:current-user-principal/><c:calendar-home-set/>", "0")
    if tree is None:
        return None
    home = tree.findtext(".//c:calendar-home-set/d:href", namespaces=NS)
    if not home:
        principal = tree.findtext(".//d:current-user-principal/d:href", namespaces=NS)
        if principal:
            ptree = _propfind(acc, urllib.parse.urljoin(root_url, principal), "<c:calendar-home-set/>", "0")
            home = ptree.findtext(".//c:calendar-home-set/d:href", namespaces=NS) if ptree is not None else None
    home_url = urllib.parse.urljoin(root_url, home) if home else root_url
    tree = _propfind(acc, home_url, "<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/>"
                                    "<d:current-user-privilege-set/>", "1")
    if tree is None:
        return None
    found = []
    for resp in tree.findall("d:response", NS):
        if resp.find(".//d:resourcetype/c:calendar", NS) is None:
            continue
        comps = [c.get("name") for c in resp.findall(".//c:supported-calendar-component-set/c:comp", NS)]
        if comps and "VEVENT" not in comps:
            continue
        href = resp.findtext("d:href", default="", namespaces=NS)
        url = urllib.parse.urljoin(home_url, href)
        name = (resp.findtext(".//d:displayname", default="", namespaces=NS) or "").strip() or \
            urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1])
        privs = resp.find(".//d:current-user-privilege-set", NS)
        read_only = privs is not None and not any(
            privs.find(f".//d:privilege/d:{p}", NS) is not None for p in ("write", "write-content", "all"))
        found.append({"name": name, "url": url, "read_only": read_only})
    return found


def _refresh_calendars(acc: dict, force: bool = False) -> None:
    known = _state().get("discovered", {}).get(acc["id"])
    if not force and known and known.get("at", 0) > time.time() - DISCOVERY_TTL_S:
        return
    try:
        found = _discover(acc)
    except Exception as exc:
        log.warning("calendar discovery %s: %s", acc["id"], exc)
        found = None
    if found is not None:
        _update_state(lambda st: st.setdefault("discovered", {}).__setitem__(acc["id"], {"at": time.time(),
                                                                                         "calendars": found}))


def _calendars(acc: dict, include_hidden: bool = False) -> list[dict]:
    cals, seen, names = [], set(), set()
    configured = [dict(c, read_only=not c.get("writable", True), configured=True) for c in acc.get("calendars", [])]
    discovered = (_state().get("discovered", {}).get(acc["id"]) or {}).get("calendars", [])
    settings = _state().get("calendars", {}).get(acc["id"], {})
    for cal in configured + [dict(c, configured=False) for c in discovered]:
        key = _cal_key(cal["url"])
        if key in seen:
            continue
        seen.add(key)
        name = cal["name"]
        n = 2
        while name.casefold() in names:
            name, n = f"{cal['name']} ({n})", n + 1
        names.add(name.casefold())
        default_mode = ("remind" if cal.get("remind", True) else "read") if cal["configured"] else "read"
        conf = settings.get(key, {})
        cals.append({"name": name, "url": cal["url"], "key": key, "read_only": cal["read_only"],
                     "mode": conf.get("mode", default_mode), "lead_min": int(conf.get("lead_min", 15)),
                     "edit": bool(conf.get("edit", not cal["read_only"])) and not cal["read_only"]})
    return [c for c in cals if include_hidden or c["mode"] != "hidden"]


def _calendar(acc: dict, name: str, include_hidden: bool = False) -> dict:
    cals = _calendars(acc, include_hidden)
    for cal in cals:
        if cal["name"].casefold() == name.casefold():
            return cal
    raise BridgeError(f"no calendar {name!r} in {acc['id']}; calendars: {', '.join(c['name'] for c in cals)}")


def _apply_calendar(acc_id: str, key: str, changes: dict) -> None:
    def put(st):
        st.setdefault("calendars", {}).setdefault(acc_id, {}).setdefault(key, {}).update(changes)
    _update_state(put)


def op_calendar_mode(req) -> dict:
    acc = _account(req["account"])
    if _connected(acc):
        _refresh_calendars(acc)
    cal = _calendar(acc, req["calendar"], include_hidden=True)
    changes = {}
    if req.get("mode"):
        if req["mode"] not in CAL_MODES:
            raise BridgeError("mode must be remind, read or hidden")
        changes["mode"] = req["mode"]
    if req.get("lead_min") is not None:
        lead = int(req["lead_min"])
        if not 1 <= lead <= 20160:
            raise BridgeError("lead_min must be between 1 and 20160 (14 days)")
        changes["lead_min"] = lead
    if req.get("edit") is not None:
        if req["edit"] and cal["read_only"]:
            raise BridgeError(f"calendar {cal['name']} is read-only on the server")
        changes["edit"] = bool(req["edit"])
    if not changes:
        return {k: cal[k] for k in ("name", "mode", "lead_min", "edit", "read_only")}
    if cal["mode"] == "hidden" and changes.get("mode", "hidden") != "hidden":
        return {"pending": _new_pending("calendar_mode", {"account": acc["id"], "calendar": cal["name"],
                                                          "key": cal["key"], "changes": changes})}
    _apply_calendar(acc["id"], cal["key"], changes)
    cal = _calendar(acc, cal["name"], include_hidden=True)
    return {k: cal[k] for k in ("name", "mode", "lead_min", "edit", "read_only")}


def _do_calendar_mode(payload: dict) -> str:
    _apply_calendar(payload["account"], payload["key"], payload["changes"])
    return "applied"


def _to_dt(value: str, end_of_day: bool = False) -> datetime:
    if len(value) == 10:
        d = date.fromisoformat(value)
        base = datetime(d.year, d.month, d.day, tzinfo=TZ)
        return base + timedelta(days=1) if end_of_day else base
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def _fmt(value) -> str:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=TZ)).astimezone(TZ).isoformat(timespec="minutes")
    return value.isoformat()


def _events(acc: dict, cal: dict, start: datetime, end: datetime) -> list[dict]:
    s, e = start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), end.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    body = (f'<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
            f'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
            f'<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{s}" end="{e}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
    status, raw, _ = _dav(acc, cal["url"], "REPORT", body)
    if status != 207:
        raise BridgeError(f"calendar {cal['name']}: REPORT returned {status}")
    out = []
    for href, data in _multistatus(raw, "c:calendar-data"):
        try:
            parsed = icalendar.Calendar.from_ical(data)
            for ev in recurring_ical_events.of(parsed).between(start, end):
                dtstart, dtend = ev.get("DTSTART"), ev.get("DTEND")
                out.append({
                    "calendar": cal["name"], "account": acc["id"], "uid": str(ev.get("UID", "")), "href": href,
                    "summary": str(ev.get("SUMMARY", "")), "start": _fmt(dtstart.dt) if dtstart else "",
                    "end": _fmt(dtend.dt) if dtend else "", "all_day": not isinstance(dtstart.dt, datetime) if dtstart else False,
                    "location": str(ev.get("LOCATION", "")), "description": str(ev.get("DESCRIPTION", ""))[:1000],
                    "recurring": bool(ev.get("RRULE") or ev.get("RECURRENCE-ID")),
                    "lead_min": cal.get("lead_min", 15),
                })
        except Exception as exc:
            log.warning("bad event %s: %s", href, exc)
    return out


def op_events(req) -> list[dict]:
    start = _to_dt(req.get("start") or datetime.now(TZ).date().isoformat())
    end = _to_dt(req["end"], end_of_day=True) if req.get("end") else start + timedelta(days=1)
    out = []
    errors = []
    for acc in _config().get("accounts", []):
        if req.get("account") and acc["id"] != req["account"]:
            continue
        if not _connected(acc):
            if acc.get("calendars") or acc.get("caldav_discovery"):
                errors.append(f"{acc['id']} not connected")
            continue
        _refresh_calendars(acc)
        for cal in _calendars(acc):
            if req.get("calendar") and cal["name"].casefold() != req["calendar"].casefold():
                continue
            if req.get("reminders_only") and cal["mode"] != "remind":
                continue
            try:
                out += _events(acc, cal, start, end)
            except BridgeError as exc:
                errors.append(str(exc))
    out.sort(key=lambda e: e["start"])
    return {"events": out, "errors": errors}


def op_reminders(_req) -> list[dict]:
    now = datetime.now(TZ)
    due = []
    for acc in _config().get("accounts", []):
        if not _connected(acc):
            continue
        _refresh_calendars(acc)
        for cal in _calendars(acc):
            if cal["mode"] != "remind":
                continue
            horizon = timedelta(minutes=cal["lead_min"]) + timedelta(days=1)
            try:
                events = _events(acc, cal, now - timedelta(hours=12), now + horizon)
            except BridgeError as exc:
                log.warning("reminders %s/%s: %s", acc["id"], cal["name"], exc)
                continue
            for ev in events:
                if ev["all_day"]:
                    d = date.fromisoformat(ev["start"][:10])
                    begins = datetime(d.year, d.month, d.day, ALLDAY_REMIND_HOUR, tzinfo=TZ)
                else:
                    begins = datetime.fromisoformat(ev["start"])
                minutes = (begins - now).total_seconds() / 60
                if 0 <= minutes <= cal["lead_min"]:
                    due.append(dict(ev, minutes=round(minutes)))
    return due


def _ics(req: dict, uid: str) -> str:
    cal = icalendar.Calendar()
    cal.add("prodid", "-//mailbridge//EN")
    cal.add("version", "2.0")
    ev = icalendar.Event()
    ev.add("uid", uid)
    ev.add("dtstamp", datetime.now(timezone.utc))
    ev.add("summary", req["summary"])
    if req.get("all_day"):
        start = date.fromisoformat(req["start"][:10])
        end = date.fromisoformat(req["end"][:10]) if req.get("end") else start + timedelta(days=1)
        ev.add("dtstart", start)
        ev.add("dtend", end if end > start else start + timedelta(days=1))
    else:
        start = _to_dt(req["start"])
        end = _to_dt(req["end"]) if req.get("end") else start + timedelta(hours=1)
        ev.add("dtstart", start.astimezone(timezone.utc))
        ev.add("dtend", end.astimezone(timezone.utc))
    if req.get("location"):
        ev.add("location", req["location"])
    if req.get("description"):
        ev.add("description", req["description"])
    cal.add_component(ev)
    return cal.to_ical().decode()


def op_event_save(req) -> dict:
    acc = _account(req["account"])
    cal = _calendar(acc, req["calendar"])
    _check_edit(cal)
    if not req.get("summary") or not req.get("start"):
        raise BridgeError("an event needs summary and start")
    _to_dt(req["start"])
    uid = req.get("uid") or f"{uuid.uuid4()}@mailbridge"
    payload = {"account": acc["id"], "calendar": cal["name"], "uid": uid, "href": req.get("href"),
               "update": bool(req.get("uid")), "event": {k: req.get(k) for k in (
                   "summary", "start", "end", "all_day", "location", "description")}}
    return {"pending": _new_pending("event_save", payload)}


def _do_event_save(payload: dict) -> str:
    acc = _account(payload["account"])
    cal = _calendar(acc, payload["calendar"])
    _check_edit(cal)
    href = payload.get("href")
    url = urllib.parse.urljoin(cal["url"].rstrip("/") + "/", href) if href else \
        cal["url"].rstrip("/") + "/" + urllib.parse.quote(payload["uid"]) + ".ics"
    extra = {} if payload["update"] else {"If-None-Match": "*"}
    status, raw, _ = _dav(acc, url, "PUT", _ics(payload["event"], payload["uid"]), depth=None,
                          ctype="text/calendar; charset=utf-8", extra=extra)
    if status not in (200, 201, 204):
        raise BridgeError(f"calendar refused the event ({status}): {raw[:200].decode(errors='replace')}")
    return "saved"


def _check_edit(cal: dict) -> None:
    if cal["read_only"]:
        raise BridgeError(f"calendar {cal['name']} is read-only")
    if not cal["edit"]:
        raise BridgeError(f"the owner does not allow changes in calendar {cal['name']}")


def op_event_delete(req) -> dict:
    acc = _account(req["account"])
    cal = _calendar(acc, req["calendar"])
    _check_edit(cal)
    if not req.get("href"):
        raise BridgeError("pass the event's href from calendar_events")
    return {"pending": _new_pending("event_delete", {"account": acc["id"], "calendar": cal["name"],
                                                     "href": req["href"], "summary": req.get("summary", "")})}


def _do_event_delete(payload: dict) -> str:
    acc = _account(payload["account"])
    cal = _calendar(acc, payload["calendar"])
    _check_edit(cal)
    url = urllib.parse.urljoin(cal["url"].rstrip("/") + "/", payload["href"])
    status, raw, _ = _dav(acc, url, "DELETE", depth=None)
    if status not in (200, 204, 404):
        raise BridgeError(f"calendar refused delete ({status})")
    return "deleted"


_vcard_cache: dict[str, tuple[float, list[dict]]] = {}


def _unfold(text: str) -> list[str]:
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def _parse_vcard(text: str) -> dict:
    card = {"name": "", "emails": [], "phones": [], "org": "", "birthday": "", "note": ""}
    for line in _unfold(text):
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        prop = key.split(";")[0].split(".")[-1].upper()
        value = value.replace("\\,", ",").replace("\\n", " ").replace("\\;", ";").strip()
        if prop == "FN":
            card["name"] = value
        elif prop == "N" and not card["name"]:
            parts = value.split(";")
            card["name"] = " ".join(p for p in (parts[1:2] + parts[:1]) if p)
        elif prop == "EMAIL":
            card["emails"].append(value)
        elif prop == "TEL":
            card["phones"].append(value)
        elif prop == "ORG":
            card["org"] = value.replace(";", " ").strip()
        elif prop == "BDAY":
            card["birthday"] = value
        elif prop == "NOTE":
            card["note"] = value[:300]
    return card


def _cards(acc: dict, book: dict) -> list[dict]:
    key = acc["id"] + "|" + book["url"]
    cached = _vcard_cache.get(key)
    if cached and cached[0] > time.time():
        return cached[1]
    body = ('<?xml version="1.0" encoding="utf-8"?><a:addressbook-query xmlns:d="DAV:" '
            'xmlns:a="urn:ietf:params:xml:ns:carddav"><d:prop><d:getetag/><a:address-data/></d:prop>'
            '</a:addressbook-query>')
    status, raw, _ = _dav(acc, book["url"], "REPORT", body)
    if status != 207:
        raise BridgeError(f"address book {book['name']}: REPORT returned {status}")
    cards = [dict(_parse_vcard(data), book=book["name"], account=acc["id"]) for _h, data in _multistatus(raw, "a:address-data")]
    _vcard_cache[key] = (time.time() + 600, cards)
    return cards


def op_contacts(req) -> dict:
    words = [w.casefold() for w in (req.get("query") or "").split()]
    limit = max(1, min(int(req.get("limit") or 20), 50))
    found, errors = [], []
    for acc in _config().get("accounts", []):
        for book in acc.get("addressbooks", []):
            if not _connected(acc):
                errors.append(f"{acc['id']} not connected")
                break
            try:
                for card in _cards(acc, book):
                    hay = " ".join([card["name"], card["org"], *card["emails"], *card["phones"]]).casefold()
                    if all(w in hay for w in words):
                        found.append(card)
            except BridgeError as exc:
                errors.append(str(exc))
    return {"contacts": found[:limit], "total": len(found), "errors": errors}


def _new_pending(kind: str, payload: dict) -> dict:
    pid = pysecrets.token_hex(6)

    def put(st):
        pend = st.setdefault("pending", {})
        now = time.time()
        for k in [k for k, v in pend.items() if v["created"] < now - PENDING_TTL_S]:
            pend.pop(k)
        pend[pid] = {"kind": kind, "payload": payload, "created": now}
    _update_state(put)
    return {"id": pid, "kind": kind, **payload}


def op_pending(req) -> dict:
    pid, decision = req["id"], req["decision"]
    taken = {}

    def take(st):
        item = st.get("pending", {}).pop(pid, None)
        if item:
            taken.update(item)
    _update_state(take)
    if not taken:
        raise BridgeError("this request is gone (already decided or expired)")
    kind, payload = taken["kind"], taken["payload"]
    if decision != "approve":
        return {"kind": kind, "result": _do_drop_draft(payload) if kind == "send" else "cancelled"}
    runner = {"send": _do_send, "event_save": _do_event_save, "event_delete": _do_event_delete,
              "folder_mode": _do_folder_mode, "calendar_mode": _do_calendar_mode}[kind]
    try:
        return {"kind": kind, "result": runner(payload)}
    except Exception:
        _update_state(lambda st: st.setdefault("pending", {}).__setitem__(pid, taken))
        raise


def _pkce() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def op_login_link(req) -> dict:
    acc = _account(req["account"])
    public = _config().get("public_url", "").rstrip("/")
    if not public:
        raise BridgeError("public_url is not set in accounts.json")
    token = pysecrets.token_urlsafe(24)
    entry = {"account": acc["id"], "exp": time.time() + LINK_TTL_S, "tries": 0}
    if acc["auth"] in OAUTH:
        verifier, challenge = _pkce()
        state = pysecrets.token_urlsafe(16)
        conf = OAUTH[acc["auth"]]
        params = {"client_id": conf["client_id"], "redirect_uri": REDIRECT, "response_type": "code",
                  "scope": conf["scope"], "state": state, "code_challenge": challenge,
                  "code_challenge_method": "S256", "login_hint": acc["email"], **conf["extra"]}
        entry.update(verifier=verifier, state=state, url=conf["auth"] + "?" + urllib.parse.urlencode(params))
    with _lock:
        now = time.time()
        for k in [k for k, v in _links.items() if v["exp"] < now]:
            _links.pop(k)
        _links[hashlib.sha256(token.encode()).hexdigest()] = entry
    return {"url": f"{public}/m/{token}", "expires_in_s": LINK_TTL_S, "account": acc["id"], "email": acc["email"]}


def op_disconnect(req) -> str:
    acc = _account(req["account"])
    _save_secret(acc["id"], None)
    return f"{acc['id']} disconnected"


def _check_new(acc: dict) -> list[dict]:
    conn = _imap(acc)
    out = []
    try:
        for folder in _watched(acc["id"]):
            try:
                out += _check_folder(acc, conn, folder)
            except Exception as exc:
                log.warning("check %s/%s: %s", acc["id"], folder, exc)
        return out
    finally:
        conn.logout()


def _check_folder(acc: dict, conn, folder: str) -> list[dict]:
    key = f"{acc['id']}|{folder}"
    typ, data = conn.status(_quote(_encode_utf7(folder)), "(UIDNEXT UIDVALIDITY)")
    if typ != "OK":
        return []
    text = data[0].decode()
    uidnext = int(re.search(r"UIDNEXT (\d+)", text).group(1))
    validity = re.search(r"UIDVALIDITY (\d+)", text).group(1)
    seen = _state().get("uidnext", {}).get(key)
    _update_state(lambda st: st.setdefault("uidnext", {}).__setitem__(key, [validity, uidnext]))
    if not seen or seen[0] != validity or uidnext <= seen[1]:
        return []
    _select(conn, folder)
    typ, data = conn.uid("SEARCH", f"UID {seen[1]}:*")
    uids = [u for u in (data[0] or b"").decode().split() if int(u) >= seen[1]][-20:]
    if _gmail(acc) and uids:
        quiet = {n for n, m in _policy(acc["id"]).items() if m != "watch" and n != "INBOX"}
        labels = _labels(conn, uids)
        uids = [u for u in uids if not any(_under(lb, q) for lb in labels.get(u, []) for q in quiet)]
    out = []
    for uid, msg, flags in _fetch(conn, uids, full=False):
        if "\\Seen" in flags:
            continue
        bulk = bool(msg.get("List-Unsubscribe") or msg.get("List-Id")
                    or _hdr(msg.get("Precedence")).lower() in ("bulk", "list", "junk")
                    or BULK_FROM.search(_hdr(msg.get("From"))))
        info = _summary(uid, msg, flags)
        out.append({"account": acc["id"], "folder": folder, "uid": uid, "from": info["from"],
                    "subject": info["subject"], "date": info["date"], "bulk": bulk,
                    "may_contain_code": info["may_contain_code"], "is_reply": info["is_reply"]})
    return out


def _broadcast(event: dict) -> None:
    line = (json.dumps(event, ensure_ascii=False) + "\n").encode()
    with _lock:
        for sock in list(_watchers):
            try:
                sock.sendall(line)
            except OSError:
                _watchers.remove(sock)


TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_idlers: dict[str, threading.Thread] = {}


def _notify(account_id: str) -> dict:
    return _state().get("notify", {}).get(account_id) or {"mode": "instant", "times": []}


def _parse_times(times) -> list[str]:
    out = []
    for t in times or []:
        m = TIME_RE.match(str(t).strip())
        if not m:
            raise BridgeError(f"bad time {t!r}, expected HH:MM")
        out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
    return sorted(set(out))


def _set_notify(account_id: str, mode: str, times) -> dict:
    if mode not in ("instant", "schedule", "off"):
        raise BridgeError("mode must be instant, schedule or off")
    parsed = _parse_times(times) if mode == "schedule" else []
    if mode == "schedule" and not parsed:
        raise BridgeError("schedule mode needs at least one time, e.g. [\"09:00\", \"18:00\"]")
    settings = {"mode": mode, "times": parsed}

    def put(st):
        st.setdefault("notify", {})[account_id] = settings
        if mode == "schedule":
            st.setdefault("last_report", {})[account_id] = time.time()
    _update_state(put)
    return settings


def op_notify(req) -> dict:
    acc = _account(req["account"])
    if req.get("mode"):
        return {"account": acc["id"], **_set_notify(acc["id"], req["mode"], req.get("times"))}
    return {"account": acc["id"], **_notify(acc["id"])}


def _report(acc: dict) -> None:
    mails = _check_new(acc)
    if mails:
        _broadcast({"type": "new_mail", "mails": mails, "mode": _notify(acc["id"])["mode"]})


def _idle(acc: dict) -> None:
    while _connected(acc) and _notify(acc["id"])["mode"] == "instant" and _watched(acc["id"]):
        conn = None
        try:
            _report(acc)
            conn = _imap(acc)
            _select(conn, _watched(acc["id"])[0])
            tag = conn._new_tag()
            conn.send(tag + b" IDLE\r\n")
            if not conn.readline().startswith(b"+"):
                raise BridgeError("server refused IDLE")
            started, changed = time.time(), False
            while time.time() - started < 20 * 60 and _notify(acc["id"])["mode"] == "instant":
                if not conn.sock.pending() and not select.select([conn.sock], [], [], 60)[0]:
                    continue
                line = conn.readline()
                if not line:
                    raise BridgeError("connection closed")
                if re.match(rb"\* \d+ (EXISTS|RECENT)", line):
                    changed = True
                    break
            conn.send(b"DONE\r\n")
            while True:
                line = conn.readline()
                if not line or line.startswith(tag):
                    break
            if changed:
                time.sleep(2)
        except Exception as exc:
            log.warning("idle %s: %s", acc["id"], exc)
            time.sleep(60)
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
    with _lock:
        _idlers.pop(acc["id"], None)


def _due(acc_id: str, times: list[str]) -> bool:
    last = _state().get("last_report", {}).get(acc_id, 0)
    now = datetime.now(TZ)
    for t in times:
        h, m = map(int, t.split(":"))
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot > now:
            slot -= timedelta(days=1)
        if slot.timestamp() > last:
            return True
    return False


def _poller() -> None:
    while True:
        for acc in _config().get("accounts", []):
            if not _connected(acc):
                continue
            settings = _notify(acc["id"])
            try:
                if settings["mode"] == "instant":
                    if len(_watched(acc["id"])) > 1:
                        _report(acc)
                    with _lock:
                        alive = acc["id"] in _idlers and _idlers[acc["id"]].is_alive()
                        if not alive:
                            _idlers[acc["id"]] = threading.Thread(target=_idle, args=(acc,), daemon=True)
                            _idlers[acc["id"]].start()
                elif settings["mode"] == "schedule" and _due(acc["id"], settings["times"]):
                    _update_state(lambda st, a=acc["id"]: st.setdefault("last_report", {}).__setitem__(a, time.time()))
                    _report(acc)
            except Exception as exc:
                log.warning("poll %s: %s", acc["id"], exc)
        time.sleep(POLL_S)


OPS = {
    "accounts": op_accounts, "folders": op_folders, "list": op_list, "search": op_search, "read": op_read,
    "code": op_code, "thread": op_thread, "folder_mode": op_folder_mode, "calendar_mode": op_calendar_mode,
    "reminders": op_reminders, "mark": op_mark, "draft": op_draft, "events": op_events, "event_save": op_event_save,
    "event_delete": op_event_delete, "contacts": op_contacts, "pending": op_pending,
    "login_link": op_login_link, "disconnect": op_disconnect, "notify": op_notify,
}


class SocketHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline(1 << 20)
        try:
            req = json.loads(line)
            if req.get("op") == "watch":
                with _lock:
                    _watchers.append(self.connection)
                while self.connection.recv(1):
                    pass
                return
            fn = OPS.get(req.get("op"))
            if not fn:
                raise BridgeError(f"unknown op {req.get('op')!r}")
            resp = {"ok": True, "result": fn(req)}
        except BridgeError as exc:
            resp = {"ok": False, "error": str(exc)}
        except (KeyError, ValueError, TypeError) as exc:
            resp = {"ok": False, "error": f"bad request: {exc}"}
        except Exception as exc:
            log.exception("op failed")
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            with _lock:
                if self.connection in _watchers:
                    _watchers.remove(self.connection)
        self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<title>Подключение почты</title><style>
body{{font:16px/1.45 system-ui,sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem;color:#222}}
input,button,a.btn{{font:inherit;width:100%;box-sizing:border-box;padding:.7rem;margin:.4rem 0;border-radius:.5rem}}
input{{border:1px solid #aaa}}button,a.btn{{background:#2a6df4;color:#fff;border:0;display:block;text-align:center;text-decoration:none}}
fieldset{{border:1px solid #ccc;border-radius:.5rem;margin:.8rem 0}}.opt{{display:block;margin:.3rem 0}}
.opt input{{width:auto;margin:0 .4rem 0 0}}table{{width:100%;border-collapse:collapse}}
td{{padding:.3rem 0;border-bottom:1px solid #eee}}select{{font:inherit;padding:.3rem}}.err{{color:#b00020}}.ok{{color:#0a7d2c}}small{{color:#666}}</style></head><body>{body}</body></html>"""


def _page(body: str) -> bytes:
    return PAGE.format(body=body).encode()


class WebHandler(BaseHTTPRequestHandler):
    server_version = "mailbridge"

    def log_message(self, *_args):
        pass

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def _entry(self) -> tuple[str, dict] | None:
        m = re.fullmatch(r"/m/([A-Za-z0-9_-]{20,64})", self.path.split("?")[0])
        if not m:
            return None
        key = hashlib.sha256(m.group(1).encode()).hexdigest()
        with _lock:
            entry = _links.get(key)
            if not entry or entry["exp"] < time.time():
                return None
            return key, entry

    def _notify_block(self, acc: dict) -> str:
        cur = _notify(acc["id"])
        times = html.escape(", ".join(cur["times"]) or "09:00, 18:00")

        def radio(value, label):
            checked = " checked" if cur["mode"] == value else ""
            return f'<label class="opt"><input type="radio" name="mode" value="{value}"{checked}> {label}</label>'
        return ('<fieldset><legend>Как сообщать боту о новых письмах</legend>'
                + radio("instant", "Сразу, как письмо пришло")
                + radio("schedule", "По расписанию, сводкой в эти часы:")
                + f'<input name="times" value="{times}" placeholder="09:00, 13:00, 18:00">'
                + radio("off", "Не сообщать, бот читает почту только по просьбе")
                + '</fieldset>')

    def _form(self, acc: dict, entry: dict, error: str = "") -> bytes:
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        title = f"<h2>Подключение {html.escape(acc['email'])}</h2>"
        notify = self._notify_block(acc)
        if acc["auth"] == "password":
            return _page(title + err + '<form method="post"><label>Пароль от почты</label>'
                         '<input type="password" name="password" autocomplete="current-password" required autofocus>'
                         + notify + '<button>Подключить</button></form><small>Пароль проверяется входом на почтовый '
                         'сервер и хранится только в службе почты, бот его не видит.</small>')
        label = OAUTH[acc["auth"]]["label"]
        return _page(title + err + f'<p>1. Войдите в {label} и разрешите доступ.</p>'
                     f'<a class="btn" href="{html.escape(entry["url"])}" target="_blank" rel="noopener">Войти через {label}</a>'
                     '<p>2. После входа браузер откроет страницу «Не удаётся подключиться» с адресом, который '
                     'начинается с <code>http://127.0.0.1:8597/</code>. Так и должно быть. Скопируйте этот адрес '
                     'целиком и вставьте сюда.</p><form method="post"><input name="redirect" '
                     'placeholder="http://127.0.0.1:8597/?..." required>' + notify + '<button>Подключить</button></form>')

    def do_GET(self):
        found = self._entry()
        if not found:
            self._send(410, _page("<p>Ссылка недействительна или устарела. Попросите бота прислать новую.</p>"))
            return
        _key, entry = found
        acc = _account(entry["account"])
        self._send(200, self._folders_form(acc, entry) if entry.get("connected") else self._form(acc, entry))

    def do_POST(self):
        found = self._entry()
        if not found:
            self._send(410, _page("<p>Ссылка недействительна или устарела. Попросите бота прислать новую.</p>"))
            return
        origin = self.headers.get("Origin", "")
        public = _config().get("public_url", "").rstrip("/")
        if origin and origin != public:
            self._send(403, _page("<p>Запрос отклонён.</p>"))
            return
        key, entry = found
        acc = _account(entry["account"])
        length = min(int(self.headers.get("Content-Length") or 0), 65536)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode(errors="replace"))
        if entry.get("connected"):
            for i, name in enumerate(entry.get("folders") or []):
                mode = (form.get(f"f{i}") or [""])[0]
                if mode in FOLDER_MODES and mode != _mode(acc["id"], name):
                    _apply_folder_mode(acc["id"], name, mode)
            current = {c["key"]: c for c in _calendars(acc, include_hidden=True)}
            for i, key in enumerate(entry.get("cals") or []):
                cal = current.get(key)
                if not cal:
                    continue
                changes = {}
                mode = (form.get(f"c{i}_mode") or [""])[0]
                if mode in CAL_MODES:
                    changes["mode"] = mode
                lead = (form.get(f"c{i}_lead") or [""])[0]
                if lead.isdigit() and 1 <= int(lead) <= 20160:
                    changes["lead_min"] = int(lead)
                if not cal["read_only"]:
                    changes["edit"] = bool(form.get(f"c{i}_edit"))
                _apply_calendar(acc["id"], key, changes)
            with _lock:
                _links.pop(key, None)
            self._send(200, _page(f'<p class="ok">Сохранено. {html.escape(acc["email"])} подключён, страницу можно закрыть.</p>'))
            return
        try:
            mode = (form.get("mode") or ["instant"])[0]
            times = re.split(r"[\s,;]+", (form.get("times") or [""])[0].strip()) if mode == "schedule" else []
            try:
                _parse_times([t for t in times if t])
            except BridgeError:
                raise BridgeError("Часы расписания укажите так: 09:00, 18:00") from None
            if mode == "schedule" and not [t for t in times if t]:
                raise BridgeError("Для расписания укажите хотя бы одно время, например 09:00")
            if acc["auth"] == "password":
                self._connect_password(acc, (form.get("password") or [""])[0])
            else:
                self._connect_oauth(acc, entry, (form.get("redirect") or [""])[0])
        except BridgeError as exc:
            with _lock:
                entry["tries"] += 1
                if entry["tries"] >= 5:
                    _links.pop(key, None)
            self._send(400, self._form(acc, entry, str(exc)))
            return
        with _lock:
            entry["connected"] = True
            entry["exp"] = time.time() + LINK_TTL_S
        _update_state(lambda st: st.__setitem__("uidnext", {k: v for k, v in st.get("uidnext", {}).items()
                                                             if not k.startswith(acc["id"] + "|")}))
        settings = _set_notify(acc["id"], mode, [t for t in times if t])
        threading.Thread(target=lambda: _check_new(acc), daemon=True).start()
        _broadcast({"type": "connected", "account": acc["id"], "email": acc["email"], **settings})
        self._send(200, self._folders_form(acc, entry))

    def _folders_form(self, acc: dict, entry: dict) -> bytes:
        try:
            conn = _imap(acc)
            try:
                names = [f["name"] for f in _folders(conn) if "\\Noselect" not in f["flags"]]
            finally:
                conn.logout()
        except Exception:
            names = []
        entry["folders"] = names
        _refresh_calendars(acc, force=True)
        cals = _calendars(acc, include_hidden=True)
        entry["cals"] = [c["key"] for c in cals]
        labels = {"watch": "Следить", "read": "По просьбе", "hidden": "Скрыта"}
        rows = []
        for i, name in enumerate(names):
            cur = _mode(acc["id"], name)
            opts = "".join(f'<option value="{m}"{" selected" if m == cur else ""}>{labels[m]}</option>' for m in FOLDER_MODES)
            rows.append(f'<tr><td>{html.escape(name)}</td><td><select name="f{i}">{opts}</select></td></tr>')
        return _page(f'<p class="ok">Готово: {html.escape(acc["email"])} подключён.</p>'
                     '<h3>Какие папки читает бот</h3><p><small><b>Следить</b> — читает и сообщает о новых письмах. '
                     '<b>По просьбе</b> — читает, только когда вы попросите. <b>Скрыта</b> — бот её не видит вообще. '
                     'Изменить потом можно в чате с ботом; открыть скрытую папку — только с вашего подтверждения.</small></p>'
                     '<form method="post"><input type="hidden" name="step" value="folders"><table>' + "".join(rows) +
                     '</table>' + self._calendars_block(cals) + '<button>Сохранить</button></form>')

    def _calendars_block(self, cals: list[dict]) -> str:
        if not cals:
            return ""
        modes = {"remind": "Напоминать", "read": "Читать", "hidden": "Скрыт"}
        leads = [(5, "5 мин"), (15, "15 мин"), (30, "30 мин"), (60, "1 час"), (120, "2 часа"), (1440, "1 день"),
                 (2880, "2 дня")]
        rows = []
        for i, c in enumerate(cals):
            mode = "".join(f'<option value="{m}"{" selected" if m == c["mode"] else ""}>{t}</option>' for m, t in modes.items())
            lead_opts = leads if any(v == c["lead_min"] for v, _ in leads) else leads + [(c["lead_min"], f'{c["lead_min"]} мин')]
            lead = "".join(f'<option value="{v}"{" selected" if v == c["lead_min"] else ""}>за {t}</option>' for v, t in lead_opts)
            edit = ('<small>только чтение</small>' if c["read_only"] else
                    f'<label class="opt"><input type="checkbox" name="c{i}_edit" value="1"{" checked" if c["edit"] else ""}> менять</label>')
            rows.append(f'<tr><td>{html.escape(c["name"])}</td><td><select name="c{i}_mode">{mode}</select></td>'
                        f'<td><select name="c{i}_lead">{lead}</select></td><td>{edit}</td></tr>')
        return ('<h3>Календари</h3><p><small><b>Напоминать</b> — бот видит события и напоминает заранее. <b>Читать</b> — '
                'видит, не напоминает. <b>Скрыт</b> — не видит. <b>Менять</b> — бот может предлагать новые и '
                'изменённые встречи; каждое изменение всё равно ждёт вашей кнопки.</small></p><table>' + "".join(rows) + '</table>')

    def _verify(self, acc: dict) -> None:
        conn = _imap(acc)
        conn.logout()

    def _connect_password(self, acc: dict, password: str) -> None:
        if not password:
            raise BridgeError("Введите пароль.")
        old = _secret(acc["id"])
        _save_secret(acc["id"], {"password": password})
        try:
            self._verify(acc)
        except Exception:
            _save_secret(acc["id"], old or None)
            raise BridgeError("Почтовый сервер не принял пароль. Проверьте его и попробуйте ещё раз.") from None

    def _connect_oauth(self, acc: dict, entry: dict, redirect: str) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect.strip()).query)
        if query.get("error"):
            raise BridgeError(f"Вход отменён: {query['error'][0]}")
        if (query.get("state") or [""])[0] != entry["state"] or not query.get("code"):
            raise BridgeError("Это не тот адрес. Скопируйте адрес страницы, открывшейся после входа, целиком.")
        data = _oauth_post(acc["auth"], {"grant_type": "authorization_code", "code": query["code"][0],
                                         "redirect_uri": REDIRECT, "code_verifier": entry["verifier"]})
        if not data.get("refresh_token"):
            raise BridgeError("Сервис не выдал постоянный доступ. Начните вход заново по кнопке.")
        old = _secret(acc["id"])
        _save_secret(acc["id"], {"refresh_token": data["refresh_token"], "access_token": data["access_token"],
                                 "expires": time.time() + int(data.get("expires_in", 3600))})
        try:
            self._verify(acc)
        except Exception as exc:
            _save_secret(acc["id"], old or None)
            raise BridgeError(f"Вход прошёл, но почта не открылась: {exc}") from None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    if SOCKET.exists():
        SOCKET.unlink()
    server = UnixServer(str(SOCKET), SocketHandler)
    group = os.environ.get("MAILBRIDGE_SOCKET_GROUP")
    if group:
        import grp
        os.chown(SOCKET, -1, grp.getgrnam(group).gr_gid)
    os.chmod(SOCKET, 0o660)
    web = ThreadingHTTPServer(("127.0.0.1", WEB_PORT), WebHandler)
    web.daemon_threads = True
    threading.Thread(target=web.serve_forever, daemon=True).start()
    threading.Thread(target=_poller, daemon=True).start()
    log.info("mailbridge on %s and 127.0.0.1:%s", SOCKET, WEB_PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
