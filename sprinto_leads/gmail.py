"""The Growth Lead's Gmail, connected with Google sign-in (OAuth).

Sends an email only when the Growth Lead clicks Send on an approved draft, and reads the threads of
emails sent that way so a prospect's reply reaches the scheduling agent without copy and paste.
The refresh token lives in the data directory on the host's private disk: never in the repo, never
in the API."""
import base64
import json
import os
import re
import time
import urllib.parse
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from pathlib import Path

import requests

from . import config

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3/calendars/primary"
MAIL_SCOPES = "https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/gmail.readonly"
CAL_SCOPE = "https://www.googleapis.com/auth/calendar.events"
SCOPES = MAIL_SCOPES + " " + CAL_SCOPE
BOUNCE = re.compile(r"mailer-daemon|postmaster|no-?reply", re.I)
QUOTE_START = re.compile(r"^(On [^\n]{5,200}(?:\r?\n[^\n]{0,120})?wrote:[ \t\r]*|-{2,} ?Original Message ?-{2,}|From: .+)$", re.I | re.M)


class GmailError(Exception):
    pass


class GmailAuth(GmailError):
    """The connection is missing, expired or revoked: the Growth Lead must connect again."""


FOOTER = re.compile(r"^(?:-- ?|[_\-=*]{5,})\s*$", re.M)   # "-- " separator, or a rule of underscores etc.


def strip_quoted(text: str) -> str:
    """Only what the prospect wrote this time, not the thread quoted below it."""
    m = QUOTE_START.search(text or "")
    text = text[:m.start()] if m else (text or "")
    f = FOOTER.search(text)                   # a signature or an organisation's disclaimer footer
    text = text[:f.start()] if f else text
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">")).strip()


def _plain(payload: dict) -> str:
    """The text/plain part of a Gmail message payload (or the HTML part with tags removed)."""
    parts, html = [payload], ""
    while parts:
        p = parts.pop(0)
        parts.extend(p.get("parts") or [])
        data = (p.get("body") or {}).get("data")
        if not data:
            continue
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
        if p.get("mimeType") == "text/plain":
            return raw
        if p.get("mimeType") == "text/html" and not html:
            html = re.sub(r"<br\s*/?>|</p>|</div>", "\n", raw, flags=re.I)
            html = re.sub(r"<[^>]+>", "", html)
    return html


