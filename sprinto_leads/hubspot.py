"""Mirror every outreach conversation into HubSpot, the sales team's CRM (update_crm in the case).

For each lead whose first email has gone out it keeps, in HubSpot:
  company (by domain) - contact (by email, with a lead status) - and, once they reply, a deal that moves
  through the pipeline as the conversation goes, the booked meeting, and each email as a note.

`sync(lid, ...)` works out the whole picture from the dashboard's own records and writes only what
changed since last time, so it is safe to run again after a failure. The ids it has made are kept in
data/hubspot.json, which also holds the last error per lead for the dashboard to show.
"""
import hashlib
import html
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import config

API = "https://api.hubapi.com"
PIPELINE_LABEL = "Sprinto outreach"
# our own pipeline, when the account allows one more
STAGES = [("in_conversation", "In conversation", "0.2"), ("meeting_booked", "Meeting booked", "0.5"),
          ("needs_you", "Needs you", "0.2"), ("closed_lost", "Closed lost", "0.0")]
# otherwise HubSpot's default Sales Pipeline: the nearest stage for each, the exact status in a property
DEFAULT_STAGE = {"in_conversation": "qualifiedtobuy", "needs_you": "qualifiedtobuy",
                 "meeting_booked": "presentationscheduled", "closed_lost": "closedlost"}
STATUS = {   # agent status -> (stage key, label, contact lead status)
    "replied": ("in_conversation", "Replied", "CONNECTED"),
    "times_offered": ("in_conversation", "Times offered", "IN_PROGRESS"),
    "meeting_booked": ("meeting_booked", "Meeting booked", "OPEN_DEAL"),
    "needs_you": ("needs_you", "Needs you", "IN_PROGRESS"),
    "later": ("in_conversation", "Follow up later", "BAD_TIMING"),
    "not_interested": ("closed_lost", "Not interested", "UNQUALIFIED"),
    "opted_out": ("closed_lost", "Opted out", "UNQUALIFIED"),
    "no_response": ("closed_lost", "No response", "ATTEMPTED_TO_CONTACT"),
}
PROP = "sprinto_agent_status"


class HubSpotError(Exception):
    pass


def status_of(view: dict | None) -> str | None:
    """The deal's status from the agent's thread; None while they haven't replied (no deal yet)."""
    if not view:
        return None
    out = view.get("outcome")
    if out == "booked":
        return "meeting_booked"
    if out == "handed_off":
        return "needs_you"
    if out in ("not_interested", "opted_out", "no_response"):
        return out
    if view.get("follow_up_at") and view.get("reply_kind") == "maybe":
        return "later"
    return "times_offered" if view.get("times_proposed") else "replied"


