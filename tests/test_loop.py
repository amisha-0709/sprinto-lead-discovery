import json

from sprinto_leads import config
from sprinto_leads.ats import board_api, fields_from_jobs, parse_board
from sprinto_leads.clean import clean_html
from sprinto_leads.contacts import email_for, pick, rung_of
from sprinto_leads.discovery import registrable, resolve, rubric1
from sprinto_leads.extract import validate
from sprinto_leads.research import research
from sprinto_leads.scoring import band, decided, score

from .fakes import FakeFetcher, FakeLLM, html, q

NEWS = {"round": "series b", "date": "2026-12-01T00:00:00+00:00", "headline": "Ledgerly raises $30M Series B",
        "url": "https://news.test/a"}


def company(domain="ledgerly.test", news=NEWS):
    return {"company": domain.split(".")[0].title(), "domain": domain, "news": news}


def test_quote_not_on_page_is_rejected():
    page = clean_html(html("We sell payroll software to finance teams."), "https://x.test/")
    raw = {"buyer": q("finance teams", "payroll software to finance teams"),
           "enterprise_customers": q(["Walmart"], "Trusted by Walmart")}  # invented by the model
    kept, rejected = validate(raw, ["buyer", "enterprise_customers"], page, "https://x.test/", "home")
    assert "buyer" in kept and "enterprise_customers" not in kept
    assert rejected[0]["field"] == "enterprise_customers"


def test_already_certified_short_circuits_without_spending_fetches():
    site = {"https://certco.test": html("Audit software for finance teams.", "SOC 2 Type II certified")}
    llm = FakeLLM({"home": {"certifications": q([{"name": "SOC 2", "status": "certified"}], "SOC 2 Type II certified"),
                            "sells_to_business": q(True, "Audit software for finance teams")}})
    lead = research(company("certco.test"), FakeFetcher(site), llm)
    assert lead["verdict"] == "disqualified" and "already certified" in lead["short_circuit"]
    assert lead["fetches_used"] == 0


def test_consumer_company_is_disqualified():
    site = {"https://snapfit.test": html("The fitness app for you and your friends.")}
    llm = FakeLLM({"home": {"sells_to_business": q(False, "fitness app for you and your friends")}})
    lead = research(company("snapfit.test"), FakeFetcher(site), llm)
    assert lead["verdict"] == "disqualified"


def test_loop_climbs_rungs_reads_job_board_and_respects_the_cap():
    gh = "https://boards.greenhouse.io/ledgerly"
    site = {
        "https://ledgerly.test": html("Spend management for mid-market finance teams.",
                                      links=[("/trust", "Trust"), ("/careers", "Careers"), ("/pricing", "Pricing")]),
        "https://ledgerly.test/trust": html("Our SOC 2 Type II audit is in progress, expected Q2."),
        "https://ledgerly.test/careers": html("Open roles", links=[(gh, "See all jobs")]),
        "https://boards-api.greenhouse.io/v1/boards/ledgerly/jobs?content=true": json.dumps({"jobs": [
            {"title": "GRC Manager", "content": "Own our SOC 2 program on AWS"},
            {"title": "Senior Backend Engineer", "content": "Kubernetes on AWS"},
            {"title": "Account Executive", "content": ""}, {"title": "SDR", "content": ""},
            {"title": "Product Designer", "content": ""}, {"title": "Data Engineer", "content": "Terraform"}]}),
        "https://ledgerly.test/pricing": html("Starter, Growth, and Enterprise with SSO and audit logs."),
    }
    llm = FakeLLM({
        "home": {"sells_to_business": q(True, "Spend management for mid-market finance teams"),
                 "buyer": q("mid-market finance teams", "mid-market finance teams")},
        "trust": {"certifications": q([{"name": "SOC 2", "status": "in_progress"}], "SOC 2 Type II audit is in progress")},
        "pricing": {"enterprise_tier": q(True, "Enterprise with SSO"), "security_features": q(["SSO", "audit logs"], "SSO and audit logs")},
    })
    fetcher = FakeFetcher(site)
    lead = research(company(), fetcher, llm)
    assert lead["fields"]["open_roles"]["value"] == 6           # counted by code from the job board
    assert lead["fields"]["compliance_roles"]["value"] == ["GRC Manager"]
    assert "AWS" in lead["fields"]["cloud_stack"]["value"]
    assert lead["fetches_used"] <= config.MAX_RESEARCH_FETCHES
    assert lead["verdict"] == "qualify", lead["score"]
    # 25 enterprise + 25 intent + 15 growth + 15 gap + 10 cloud = 90; regulated buyers not found
    assert lead["score"]["total"] == 90


def test_loop_stops_early_once_the_band_cannot_change():
    # best case cannot reach 40: no news, consumer-ish signals, everything negative after home+trust
    s = score({}, {"home", "trust", "careers", "pricing", "customers"}, {})
    assert decided(s) and band(s["total"]) == "drop"
    s2 = score({}, {"home"}, {})
    assert not decided(s2)  # unread pages could still add points


def test_unreachable_homepage_goes_to_a_human():
    lead = research(company("gone.test"), FakeFetcher({}), FakeLLM({}))
    assert lead["verdict"] == "unresolved"


def test_ladder_prefers_security_owner_and_never_picks_junior_ics():
    people = [
        {"name": "Ana Rao", "title": "Co-founder & CEO", "rung": rung_of("Co-founder & CEO")[0]},
        {"name": "Ben Ito", "title": "CTO", "rung": rung_of("CTO")[0]},
        {"name": "Cy Moss", "title": "Head of Security", "rung": rung_of("Head of Security")[0]},
    ]
    assert rung_of("Software Engineer") is None and rung_of("Security Analyst") is None
    best, alts, early = pick(people, headcount=200)
    assert best["name"] == "Cy Moss" and not early


def test_early_stage_rule_routes_to_cto_or_founder():
    people = [{"name": "Cy Moss", "title": "Head of Security", "rung": 1},
              {"name": "Ben Ito", "title": "CTO", "rung": 3}]
    best, _, early = pick(people, headcount=30)
    assert early and best["name"] == "Ben Ito"


def test_email_pattern_is_learned_from_the_site():
    person = {"name": "Cy Moss"}
    others = [{"name": "Ana Rao"}]
    e = email_for(person, ["ana.rao@ledgerly.test"], "ledgerly.test", others)
    assert e["address"] == "cy.moss@ledgerly.test" and e["confidence"] == "medium"
    e2 = email_for(person, [], "ledgerly.test", others)
    assert e2["address"] is None and "look it up" in e2["method"]      # never made up from the name


def test_rubric1_keeps_series_a_to_c_b2b_only():
    rows = [
        {"headline": "A", "is_funding_round": True, "company": "Ledgerly", "round": "series b", "b2b_software": True, "feed": "x", "date": "2026-12-01"},
        {"headline": "B", "is_funding_round": True, "company": "Snapfit", "round": "series a", "b2b_software": False, "feed": "x"},
        {"headline": "C", "is_funding_round": True, "company": "Bigco", "round": "series d+", "b2b_software": True, "feed": "x"},
        {"headline": "D", "is_funding_round": True, "company": "Ledgerly", "round": "series b", "b2b_software": True, "feed": "x", "date": "2026-11-01"},
    ]
    kept, dropped = rubric1(rows)
    assert [k["company"] for k in kept] == ["Ledgerly"] and kept[0]["date"] == "2026-12-01"
    assert len(dropped) == 2


def test_job_board_urls_and_domains():
    assert board_api("https://jobs.lever.co/acme/123")[1] == "https://api.lever.co/v0/postings/acme?mode=json"
    assert registrable("www.app.acme.co.uk") == "acme.co.uk" and registrable("WWW.Acme.io") == "acme.io"
    jobs = parse_board("lever", [{"text": "Compliance Lead", "descriptionPlain": "GCP"}])
    assert fields_from_jobs(jobs, "u")["compliance_roles"]["value"] == ["Compliance Lead"]


def test_contact_step_prefers_the_sites_team_link_and_learns_the_email_pattern():
    from sprinto_leads.contacts import find_contact
    site = {"https://acme.test": html("B2B billing.", links=[("/team", "Our team")]),
            "https://acme.test/team": html("Mira Shah, Head of Security. Press: ravi.kumar@acme.test")}
    people = {"https://acme.test/team": [{"name": "Mira Shah", "title": "Head of Security", "quote": "Mira Shah, Head of Security"},
                                         {"name": "Ravi Kumar", "title": "CEO", "quote": "ravi.kumar@acme.test"}]}
    fetcher = FakeFetcher(site)
    out = find_contact({"domain": "acme.test", "company": "Acme", "fields": {}, "news": {}}, fetcher, FakeLLM({}, people))
    assert out["contact"]["name"] == "Mira Shah" and out["contact_fetches"] == 1
    assert out["email"]["address"] == "mira.shah@acme.test" and out["email"]["confidence"] == "medium"


def test_guessed_paths_respect_the_per_question_limit():
    from sprinto_leads.research import find_page_url
    assert find_page_url("trust", [], "acme.test") == ["https://acme.test/trust"]
    assert len(find_page_url("careers", [], "acme.test", guesses=2)) == 2
    assert find_page_url("trust", [("https://trust.acme.test/", "Trust Center")], "acme.test") == ["https://trust.acme.test/"]


def test_score_ceiling_never_exceeds_100():
    for tried in (set(), {"home"}, {"home", "trust"}):
        s = score({}, tried, {})
        assert s["max"] <= 100 and s["min"] <= s["max"]


def test_a_news_site_is_never_taken_for_the_company_website():
    """Inc42 links a company's name to its own tag page; that once made inc42.com Prozo's website."""
    url = "https://inc42.com/buzz/prozo-raises"
    row = {"company": "Prozo", "headline": "Prozo raises Series B", "url": url, "source": "Inc42", "feed": "inc42"}
    tag = '<a href="https://inc42.com/tag/prozo/">Prozo</a>'
    page = lambda links: f"<html><body><article><p>{links} raised a Series B.</p></article></body></html>"
    home = {"https://inc42.com/": html("Prozo raises Series B")}

    linked = resolve(row, FakeFetcher({**home, url: page(tag + ' <a href="https://www.prozo.com/">Prozo</a>')}), FakeLLM({}))
    assert linked["domain"] == "prozo.com"

    class Guess:
        def json(self, *a, **k):
            return {"domains": ["inc42.com"]}
    assert resolve(row, FakeFetcher({**home, url: page(tag)}), Guess())["domain"] is None