class Gmail:
    def __init__(self, data_dir: Path, http=None):
        self.quiet_until = 0.0       # Gmail said "too many requests": no routine reading before this
        self.path = Path(data_dir) / "gmail.json"
        self.http = http or requests
        self._access = {"token": None, "exp": 0.0}
        self.last_check, self.last_error = None, None

    # --- connection ------------------------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET)

    def _tok(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    @property
    def connected(self) -> bool:
        return bool(self._tok().get("refresh_token"))

    @property
    def email(self) -> str:
        return self._tok().get("email", "")

    def status(self) -> dict:
        return {"configured": self.configured, "connected": self.connected, "email": self.email,
                "calendar": self.can_book, "last_check": self.last_check, "error": self.last_error}

    @property
    def can_book(self) -> bool:
        return CAL_SCOPE in (self._tok().get("scopes") or [])

    def auth_url(self, state: str, redirect_uri: str) -> str:
        return AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": SCOPES, "access_type": "offline", "prompt": "consent", "state": state,
            "include_granted_scopes": "true"})

    def finish(self, code: str, redirect_uri: str) -> str:
        r = self.http.post(TOKEN_URL, timeout=20, data={
            "code": code, "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
            "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
        tok = r.json() if r.content else {}
        if not r.ok or not tok.get("refresh_token"):
            raise GmailAuth(f"Google did not give access: {tok.get('error_description') or tok.get('error') or r.status_code}")
        granted = set((tok.get("scope") or "").split())
        if not set(MAIL_SCOPES.split()) <= granted:
            raise GmailAuth("tick both Gmail boxes on Google's screen: send, and read (to see replies)")
        scopes = sorted(granted)
        self._access = {"token": tok["access_token"], "exp": time.time() + int(tok.get("expires_in", 3600)) - 60}
        self._save({"refresh_token": tok["refresh_token"], "scopes": scopes})
        email = self._get("/profile")["emailAddress"]
        self._save({"refresh_token": tok["refresh_token"], "email": email, "scopes": scopes})
        self.last_error = None
        return email

    def _save(self, data: dict):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # a refresh token: owner-only
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self.path)

    def disconnect(self):
        rt = self._tok().get("refresh_token")
        if rt:
            try:
                self.http.post(REVOKE_URL, data={"token": rt}, timeout=10)
            except requests.RequestException:
                pass
        self.path.unlink(missing_ok=True)
        self._access = {"token": None, "exp": 0.0}

    def _token(self) -> str:
        if self._access["token"] and time.time() < self._access["exp"]:
            return self._access["token"]
        rt = self._tok().get("refresh_token")
        if not rt:
            raise GmailAuth("Gmail is not connected")
        r = self.http.post(TOKEN_URL, timeout=20, data={
            "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
            "refresh_token": rt, "grant_type": "refresh_token"})
        tok = r.json() if r.content else {}
        if tok.get("error") in ("invalid_grant", "unauthorized_client"):
            self.path.unlink(missing_ok=True)   # revoked or expired: say so, and offer Connect again
            raise GmailAuth("Gmail access expired or was removed: connect Gmail again")
        if not r.ok:
            raise GmailError(f"Google token refresh failed ({r.status_code})")
        self._access = {"token": tok["access_token"], "exp": time.time() + int(tok.get("expires_in", 3600)) - 60}
        return self._access["token"]

    def _call(self, method: str, path: str, base: str = API, **kw) -> dict:
        waits, n = [1, 2], 0
        while True:
            try:
                r = self.http.request(method, base + path, timeout=30,
                                      headers={"Authorization": f"Bearer {self._token()}"}, **kw)
            except requests.RequestException as e:     # may have gone through: never sent again blind
                raise GmailError("Google did not answer. The email may have gone out: check your Sent folder before trying again"
                                 if path == "/messages/send" else f"cannot reach Google: {type(e).__name__}") from None
            # Google answered "not now", so nothing happened: safe to ask again
            if quota(r):
                self.quiet_until = time.time() + 20          # the watcher rests, so answers get through first
                if method != "GET":
                    waits = [2, 5, 10, 20, 30]               # the limit is per minute: an answer waits for the next one
            elif r.status_code not in (429, 503):
                break
            if n >= len(waits):
                break
            time.sleep(waits[n])
            n += 1
        if r.status_code == 401:
            self._access["token"] = None
            raise GmailAuth("Gmail refused the access token: connect Gmail again")
        if not r.ok:
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            raise GmailError(f"Gmail answered {r.status_code}{': ' + msg if msg else ''}")
        if r.status_code == 204 or getattr(r, "content", b"x") == b"":
            return {}                              # e.g. a deleted calendar event
        return r.json()

    def _get(self, path: str, **params) -> dict:
        return self._call("GET", path, params=params)

    # --- mail ------------------------------------------------------------------------------------
    def send(self, to: str, subject: str, body: str, thread_id: str | None = None,
             in_reply_to: str | None = None) -> dict:
        frm = self.email
        if not frm:
            raise GmailAuth("Gmail is not connected")
        msg = EmailMessage()
        msg["From"] = formataddr((config.FROM_NAME, frm)) if config.FROM_NAME else frm
        msg["To"], msg["Subject"] = to, subject
        if in_reply_to:
            msg["In-Reply-To"] = msg["References"] = in_reply_to
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        sent = self._call("POST", "/messages/send", json={"raw": raw, **({"threadId": thread_id} if thread_id else {})})
        try:
            head = self._get(f"/messages/{sent['id']}", format="metadata", metadataHeaders="Message-ID")
        except GmailError:                       # it is sent: a failed look-up must not read as "not sent"
            head = {}
        mid = next((h["value"] for h in head.get("payload", {}).get("headers", []) if h["name"].lower() == "message-id"), None)
        return {"id": sent["id"], "thread_id": sent["threadId"], "message_id": mid, "from": frm}

    def changed(self, since: str | None) -> tuple[set | None, str | None]:
        """The threads with new mail since that point in the mailbox's history, and the new point. One small question, so it
        can be asked every couple of seconds however many conversations are open. None = cannot tell: read them all."""
        if since:
            try:
                r = self._get("/history", startHistoryId=since, historyTypes="messageAdded", maxResults=200)
                if not r.get("nextPageToken"):
                    return {m["message"]["threadId"] for h in r.get("history") or [] for m in h.get("messagesAdded") or []}, \
                        str(r.get("historyId") or since)
            except GmailError as e:
                if " 404" not in str(e):                     # 404: that point is too old to ask about
                    raise
        at = self._get("/profile").get("historyId")
        return None, str(at) if at else None

    def thread(self, thread_id: str) -> list[dict]:
        t = self._get(f"/threads/{thread_id}", format="full")
        out = []
        for m in t.get("messages", []):
            h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
            name, addr = parseaddr(h.get("from", ""))
            out.append({"id": m["id"], "at": int(m.get("internalDate", 0)) / 1000, "from_name": name,
                        "from": addr.lower(), "subject": h.get("subject", ""), "message_id": h.get("message-id"),
                        "text": strip_quoted(_plain(m.get("payload", {})))[:6000],
                        "bounce": bool(BOUNCE.search(addr))})
        return sorted(out, key=lambda x: x["at"])

    def went_out(self, thread_id: str, body: str, since: float) -> bool:
        """Is this email already in the thread? Asked after a crash, so nothing is sent twice."""
        flat = lambda t: " ".join((t or "").split())[:80]
        return any(m["from"] == self.email.lower() and m["at"] >= since - 60 and flat(m["text"]) == flat(strip_quoted(body))
                   for m in self.thread(thread_id))

    def find_sent(self, to: str, subject: str, since: float) -> dict | None:
        """A first email that left just before a crash: found in the Sent folder by address, subject and time."""
        for m in self._get("/messages", q=f"in:sent to:{to} after:{int(since) - 60}", maxResults=20).get("messages", []):
            got = self._get(f"/messages/{m['id']}", format="metadata", metadataHeaders=["Subject", "Message-ID"])
            h = {x["name"].lower(): x["value"] for x in got.get("payload", {}).get("headers", [])}
            if h.get("subject", "").strip() == subject.strip():
                return {"id": m["id"], "thread_id": m.get("threadId") or got.get("threadId"), "message_id": h.get("message-id")}
        return None

    def bounces(self, since: float) -> list[dict]:
        """Delivery failures (mailer-daemon / postmaster) received since `since` (epoch seconds), any thread.
        A calendar invite that bounces lands here, not in the prospect's thread."""
        q = f"from:(mailer-daemon OR postmaster) after:{int(since)}"
        ids = [m["id"] for m in self._get("/messages", q=q, maxResults=20).get("messages", [])]
        out = []
        for i in ids:
            m = self._get(f"/messages/{i}", format="full")
            h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
            out.append({"id": i, "at": int(m.get("internalDate", 0)) / 1000, "subject": h.get("subject", ""),
                        "text": _plain(m.get("payload", {}))[:6000]})
        return out

    # --- calendar ----------------------------------------------------------------------------------
    def book(self, start_iso: str, minutes: int, attendee: str, title: str, description: str,
             buffer_minutes: int = 15) -> dict:
        """Put the call on the Growth Lead's Google Calendar with a Meet link and invite the prospect.
        Refuses a time that overlaps, or sits closer than `buffer_minutes` to, another event."""
        if not self.can_book:
            raise GmailAuth("calendar access not granted: press Connect Gmail again and allow Calendar")
        from datetime import datetime, timedelta
        start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        end = start + timedelta(minutes=minutes)
        pad = timedelta(minutes=buffer_minutes)
        busy = self._call("GET", "/events", base=CAL, params={
            "timeMin": (start - pad).isoformat(), "timeMax": (end + pad).isoformat(), "singleEvents": "true"})
        clash = [e for e in busy.get("items", []) if e.get("status") != "cancelled"
                 and e.get("transparency") != "transparent" and "dateTime" in (e.get("start") or {})]
        for e in clash:                              # booked a moment ago, then the server stopped before writing it down
            if e.get("summary") == title and datetime.fromisoformat(e["start"]["dateTime"].replace("Z", "+00:00")) == start \
                    and attendee.lower() in [str(a.get("email")).lower() for a in e.get("attendees") or []]:
                return {"event_id": e.get("id"), "link": e.get("htmlLink"), "meet": e.get("hangoutLink")}
        if clash:
            raise SlotClash(f"{len(clash)} event(s) within {buffer_minutes} min of that time")
        ev = self._call("POST", "/events", base=CAL,
                        params={"conferenceDataVersion": "1", "sendUpdates": "all"},
                        json={"summary": title, "description": description,
                              "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
                              "attendees": [{"email": attendee}],
                              "conferenceData": {"createRequest": {"requestId": f"sprinto-{start:%Y%m%d%H%M}-{abs(hash(attendee)) % 10**8}",
                                                                   "conferenceSolutionKey": {"type": "hangoutsMeet"}}}})
        return {"event_id": ev.get("id"), "link": ev.get("htmlLink"), "meet": ev.get("hangoutLink")}

    def move(self, event_id: str, start_iso: str, minutes: int, buffer_minutes: int = 15) -> dict:
        """Reschedule a call the agent booked; Google sends the updated invite. Same clash rule as book,
        ignoring the event itself."""
        if not self.can_book:
            raise GmailAuth("calendar access not granted: press Connect Gmail again and allow Calendar")
        from datetime import datetime, timedelta
        start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        end = start + timedelta(minutes=minutes)
        pad = timedelta(minutes=buffer_minutes)
        busy = self._call("GET", "/events", base=CAL, params={
            "timeMin": (start - pad).isoformat(), "timeMax": (end + pad).isoformat(), "singleEvents": "true"})
        clash = [e for e in busy.get("items", []) if e.get("id") != event_id and e.get("status") != "cancelled"
                 and e.get("transparency") != "transparent" and "dateTime" in (e.get("start") or {})]
        if clash:
            raise SlotClash(f"{len(clash)} event(s) within {buffer_minutes} min of that time")
        ev = self._call("PATCH", f"/events/{event_id}", base=CAL, params={"sendUpdates": "all"},
                        json={"start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()}})
        return {"event_id": ev.get("id") or event_id, "link": ev.get("htmlLink"), "meet": ev.get("hangoutLink")}

    def cancel(self, event_id: str) -> dict:
        """Cancel a call the agent booked; Google tells the guest."""
        if not self.can_book:
            raise GmailAuth("calendar access not granted: press Connect Gmail again and allow Calendar")
        try:
            self._call("DELETE", f"/events/{event_id}", base=CAL, params={"sendUpdates": "all"})
        except GmailError as e:
            if " 410" not in str(e) and " 404" not in str(e):   # already gone is what we wanted
                raise
        return {"cancelled": event_id}


def quota(r) -> bool:
    """Too many requests this minute. Google says so with a 429, or with a 403 that names the quota."""
    if r.status_code == 429:
        return True
    if r.status_code != 403:
        return False
    try:
        e = r.json().get("error") or {}
        return bool(re.search(r"quota exceeded|rate ?limit", json.dumps(e), re.I))
    except (ValueError, AttributeError):
        return False


class SlotClash(GmailError):
    """The calendar already has something at (or right next to) that time."""
