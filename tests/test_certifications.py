"""'Already certified?' is Rubric 2's first gate: a badge on the company's own site must settle it."""
import json

import pytest

from sprinto_leads.extract import certs
from sprinto_leads.research import recheck, research
from sprinto_leads.review import Reviewer
from sprinto_leads.scoring import held_certs
from sprinto_leads.server import load

from .fakes import FakeFetcher, FakeLLM, html, q
from .test_loop import company


@pytest.mark.parametrize("name, quote, status", [
    ("SOC 2 Type II", "AICPA SOC 2 Type II", "certified"),                        # a bare badge
    ("ISO 27001", "GDPR compliance badge | ISO 27001 certification badge", "certified"),
    ("ISO/IEC 27001:2022", "certified to ISO/IEC 27001:2022 by SII", "certified"),
    ("SOC 2", "AICPA SOC Compliant", "certified"),
    ("SOC 2", "SOC 2 Type II audit is in progress", "in_progress"),
    ("GDPR", "GDPR | CCPA", "mentioned"),                                         # a law, not a certificate
    ("SOC 2", "We help you get SOC 2 faster", "mentioned"),                       # what the product does
    ("SOC 2", "SOC 2 ready templates", "mentioned"),
])
def test_status_of_a_quoted_certification(name, quote, status):
    assert certs([{"name": name, "status": "certified"}], quote) == [{"name": name, "status": status}]


def test_a_badge_on_the_homepage_stops_the_loop():
    site = {"https://certco.test": html("Spend software for finance teams.", "AICPA SOC 2 Type II")}
    llm = FakeLLM({"home": {"certifications": q([{"name": "SOC 2 Type II", "status": "certified"}], "AICPA SOC 2 Type II"),
                            "sells_to_business": q(True, "Spend software for finance teams")}})
    lead = research(company("certco.test"), FakeFetcher(site), llm)
    assert lead["verdict"] == "disqualified" and lead["fetches_used"] == 0


def saved(verdict="qualify", total=80, **kw):
    return {"company": "Acme", "domain": "acme.test", "verdict": verdict, "fields": {}, "pages": [], "rejected": [],
            "flags": [], "short_circuit": None, "contact": {"name": "Mira"}, **kw,
            "score": {"total": total, "min": total, "max": total,
                      "signals": [{"key": "cert_gap", "points": 15, "earned": True, "settled": False},
                                  {"key": "growth", "points": 15, "earned": True, "settled": True}]}}


BADGE = {"certifications": {"value": [{"name": "SOC 2", "status": "mentioned"}], "quote": "SOC 2 Type 2", "url": "acme.test"}}


def test_recheck_rules_out_a_saved_lead_and_leaves_the_input_alone():
    old = saved(fields=BADGE)
    before = json.dumps(old)
    new = recheck(old)
    assert new["verdict"] == "disqualified" and new["short_circuit"] == "already certified: SOC 2"
    assert new["score"]["total"] == 65 and held_certs(new["fields"])
    assert json.dumps(old) == before and recheck(new) == new


def test_recheck_reads_a_spelling_the_old_rule_threw_away():
    r = {"field": "certifications", "why": "quote does not name a certification", "url": "acme.test",
         "value": [{"name": "ISO/IEC 27001", "status": "certified"}], "quote": "certified to ISO/IEC 27001:2022"}
    assert recheck(saved(rejected=[r]))["verdict"] == "disqualified"


def test_an_unread_trust_center_is_never_auto_qualified():
    page = {"type": "trust", "url": "https://trust.acme.test", "ok": True}
    new = recheck(saved(pages=[page]))
    assert new["verdict"] == "review" and "check by hand" in new["flags"][0] and recheck(new) == new
    assert recheck(saved(pages=[{**page, "url": "https://acme.test/security"}]))["verdict"] == "qualify"


def test_the_dashboard_shows_todays_rules_without_rewriting_the_run(tmp_path):
    f = tmp_path / "leads.json"
    f.write_text(json.dumps({"leads": [saved(fields=BADGE), saved(domain="b.test")]}))
    raw = f.read_text()
    run, _, demo = load(tmp_path)
    assert [l["verdict"] for l in run["leads"]] == ["qualify", "disqualified"] and not demo and f.read_text() == raw


def test_a_ruled_out_company_cannot_be_emailed(tmp_path):
    rv = Reviewer(tmp_path, [recheck(saved(fields=BADGE))], None, read_only=True)
    rv.read_only = False
    rv.book.data["acme.test"] = {"versions": [], "status": "approved", "final": {"subject": "s", "body": "b"}}
    with pytest.raises(PermissionError, match="already certified"):
        rv.ready_to_send("acme.test", "mira@acme.test")


def test_the_funnel_keeps_an_email_sent_before_the_company_was_ruled_out():
    from datetime import datetime, timezone
    from sprinto_leads.metrics import compute
    lead = {**recheck(saved(fields=BADGE)), "email": {"address": "mira@acme.test"}}
    n = lambda status: {x["key"]: x["n"] for x in compute(
        {"leads": [lead]}, {"acme.test": {"status": status, "versions": [{}], "reply_status": "interested"}}, {}, [],
        datetime.now(timezone.utc))["funnel"]}
    assert [n("sent")[k] for k in ("fit", "email", "sent", "replied")] == [1, 1, 1, 1]
    assert [n("approved")[k] for k in ("fit", "email", "approved", "sent")] == [0, 0, 0, 0]
