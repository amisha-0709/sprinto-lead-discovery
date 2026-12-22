"""The longer eval list: every case runs without tripping over itself, results survive a stop, and nothing is run twice."""
import json

from sprinto_leads import evals, suite


class Dummy:
    blocked = ""

    def __init__(self, stop_after=None):
        self.n, self.stop_after = 0, stop_after

    def json(self, prompt, system, model=None, max_tokens=0):
        self.n += 1
        if self.stop_after is not None and self.n > self.stop_after:
            self.blocked = "the AI account has reached its usage limit"
            raise RuntimeError(self.blocked)
        if system == evals.JUDGE:
            return {"pass": True, "why": "ok"}
        if "decide what" in system:
            offered = prompt.split("so far: ")[1].split("\n")[0]
            if "first time" in prompt or "works great" in prompt:
                return {"kind": "confirms", "slot": json.loads(offered)[0]["start"]}
            return {"kind": "interested"}
        if "GOAL" in prompt:
            return {"subject": "Re: x", "body": "Hi Mira, here are some times.", "unanswered": []}
        if "first-touch" in system:
            return {"subject": "Hello", "body": "Hi Priya, Northwind Pay news. " + "word " * 60}
        if "editor feedback" in system:
            return {"new": [{"rule": "Be short", "part": "ask"}]}
        return {}


def test_every_case_runs_once_and_is_kept(tmp_path):
    llm, path = Dummy(), tmp_path / "s.json"
    rep = suite.run(llm, path, log=lambda m: None)
    assert not rep["left"] and not [k for k, r in rep["results"].items() if r["got"].startswith("error:")]
    n = llm.n
    suite.run(llm, path, log=lambda m: None)
    assert llm.n == n
    suite.run(llm, path, names=["DRF-HL-10"], log=lambda m: None)
    assert json.loads(path.read_text())["DRF-HL-10"]["runs"] == 2


def test_an_account_that_runs_out_leaves_the_rest_for_later(tmp_path):
    rep = suite.run(Dummy(stop_after=10), tmp_path / "s.json", workers=1, log=lambda m: None)
    assert 0 < len(rep["results"]) < len(suite.CASES) and rep["left"]
    assert not suite.run(Dummy(), tmp_path / "s.json", log=lambda m: None)["left"]
