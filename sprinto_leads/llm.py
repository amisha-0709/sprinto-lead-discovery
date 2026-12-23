"""Claude client that returns parsed JSON and keeps a running cost.

Three routes, chosen in config.PROVIDER: the Claude API through the Anthropic SDK, Google's
Gemini API over REST, or OpenRouter's OpenAI-compatible endpoint.
"""
import json
import re
import threading
import time

import requests

from . import config


class LLMError(RuntimeError):
    pass


OVER = "today's AI spending limit is reached"


def account_problem(msg: str) -> str:
    """An error no retry can fix, in plain words: the account is out of budget or the key is wrong. "" for anything else."""
    m = msg.lower()
    if msg == OVER:
        return OVER
    if "usage limit" in m or "credit balance" in m or "insufficient credits" in m or "spending" in m or "quota" in m:
        return "the AI account has reached its usage limit"
    if "rejected the key" in m or "api key not valid" in m or "invalid api key" in m:
        return "the AI account's key was refused"
    return ""


class LLM:
    def __init__(self, provider: str | None = None, ledger=None):
        self.ledger, self._count_lock = ledger, threading.Lock()
        self.provider = provider or config.PROVIDER
        self.cost_usd = 0.0
        self.blocked = ""            # why the account cannot be used right now; cleared by the next answer
        self.calls = 0
        self._client = None
        self._gemini_alias = {}
        if self.provider == "anthropic":
            import anthropic
            self._anthropic = anthropic
            self._client = anthropic.Anthropic(api_key=config.ANTHROPIC_KEY or None, max_retries=3)

    def _spent(self, usd: float):
        """One answered call. Several replies and searches run at once, so the sum is locked."""
        with self._count_lock:
            self.calls += 1
            self.cost_usd += usd
        if self.ledger:
            self.ledger.add(usd)

    def _over(self) -> bool:
        t = self.ledger.today() if self.ledger else {"usd": self.cost_usd, "calls": self.calls}
        return t["usd"] >= config.MAX_USD_PER_DAY or t["calls"] >= config.MAX_CALLS_PER_DAY

    def json(self, prompt: str, system: str, model: str | None = None, max_tokens: int = 2000) -> dict | list:
        try:
            if self._over():                         # checked before every call, so a loop cannot run up a bill
                self.blocked = OVER
                raise LLMError(OVER)
            try:
                out = self._ask(prompt, system, model, max_tokens)
            except ValueError:                       # broken JSON is a one-off slip: ask once more
                out = self._ask(prompt, system, model, max_tokens)
        except LLMError as e:
            self.blocked = account_problem(str(e)) or self.blocked
            raise
        self.blocked = ""
        return out

    def awake(self) -> bool:
        """One tiny question: does the account answer? A refused call costs nothing."""
        try:
            self.json('Return {"ok": true}.', "Reply with JSON only.", model=config.MODEL_FAST, max_tokens=20)
        except (LLMError, ValueError):
            pass
        return not self.blocked

    def _ask(self, prompt, system, model, max_tokens):
        model = model or config.MODEL_SMART
        if self.provider == "anthropic":
            return parse_json(self._claude(prompt, system, model, max_tokens))
        if self.provider == "gemini":
            return parse_json(self._gemini(prompt, system, model, max_tokens))
        return self._openrouter(prompt, system, model, max_tokens)

    # --- Claude API ------------------------------------------------------------
    def _claude(self, prompt, system, model, max_tokens) -> str:
        a = self._anthropic
        # These models think adaptively by default; thinking tokens count against max_tokens,
        # so leave room above what the JSON answer itself needs.
        kwargs = dict(model=model, max_tokens=max(max_tokens, 1000) + 4000, system=system,
                      messages=[{"role": "user", "content": prompt}],
                      output_config={"effort": "low" if model == config.MODEL_FAST else "medium"})
        try:
            if model.startswith(("claude-sonnet-5-5", "claude-opus-5-5")):
                # On a safety decline the API retries the request on a fallback model itself.
                r = self._client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                      fallbacks="default", **kwargs)
            else:
                r = self._client.messages.create(**kwargs)
        except a.AuthenticationError as e:
            raise LLMError(f"Claude API rejected the key: {e.message}") from e
        except a.RateLimitError as e:
            raise LLMError("Claude API rate limit reached after retries") from e
        except a.APIStatusError as e:
            raise LLMError(f"Claude API error {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise LLMError(f"cannot reach the Claude API: {e}") from e
        inp, out = config.PRICES.get(r.model, config.PRICES.get(model, (0, 0)))
        self._spent((r.usage.input_tokens * inp + r.usage.output_tokens * out) / 1e6)
        if r.stop_reason == "refusal":
            raise LLMError("model declined the request")
        if r.stop_reason == "max_tokens":
            raise LLMError("model reply cut off at max_tokens")
        text = "".join(b.text for b in r.content if b.type == "text")
        if not text.strip():
            raise LLMError("empty model reply")
        return text

    # --- Gemini API --------------------------------------------------------------
    def _gemini(self, prompt, system, model, max_tokens) -> str:
        model = self._gemini_alias.get(model, model)
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            # Thinking tokens count against maxOutputTokens, so leave room above the answer.
            "generationConfig": {"maxOutputTokens": max(max_tokens, 1000) + 4000, "temperature": 0,
                                 "responseMimeType": "application/json"},
        }
        last = None
        for attempt in range(4):
            try:
                r = requests.post(f"{config.GEMINI_URL}/models/{model}:generateContent", json=body, timeout=180,
                                  headers={"x-goog-api-key": config.GEMINI_KEY, "Content-Type": "application/json"})
            except requests.RequestException as e:
                last = f"cannot reach the Gemini API: {e}"
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 404 and model not in self._gemini_alias.values():
                alt = self._gemini_pick(model)
                self._gemini_alias[model] = alt
                model = alt
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"Gemini API {r.status_code}"
                time.sleep(4 * (attempt + 1))
                continue
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code != 200:
                msg = (data.get("error") or {}).get("message") or r.text[:200]
                raise LLMError(f"Gemini API {r.status_code}: {msg}")
            self._spent(0.0)                                 # Gemini's reply names no price
            cand = (data.get("candidates") or [{}])[0]
            if cand.get("finishReason") == "MAX_TOKENS":
                raise LLMError("model reply cut off at max_tokens")
            if cand.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"):
                raise LLMError(f"Gemini declined the request ({cand['finishReason']})")
            text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
            if not text.strip():
                raise LLMError("empty model reply")
            return text
        raise LLMError(config.redact(f"Gemini call failed after retries: {last}"))

    def _gemini_pick(self, wanted: str) -> str:
        """The configured model is not offered to this key: use the newest model of the same kind."""
        r = requests.get(f"{config.GEMINI_URL}/models", params={"pageSize": 200}, timeout=30,
                         headers={"x-goog-api-key": config.GEMINI_KEY})
        if r.status_code != 200:
            raise LLMError(f"Gemini model {wanted} not found, and the model list failed ({r.status_code})")
        kind = "pro" if "pro" in wanted else "flash"
        names = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        ok = [n for n in names if n.startswith("gemini-") and kind in n
              and not re.search(r"lite|image|tts|audio|live|embed|exp|preview|thinking", n)]
        if not ok:
            raise LLMError(f"Gemini model {wanted} not found; set LEADS_MODEL_FAST/SMART to one of: {', '.join(names[:15])}")
        ver = lambda n: tuple(int(x) for x in re.findall(r"\d+", n.split("-")[1]))
        return max(ok, key=lambda n: (ver(n), -len(n)))

    # --- OpenRouter --------------------------------------------------------------
    def _openrouter(self, prompt, system, model, max_tokens):
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            # Every call here is structured extraction with the reasoning done in code. Reasoning models
            # (e.g. DeepSeek V4.1) otherwise spend the whole max_tokens thinking and return no content.
            "reasoning": {"enabled": False},
        }
        last = None
        for attempt in range(3):
            try:
                r = requests.post(
                    config.OPENROUTER_URL,
                    headers={"Authorization": f"Bearer {config.OPENROUTER_KEY}", "Content-Type": "application/json"},
                    json=body,
                    timeout=120,
                )
                data = r.json()
                if "error" in data:
                    if "reasoning" in body and "reasoning is mandatory" in str(data["error"]).lower():
                        # Some models (e.g. Claude Sonnet 5.5 via OpenRouter) can't turn reasoning off:
                        # let them think, with room for the answer on top, and retry at once.
                        body.pop("reasoning")
                        body["max_tokens"] = max_tokens + 1500
                        r = requests.post(config.OPENROUTER_URL, json=body, timeout=180,
                                          headers={"Authorization": f"Bearer {config.OPENROUTER_KEY}",
                                                   "Content-Type": "application/json"})
                        data = r.json()
                if "error" in data:
                    raise LLMError(str(data["error"]))
                self._spent(float((data.get("usage") or {}).get("cost") or 0))
                choice = data["choices"][0]
                content = choice["message"].get("content")
                if not isinstance(content, str) or not content.strip():
                    raise LLMError("empty model reply" + (" (hit max_tokens)" if choice.get("finish_reason") == "length" else ""))
                return parse_json(content)
            except (requests.RequestException, LLMError, ValueError, KeyError) as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise LLMError(config.redact(f"LLM call failed after retries: {last}"))


def parse_json(text: str):
    """Accept bare JSON or JSON inside a ```json fence."""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    text = text.strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise ValueError("no JSON in model reply")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj
