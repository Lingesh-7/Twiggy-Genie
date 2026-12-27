"""Stage B2: LLM provider fallback chain, forced.

Providers are stubbed at the httpx layer so the exact chain
OpenRouter -> Groq -> Gemini is exercised deterministically: first provider
down/garbage must fall through, all down must return None (deterministic
rule parser then takes over), and extraction must never touch state.
"""

from twiggy import llm


class _Resp:
    def __init__(self, content):
        self._content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def _providers(monkeypatch, names=("openrouter", "groq", "gemini")):
    monkeypatch.setattr(
        llm, "_providers",
        lambda: [(n, f"https://{n}.example/v1/chat", f"key-{n}", "model-x") for n in names])


def test_extract_falls_through_when_primary_raises(monkeypatch):
    _providers(monkeypatch)
    calls = []

    def fake_post(url, **kw):
        calls.append(url)
        if "openrouter" in url:
            raise RuntimeError("provider down")
        return _Resp('{"dish_keywords": ["dosa"], "is_vague": false}')

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    got = llm.extract_intent("dosa please", {})
    assert got is not None and got["_provider"] == "groq" and got["dish_keywords"] == ["dosa"]
    assert calls[0].startswith("https://openrouter")


def test_extract_falls_through_when_primary_returns_garbage(monkeypatch):
    _providers(monkeypatch)

    def fake_post(url, **kw):
        if "openrouter" in url:
            return _Resp("sure! here is your dosa, no json at all")
        return _Resp('{"dish_keywords": ["idli"], "is_vague": false}')

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    got = llm.extract_intent("idli please", {})
    assert got["_provider"] == "groq" and got["dish_keywords"] == ["idli"]


def test_extract_all_providers_down_returns_none(monkeypatch):
    _providers(monkeypatch)

    def boom(url, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(llm.httpx, "post", boom)
    assert llm.extract_intent("dosa", {}) is None  # caller falls back to rule parser


def test_word_reply_falls_through_to_last_provider(monkeypatch):
    _providers(monkeypatch)

    def fake_post(url, **kw):
        if "gemini" in url:
            return _Resp("Here is the reworded reply.")
        raise RuntimeError("down")

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    assert llm.word_reply({"draft": "x"}) == "Here is the reworded reply."


def test_extract_never_calls_twice_on_success(monkeypatch):
    _providers(monkeypatch)
    calls = []
    monkeypatch.setattr(llm.httpx, "post",
                        lambda url, **kw: calls.append(url) or _Resp('{"is_vague": true}'))
    got = llm.extract_intent("kuch batao", {})
    assert got["_provider"] == "openrouter"
    assert len(calls) == 1, "success on primary must not fan out to fallbacks (cost/latency)"
