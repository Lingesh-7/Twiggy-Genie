"""LLM chain: OpenRouter (primary) -> Groq -> Gemini.

Used for intent extraction (text -> structured JSON, no side effects), so
falling back between providers can never double-execute a tool. Also used to
*word* already-decided replies from facts — the caller validates the output
and keeps the deterministic draft on any doubt.
If no key is configured or every provider fails, returns None and the agent
falls back to its deterministic rule parser.
"""

import json
import re

import httpx

from .config import settings


def _providers():
    ps = []
    if settings.openrouter_api_key:
        ps.append(("openrouter", "https://openrouter.ai/api/v1/chat/completions",
                   settings.openrouter_api_key, settings.openrouter_model))
    if settings.groq_api_key:
        ps.append(("groq", "https://api.groq.com/openai/v1/chat/completions",
                   settings.groq_api_key, settings.groq_model))
    if settings.gemini_api_key:
        ps.append(("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                   settings.gemini_api_key, settings.gemini_model))
    return ps


def extract_intent(text: str, profile: dict) -> dict | None:
    system = (
        "Extract food-ordering intent as JSON only, no prose. Fields: "
        "dish_keywords (list), cuisine (string|null), max_budget (number|null), "
        "max_eta_minutes (number|null), spice_min (0-5|null), quantity (int, default 1), "
        "meal (breakfast/lunch/dinner/dessert/snack|null), restaurant_name (string|null), "
        "is_vague (bool: true if no dish/cuisine/constraint given), "
        "wants_edit (bool), edit_text (string|null). "
        f"User profile: {json.dumps(profile)}"
    )
    for name, url, key, model in _providers():
        try:
            resp = httpx.post(url, timeout=20,
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                              json={"model": model, "temperature": 0,
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": text}]})
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", content, re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                parsed["_provider"] = name
                return parsed
        except Exception:
            continue
    return None


def word_reply(context: dict) -> str | None:
    """Reword a deterministic draft reply using only the given facts.

    Returns plain text or None. The caller validates prices/claims before
    using it; this function itself can never execute anything."""
    system = (
        "Rewrite the draft reply naturally and helpfully in 2-4 short sentences. "
        "Use ONLY facts from the context: never invent dish names, prices, restaurants "
        "or allergens, never say an order was placed unless the draft says so. "
        "Keep any ₹ prices exactly as in the draft. Reply with the rewritten text only, no markdown."
    )
    user_msg = json.dumps(context, default=str)
    for name, url, key, model in _providers():
        try:
            resp = httpx.post(url, timeout=20,
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                              json={"model": model, "temperature": 0.3,
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user_msg}]})
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"].strip()
            content = re.sub(r"^```(?:text)?\s*|\s*```$", "", content).strip()
            if content:
                return content
        except Exception:
            continue
    return None