class HubSpot:
    def __init__(self, data_dir: Path, token: str | None = None, http=None):
        self.token = (token if token is not None else config.HUBSPOT_TOKEN).strip()
        self.http = http or requests
        self.path = Path(data_dir) / "hubspot.json"
        self.db = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.db.setdefault("leads", {})
        self._lock = threading.Lock()
        self.last_error = None

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.db, indent=1))
        tmp.replace(self.path)

    # --- HTTP ----------------------------------------------------------------------------------------
    def _call(self, method: str, path: str, ok_404: bool = False, **kw):
        for attempt in range(3):
            try:
                r = self.http.request(method, API + path, timeout=20, json=kw.get("json"), params=kw.get("params"),
                                      headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            except requests.RequestException as e:
                err = f"cannot reach HubSpot: {e}"
            else:
                if r.status_code == 404 and ok_404:
                    return None
                if r.status_code < 300:
                    return r.json() if r.content else {}
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                err = f"HubSpot {r.status_code}: {body.get('message') or r.text[:200]}"
                if body.get("category") == "MISSING_SCOPES" or r.status_code in (401, 403):
                    ctx = body.get("errors") or body.get("context") or ""
                    raise HubSpotError(config.redact(f"{err} {str(ctx)[:200]}"))
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise HubSpotError(config.redact(err))
            time.sleep(1.5 * (attempt + 1))
        raise HubSpotError(config.redact(err))

    # --- one-time setup --------------------------------------------------------------------------------
    def setup(self) -> dict:
        """The pipeline and the 'Agent status' deal property. Done once; the result is remembered."""
        s = self.db.get("setup") or {}
        if s.get("pipeline"):
            return s
        try:
            portal = self._call("GET", "/account-info/v3/details")
            s["portal"] = portal.get("portalId")
        except HubSpotError:
            s["portal"] = None
        pipes = self._call("GET", "/crm/v3/pipelines/deals").get("results", [])
        mine = next((p for p in pipes if p.get("label") == PIPELINE_LABEL), None)
        if not mine:
            try:
                mine = self._call("POST", "/crm/v3/pipelines/deals", json={
                    "label": PIPELINE_LABEL, "displayOrder": 1,
                    "stages": [{"label": lbl, "displayOrder": i,
                                "metadata": {"probability": p, **({"isClosed": "true"} if p == "0.0" else {})}}
                               for i, (_, lbl, p) in enumerate(STAGES)]})
            except HubSpotError as e:   # free accounts get one pipeline: use the default one
                s["pipeline_note"] = str(e)[:200]
        if mine:
            by_label = {st["label"]: st["id"] for st in mine.get("stages", [])}
            s["stages"] = {k: by_label.get(lbl) for k, lbl, _ in STAGES}
            s["pipeline"] = mine["id"]
        else:
            default = next((p for p in pipes if p.get("id") == "default"), pipes[0] if pipes else None)
            if not default:
                raise HubSpotError("no deal pipeline found in HubSpot")
            ids = {st["id"] for st in default.get("stages", [])}
            first = default["stages"][0]["id"]
            s["stages"] = {k: (v if v in ids else first) for k, v in DEFAULT_STAGE.items()}
            s["pipeline"] = default["id"]
        try:
            self._call("POST", "/crm/v3/properties/deals", json={
                "name": PROP, "label": "Agent status", "type": "enumeration", "fieldType": "select",
                "groupName": "dealinformation",
                "options": [{"label": lbl, "value": k, "displayOrder": i} for i, (k, (_, lbl, _)) in enumerate(STATUS.items())]})
            s["property"] = True
        except HubSpotError as e:
            s["property"] = "409" in str(e) or "already exists" in str(e).lower()
        with self._lock:
            self.db["setup"] = s
            self._save()
        return s

    def owner(self) -> str | None:
        """The HubSpot user records are assigned to, so meetings show under their activities. Needs the
        crm.objects.owners.read scope; without it records stay unassigned (they still show on the deal)."""
        s = self.db.setdefault("setup", {})
        if "owner" not in s:
            try:
                res = self._call("GET", "/crm/v3/owners", params={"limit": 10}).get("results", [])
                s["owner"] = next((o["id"] for o in res if not o.get("archived")), None)
                s.pop("owner_note", None)
            except HubSpotError as e:
                s["owner"], s["owner_note"] = None, str(e)[:200]
            with self._lock:
                self._save()
        return s.get("owner")

    def deal_url(self, deal_id) -> str | None:
        portal = (self.db.get("setup") or {}).get("portal")
        return f"https://app.hubspot.com/contacts/{portal}/record/0-3/{deal_id}" if portal and deal_id else None

    # --- records -------------------------------------------------------------------------------------
    def _assoc(self, frm: str, fid, to: str, tid):
        self._call("PUT", f"/crm/v4/objects/{frm}/{fid}/associations/default/{to}/{tid}")

    def _company(self, domain: str, name: str) -> str:
        found = self._call("POST", "/crm/v3/objects/companies/search", json={
            "filterGroups": [{"filters": [{"propertyName": "domain", "operator": "EQ", "value": domain}]}], "limit": 1})
        if found.get("results"):
            return found["results"][0]["id"]
        return self._call("POST", "/crm/v3/objects/companies", json={"properties": {"domain": domain, "name": name}})["id"]

    def _contact(self, email: str, props: dict) -> str:
        res = self._call("POST", "/crm/v3/objects/contacts/batch/upsert", json={
            "inputs": [{"idProperty": "email", "id": email, "properties": {"email": email, **props}}]})
        return res["results"][0]["id"]

    def _note(self, html_body: str, at: str, assoc: list[tuple[str, str]]) -> str:
        nid = self._call("POST", "/crm/v3/objects/notes", json={
            "properties": {"hs_note_body": html_body, "hs_timestamp": _ts(at)}})["id"]
        for obj, oid in assoc:
            self._assoc("notes", nid, obj, oid)
        return nid

    # --- the sync ------------------------------------------------------------------------------------
    def sync(self, lid: str, lead: dict, draft: dict, view: dict | None, test: bool = False) -> dict:
        """Bring one lead up to date in HubSpot. Returns its record (ids, status, deal link)."""
        sent = draft.get("sent") or {}
        email = (sent.get("to") or "").strip().lower()
        found = ((lead.get("email") or {}).get("address") or "").strip().lower()
        if found and (email == config.DEMO_RECIPIENT or not email.endswith("@" + lid.lower())):
            email = found          # a stand-in inbox (Demo Day, tests): each company still keeps its own contact
        if not email:
            return {}
        rec = self.db["leads"].setdefault(lid, {})
        status = status_of(view)
        history = (view or {}).get("history") or []
        booking = (view or {}).get("booking") or {}
        start = ((view or {}).get("slot") or {}).get("start") or booking.get("start")
        print_ = json.dumps([email, status, len(history), booking.get("event_id"), start, (view or {}).get("handoff_reason"),
                             bool((self.db.get("setup") or {}).get("owner"))])
        stamp = hashlib.sha1(print_.encode()).hexdigest()
        if rec.get("stamp") == stamp and not rec.get("error"):
            return rec
        try:
            s = self.setup()
            owner = self.owner()
            company = lead.get("company") or lid
            if not rec.get("company"):
                rec["company"] = self._company(lid, company)
            c = lead.get("contact") or {}
            first, _, last = (c.get("name") or "").partition(" ")
            props = {"firstname": first, "lastname": last, "jobtitle": c.get("title") or "", "company": company,
                     "website": f"https://{lid}", "hs_lead_status": STATUS[status][2] if status else "ATTEMPTED_TO_CONTACT"}
            rec["contact"] = self._contact(email, {k: v for k, v in props.items() if v})
            if not rec.get("contact_linked"):
                self._assoc("contacts", rec["contact"], "companies", rec["company"])
                rec["contact_linked"] = True
            if not rec.get("first_note"):
                first_mail = draft.get("final") or {}
                rec["first_note"] = self._note(
                    f"<p><b>First email sent</b> to {html.escape(sent.get('to') or email)}</p><p><b>{html.escape(first_mail.get('subject') or '')}</b></p>"
                    f"<p>{html.escape(first_mail.get('body') or '').replace(chr(10), '<br>')}</p>",
                    sent.get("at") or _now(), [("contacts", rec["contact"]), ("companies", rec["company"])])
            if status:
                stage_key, label, _ = STATUS[status]
                deal_props = {"dealname": f"Sprinto intro: {company}" + (" (test)" if test else ""),
                              "pipeline": s["pipeline"], "dealstage": s["stages"][stage_key],
                              "description": _summary(view, label)[:2000]}
                if s.get("property"):
                    deal_props[PROP] = status
                if owner:
                    deal_props["hubspot_owner_id"] = owner
                if booking and (view or {}).get("slot", {}).get("start"):
                    deal_props["closedate"] = _ts(view["slot"]["start"])
                if rec.get("deal"):
                    self._call("PATCH", f"/crm/v3/objects/deals/{rec['deal']}", json={"properties": deal_props})
                else:
                    rec["deal"] = self._call("POST", "/crm/v3/objects/deals", json={"properties": deal_props})["id"]
                    self._assoc("deals", rec["deal"], "contacts", rec["contact"])
                    self._assoc("deals", rec["deal"], "companies", rec["company"])
                done = set(rec.get("notes") or [])
                name = (lead.get("contact") or {}).get("name") or email
                for h in history[1:]:            # [0] is the first email, already a note
                    key = f"{h.get('at')}|{h.get('who')}"
                    if key in done:
                        continue
                    who = f"Agent → {html.escape(name)}" if h.get("who") == "us" else f"{html.escape(name)} → us"
                    self._note(f"<p><b>{who}</b></p><p>{html.escape(h.get('text') or '').replace(chr(10), '<br>')}</p>",
                               h.get("at") or _now(), [("deals", rec["deal"]), ("contacts", rec["contact"])])
                    done.add(key)
                    rec["notes"] = sorted(done)
                key = f"{booking.get('event_id')}|{start}"
                if booking.get("event_id") and start and rec.get("meeting_for") != key:
                    if rec.get("meeting") and not rec.get("meeting_cancelled"):   # moved: same meeting, new time
                        self._call("PATCH", f"/crm/v3/objects/meetings/{rec['meeting']}",
                                   json={"properties": self._meeting_props(view, company, owner)})
                    else:
                        rec["meeting"] = self._meeting(view, company, rec, owner)
                        rec.pop("meeting_cancelled", None)
                    rec["meeting_for"] = key
                elif rec.get("meeting") and not booking.get("event_id") and not rec.get("meeting_cancelled"):
                    self._call("PATCH", f"/crm/v3/objects/meetings/{rec['meeting']}",
                               json={"properties": {"hs_meeting_outcome": "CANCELED"}})
                    rec["meeting_cancelled"], rec["meeting_for"] = True, None
                elif rec.get("meeting") and owner and not rec.get("meeting_owned"):
                    self._call("PATCH", f"/crm/v3/objects/meetings/{rec['meeting']}",
                               json={"properties": {"hubspot_owner_id": owner}})
                if rec.get("meeting") and owner:
                    rec["meeting_owned"] = True
            rec.update(status=status or "email_sent", stamp=stamp, error=None,
                       deal_url=self.deal_url(rec.get("deal")), synced_at=_now())
            self.last_error = None
        except (HubSpotError, KeyError, ValueError) as e:
            rec["error"] = config.redact(str(e))[:300]
            self.last_error = rec["error"]
        with self._lock:
            self._save()
        return rec

    def _meeting_props(self, view: dict, company: str, owner: str | None) -> dict:
        b = view.get("booking") or {}
        start = datetime.fromisoformat(((view.get("slot") or {}).get("start") or b["start"]).replace("Z", "+00:00"))
        end = start + timedelta(minutes=config.MEETING_MINUTES)
        iso = lambda t: t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        props = {"hs_timestamp": iso(start), "hs_meeting_title": f"Sprinto intro: {company}",
                 "hs_meeting_start_time": iso(start), "hs_meeting_end_time": iso(end),
                 "hs_meeting_location": b.get("meet") or "Google Meet", "hs_meeting_outcome": "SCHEDULED",
                 "hs_meeting_body": f"Booked by the agent. Google Meet: {b.get('meet') or '-'}. Calendar: {b.get('link') or '-'}"}
        if owner:
            props["hubspot_owner_id"] = owner
        return props

    def _meeting(self, view: dict, company: str, rec: dict, owner: str | None = None) -> str:
        mid = self._call("POST", "/crm/v3/objects/meetings", json={"properties": self._meeting_props(view, company, owner)})["id"]
        for obj, oid in (("deals", rec["deal"]), ("contacts", rec["contact"])):
            self._assoc("meetings", mid, obj, oid)
        return mid

    def verify(self, lid: str) -> dict:
        """Read back from HubSpot what it holds for one lead's meeting and deal (to check, not to trust our notes)."""
        rec, out = self.record(lid), {}
        if rec.get("meeting"):
            m = self._call("GET", f"/crm/v3/objects/meetings/{rec['meeting']}", ok_404=True, params={
                "properties": "hs_meeting_title,hs_meeting_start_time,hs_meeting_outcome,hubspot_owner_id",
                "associations": "deals,contacts"})
            out["meeting"] = None if m is None else {**(m.get("properties") or {}), "linked": {
                k: len(v.get("results", [])) for k, v in (m.get("associations") or {}).items()}}
        if rec.get("deal"):
            d = self._call("GET", f"/crm/v3/objects/deals/{rec['deal']}", ok_404=True, params={
                "properties": f"dealname,dealstage,pipeline,{PROP},hubspot_owner_id", "associations": "meetings,notes,contacts"})
            out["deal"] = None if d is None else {**(d.get("properties") or {}), "linked": {
                k: len(v.get("results", [])) for k, v in (d.get("associations") or {}).items()}}
        return out

    def record(self, lid: str) -> dict:
        return self.db["leads"].get(lid) or {}

    def status(self) -> dict:
        leads = self.db["leads"].values()
        s = self.db.get("setup") or {}
        return {"configured": self.configured, "synced": sum(1 for r in leads if r.get("stamp") and not r.get("error")),
                "errors": sum(1 for r in leads if r.get("error")), "error": self.last_error,
                "pipeline": ("own" if s.get("pipeline") and s.get("pipeline") != "default" else "default") if s else None,
                "portal": s.get("portal"), "owner": s.get("owner"), "owner_note": s.get("owner_note")}


def _now() -> str:
    return _ts(None)


def _ts(at: str | None) -> str:
    """HubSpot's timestamp format: UTC, milliseconds, Z."""
    try:
        t = datetime.fromisoformat(at.replace("Z", "+00:00")) if at else datetime.now(timezone.utc)
    except ValueError:
        t = datetime.now(timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _summary(view: dict | None, label: str) -> str:
    v = view or {}
    parts = [f"Agent status: {label}."]
    if v.get("reply_note"):
        parts.append(f"Their latest reply: {v['reply_note']}")
    if v.get("slot", {}).get("label") and v.get("outcome") == "booked":
        parts.append(f"Intro call: {v['slot']['label']}. Meet: {(v.get('booking') or {}).get('meet') or '-'}")
    if v.get("handoff_reason"):
        parts.append(f"Needs you: {v['handoff_reason']}")
    if v.get("follow_up_at"):
        parts.append(f"Agent checks in again on {v['follow_up_at'][:10]}.")
    return " ".join(parts)
