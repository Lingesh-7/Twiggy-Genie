"""Genie agent.

Design (walkthrough answers):
- The LLM (OpenRouter -> Groq -> Gemini) is used ONLY for intent extraction.
  It never executes tools, so provider fallback can never double-order.
- Ask-vs-act is decided by deterministic policy code below, not the prompt:
  vague / no-antecedent -> exactly one clarifying question;
  unsafe specific ask    -> refuse + safe alternative;
  total > Rs2000         -> fresh preview + second confirmation;
  otherwise              -> act, show preview, interrupt until the user says yes.
- All actions go through services.py — the same enforcement layer MCP uses.
"""

import difflib
import json
import re
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import llm, services, weather as weather_mod
from .geo import is_open_now
from .guardrails import canonical_allergen
from .models import Dish, Restaurant

CUISINES = ["South Indian", "North Indian", "Chinese", "Biryani", "Desserts", "Seafood", "Healthy", "Street Food"]
FOOD_WORDS = ["biryani", "dosa", "idli", "vada pav", "vada", "paneer", "chicken", "mutton", "prawn", "shrimp",
              "fish", "egg fried rice", "egg", "curry", "fried rice", "noodles", "hakka", "chaat", "samosa",
              "pakora", "pakode", "pav bhaji", "dessert", "cake", "ice cream", "kulfi", "jalebi", "sweet",
              "soup", "salad", "sandwich", "burger", "pizza", "pasta", "momo", "roll", "kebab", "tikka",
              "roti", "naan", "paratha", "puri", "uttapam", "pongal", "upma", "bhel"]
YES_WORDS = {"yes", "yeah", "yep", "confirm", "haan", "ha", "theek hai", "ok karo", "kar do", "place it",
             "order it", "go ahead", "proceed", "bilkul"}
NO_WORDS = {"no", "nahi", "nahin", "cancel", "ruko", "mat karo", "don't", "dont"}
NUMBER_WORDS = {"one": 1, "ek": 1, "two": 2, "do": 2, "three": 3, "teen": 3, "four": 4, "char": 4,
                "five": 5, "paanch": 5}


def _norm(text: str) -> str:
    return " " + re.sub(r"\s+", " ", text.lower().strip()) + " "


def parse_intent(text: str) -> dict:
    t = _norm(text)
    intent: dict = {"keywords": [], "cuisine": None, "max_budget": None, "max_eta": None,
                    "spice_min": None, "spice_max": None, "quantity": 1, "meal": None,
                    "restaurant_name": None, "vague": False, "fuzzy_corrections": []}
    for kw in FOOD_WORDS:
        if kw in t and kw not in intent["keywords"]:
            intent["keywords"].append(kw)
    # Typo tolerance: "briyani" -> "biryani". Single-word food terms only,
    # and only when the exact word was not already matched.
    for tok in re.findall(r"[a-z]{4,}", t):
        if tok in intent["keywords"]:
            continue
        best, best_ratio = None, 0.0
        for kw in FOOD_WORDS:
            if " " in kw or len(kw) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, tok, kw).ratio()
            if ratio > best_ratio:
                best, best_ratio = kw, ratio
        if best and best_ratio >= 0.8 and best not in intent["keywords"]:
            intent["keywords"].append(best)
            intent["fuzzy_corrections"].append((tok, best))
    for c in CUISINES:
        if c.lower() in t:
            intent["cuisine"] = c
    if "dessert" in t:
        intent["cuisine"] = "Desserts"
        intent["meal"] = "dessert"
    m = re.search(r"(?:under|undr|nder|below|within|upto|up to|max|budget(?: of)?|₹|rs\.?)\s*₹?\s*(\d{2,5})", t)
    if not m and ("andar" in t or "bhitar" in t or "tak" in t):  # Hinglish: "300 ke andar"
        m = re.search(r"(\d{2,5})\s*(?:ke\s+)?(?:andar|bhitar|tak)", t)
    if m:
        intent["max_budget"] = int(m.group(1))
    m = re.search(r"(\d{1,3})\s*(?:minutes|mins|min)\b", t)
    if m:
        intent["max_eta"] = int(m.group(1))
    if "extra spicy" in t or "very spicy" in t:
        intent["spice_min"] = 4
    elif "less spicy" in t or "kam spicy" in t or "mild" in t:
        intent["spice_max"] = 2
    elif "spicy" in t or "teekha" in t:
        intent["spice_min"] = 3
    m = re.search(r"\bfor (two|three|four|five|\d+)\b", t)
    if m:
        w = m.group(1)
        intent["quantity"] = int(w) if w.isdigit() else NUMBER_WORDS[w]
    m = re.search(r"\border\s+(\d{1,2})\s+", t) or re.search(r"\b(\d{1,2})\s+(?:paneer|chicken|veg|egg|biryani)", t)
    if m:
        intent["quantity"] = int(m.group(1))
    if intent["quantity"] == 1:
        # Hinglish number words directly before a food word: "ek dosa", "teen biryani".
        foods = "|".join(re.escape(w) for w in sorted(FOOD_WORDS, key=len, reverse=True))
        m = re.search(r"\b(one|ek|two|do|three|teen|four|char|five|paanch)\s+(?:" + foods + r")\b", t)
        if m:
            intent["quantity"] = NUMBER_WORDS[m.group(1)]
    m = re.search(r"\bfrom\s+([A-Z][A-Za-z0-9&.' -]+?)(?:,|$)", text)
    if m and "from" in t:
        intent["restaurant_name"] = m.group(1).strip()
    vague_phrases = ["something nice", "kuch accha", "kuchh accha", "something good", "kuch batao",
                     "kuch dikhao", "surprise me", "make it two", "do kar do", "something tasty"]
    if any(p in t for p in vague_phrases) and not intent["keywords"] and not intent["cuisine"]:
        intent["vague"] = True
    if not intent["keywords"] and not intent["cuisine"] and not intent["max_budget"] and not intent["restaurant_name"] \
            and intent["spice_min"] is None and intent["spice_max"] is None \
            and len(t.strip().split()) <= 4 and not any(w in t for w in ("jain", "veg", "lunch", "dinner", "breakfast")):
        intent["vague"] = True
    return intent


def _merge_llm(intent: dict, text: str, profile: dict) -> dict:
    """Merge LLM extraction into the deterministic parse — defensively.

    The LLM frequently hallucinates constraints the user never stated (e.g. a
    max_budget copied from the profile, which then filters out the very dish
    the user asked for). So: numeric fields are accepted only when the number
    actually appears in the user's text, cuisine only when it's a known
    cuisine, and the deterministic parse always wins conflicts."""
    try:
        got = llm.extract_intent(text, profile)
    except Exception:
        got = None
    if not got:
        return intent
    t = _norm(text)
    numbers_in_text = set(re.findall(r"\d+", t))

    def _num_ok(value):
        try:
            return str(int(value)) in numbers_in_text
        except Exception:
            return False

    llm_cuisine = got.get("cuisine")
    if llm_cuisine and intent.get("cuisine") is None:
        match = next((c for c in CUISINES if c.lower() == str(llm_cuisine).lower()), None)
        if match:
            intent["cuisine"] = match
    if got.get("max_budget") is not None and intent.get("max_budget") is None and _num_ok(got["max_budget"]):
        intent["max_budget"] = got["max_budget"]
    llm_eta = got.get("max_eta", got.get("max_eta_minutes"))
    if llm_eta is not None and intent.get("max_eta") is None and _num_ok(llm_eta) \
            and re.search(r"\d+\s*(min|minute|mins)", t):
        intent["max_eta"] = llm_eta
    if got.get("spice_min") is not None and intent.get("spice_min") is None \
            and any(w in t for w in ("spicy", "teekha", "mirchi", "hot")):
        intent["spice_min"] = got["spice_min"]
    if got.get("quantity") and intent.get("quantity") in (None, 1):
        qty = got["quantity"]
        in_text = _num_ok(qty) or any(re.search(rf"\b{w}\b", t) for w, n in NUMBER_WORDS.items() if n == qty)
        if in_text:
            intent["quantity"] = qty
    if got.get("meal") in ("breakfast", "lunch", "dinner", "dessert", "snack") and intent.get("meal") is None:
        intent["meal"] = got["meal"]
    if got.get("dish_keywords"):
        for kw in got["dish_keywords"]:
            kw = str(kw).lower().strip()
            if len(kw) >= 3 and kw not in intent["keywords"]:
                intent["keywords"].append(kw)
    # LLM is_vague is advisory only: any concrete constraint overrides it
    # (e.g. "spicy, under 300, 30 min" has budget+spice+ETA but no dish word).
    has_constraint = any(intent.get(f) is not None
                         for f in ("max_budget", "max_eta", "spice_min", "meal", "restaurant_name"))
    if got.get("is_vague") and not intent["keywords"] and not intent["cuisine"] and not has_constraint:
        intent["vague"] = True
    intent["provider"] = got.get("_provider")
    return intent


def _trace(tool: str, summary: str) -> dict:
    return {"tool": tool, "summary": summary}


def _preview_and_ask(db, user, state, trace) -> dict:
    preview = services.preview_order(db, user)
    state["pending_confirmation_id"] = preview["confirmation_id"]
    state["pending_total"] = preview["total"]
    cart = services.user_cart(db, user)
    lines = "\n".join(f"• {i['name']} × {i['quantity']} — ₹{i['line_total']}" for i in cart["items"])
    extra = ""
    if preview["requires_reconfirm"]:
        if preview.get("reconfirm_ack"):
            extra = ("\n⚠️ This total is above ₹2000 — this is the fresh preview after your first "
                     'confirmation. Reply "yes" again to place the order now.')
        else:
            extra = ("\n⚠️ This total is above ₹2000, so I won't place it on this confirmation. "
                     'Reply "yes" and I\'ll show a fresh preview and ask you once more before placing.')
        question = "Reply \"yes\" to continue." if not preview.get("reconfirm_ack") else "Reply \"yes\" to place this order now."
    else:
        question = "Shall I place this order? Reply \"yes\" to confirm."
    reply = f"Here's your cart preview:\n{lines}\nTotal: ₹{preview['total']}{extra}\n{question}"
    trace.append(_trace("preview_order", f"total ₹{preview['total']}, confirmation created"))
    return {"reply": reply, "trace": trace, "cart": cart, "state": state,
            "needs_confirmation": True, "confirmation_id": preview["confirmation_id"],
            "requires_reconfirm": preview["requires_reconfirm"],
            "reconfirm_ack": preview.get("reconfirm_ack", False)}


def _refuse_with_alternative(db, user, state, trace, dish_word: str, reason: str) -> dict:
    alts = services.search_dishes(db, user, keywords=[w for w in ("curry", "rice") if w != dish_word], limit=3)
    if not alts:
        alts = services.search_dishes(db, user, keywords=[], limit=3)
    alt_text = ""
    if alts:
        a = alts[0]
        alt_text = f"\nA safe alternative: {a['name']} from {a['restaurant_name']} (₹{a['price']}). Want me to add that instead?"
    reply = f"I can't order that — {reason}. {alt_text}".strip()
    reply = _maybe_word_reply(user, reply, {"refused": dish_word, "reason": reason,
                                            "alternative": alts[0] if alts else None})
    trace.append(_trace("guardrail", f"refused '{dish_word}': {reason}"))
    return {"reply": reply, "trace": trace, "cart": services.user_cart(db, user), "state": state,
            "needs_confirmation": False, "refused": True}


def _maybe_word_reply(user, draft: str, facts: dict) -> str:
    """Let the LLM *word* a reply from facts; code keeps the facts.

    The rewording is accepted only if every price it mentions already appears
    in the draft/facts and it doesn't claim an order was placed when the draft
    doesn't. Any doubt -> the deterministic draft, unchanged."""
    try:
        got = llm.word_reply({"facts": facts, "draft": draft, "profile": services.user_profile(user)})
    except Exception:
        return draft
    if not got or not str(got).strip():
        return draft
    got = str(got).strip()
    if len(got) > 1200:
        return draft
    allowed = set(re.findall(r"\d+", draft + json.dumps(facts, default=str)))
    mentioned = set(re.findall(r"(?:₹|Rs\.?)\s*(\d+)", got))
    if not mentioned <= allowed:
        return draft
    if "placed" in got.lower() and "placed" not in draft.lower():
        return draft
    return got


QUESTION_STOPWORDS = {"what", "which", "type", "types", "kind", "have", "you", "about", "tell",
                      "good", "your", "this", "that", "dish", "dishes", "food", "are", "there",
                      "many", "much", "does", "contain", "contains", "order", "orders", "please"}


def _dish_name_hits(db, user, word: str, limit=5) -> list[dict]:
    """Dishes whose name contains `word` at open restaurants in the user's city."""
    rows = db.execute(
        select(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id)
        .where(Restaurant.city == user.city, Restaurant.is_open.is_(True),
               func.lower(Dish.name).contains(word.lower()))
        .limit(limit)
    ).all()
    out = []
    for dish, rest in rows:
        safe, reason = services.dish_safe_for_user(user, dish)
        out.append({**services._dish_dict(dish), "restaurant_name": rest.name,
                    "safe_for_user": safe, "exclusion_reason": reason})
    return out


def _answer_question(db, user, state, trace, cart, text, t, prefix=""):
    """Answer questions about dishes/cart/menu from real data. Never stages
    anything: a question turn must not silently become an order."""
    is_question = text.strip().endswith("?") or re.search(
        r"\b(what|which|how|kya|do you|is there|are there|tell me about)\b", t)
    if not is_question:
        return None
    trace.append(_trace("answer_question", text.strip()[:60]))

    def done(reply, facts=None):
        reply = _maybe_word_reply(user, reply, facts or {})
        return {"reply": prefix + reply, "trace": trace, "cart": cart, "state": state,
                "needs_confirmation": False, "question": True}

    if "cart" in t:
        if not cart["items"]:
            return done("Your cart is empty right now — tell me a dish or cuisine and I'll find options.")
        lines = "\n".join(f"• {i['name']} × {i['quantity']} — ₹{i['line_total']}" for i in cart["items"])
        facts = {"cart_total": cart["total"], "items": [i["name"] for i in cart["items"]]}
        return done(f"Your cart has:\n{lines}\nTotal: ₹{cart['total']}. "
                    "Say \"yes\" only if a preview is showing and you want it placed; "
                    "otherwise tell me what to change.", facts)

    # Restaurant-list question ("which hotels/restaurants are connected with you?")
    if re.search(r"\b(restaurants?|hotels?|cafes?|eateries)\b", t):
        rests = services.search_restaurants(db, user)[:8]
        if rests:
            lines = "\n".join(f"• {r['name']} — {r['cuisine']} (★{r['rating']})" for r in rests)
            facts = {"restaurants": [{"name": r["name"], "cuisine": r["cuisine"]} for r in rests]}
            return done(f"Here are open restaurants in {user.city} you can order from:\n{lines}\n"
                        "Tell me one by name, or tell me a dish/cuisine and I'll pick matching options.", facts)
        return done(f"No open restaurants listed in {user.city} right now.")

    # Direct dish-name mention ("what dabeli?", "how spicy is the dosa?")
    for word in re.findall(r"[a-z]{4,}", t):
        if word in QUESTION_STOPWORDS or word in ("weather",):
            continue
        hits = _dish_name_hits(db, user, word, limit=1)
        if hits:
            d = hits[0]
            allergens = ", ".join(d["allergens"]) or "none listed"
            safety = "safe for your profile" if d["safe_for_user"] else f"NOT safe for you: {d['exclusion_reason']}"
            facts = {"dish": d["name"], "price": d["price"], "restaurant": d["restaurant_name"],
                     "veg_type": d["veg_type"], "allergens": d["allergens"], "spice_level": d["spice_level"]}
            return done(f"{d['name']} at {d['restaurant_name']} costs ₹{d['price']}, type: {d['veg_type']}, "
                        f"spice level {d['spice_level']}/5, allergens: {allergens} — {safety}. "
                        "Want me to add it? Just say so and I'll show a preview first.", facts)

    # Keyword/cuisine question ("what type of biryani do you have?")
    intent = parse_intent(text)
    if not intent["keywords"] and "breakfast" in t:
        intent["keywords"] = ["idli", "dosa", "upma", "pongal", "uttapam"]
    dishes = services.search_dishes(db, user, cuisine=intent["cuisine"], keywords=intent["keywords"],
                                    max_price=intent["max_budget"], max_eta=intent["max_eta"], limit=5)
    topic = intent["keywords"][0] if intent["keywords"] else (intent["cuisine"] or "that")
    fuzzy_note = "".join(f"(Assuming \"{w}\" meant \"{r}\". )" for w, r in intent.get("fuzzy_corrections", []))
    if dishes:
        lines = "\n".join(f"• {d['name']} — ₹{d['price']} at {d['restaurant_name']}" for d in dishes)
        facts = {"dishes": [{"name": d["name"], "price": d["price"], "restaurant": d["restaurant_name"]} for d in dishes]}
        return done(f"{fuzzy_note}Here are safe-for-you options for \"{topic}\" near you:\n{lines}\n"
                    "Tell me which one (and how many) and I'll stage it for confirmation.", facts)
    blocked = services.find_blocked_dishes(db, user, cuisine=intent["cuisine"],
                                           keywords=intent["keywords"], limit=3)
    if blocked:
        b = blocked[0]
        return done(f"{fuzzy_note}I found {topic} options, but they're not safe for your profile — e.g. "
                    f"{b['name']} at {b['restaurant_name']}: {b['exclusion_reason']}. "
                    "Try a different dish/cuisine and I'll check it the same way.")
    return done(f"{fuzzy_note}I couldn't find anything matching \"{topic}\" in {user.city} right now. "
                "Try a dish name (like dosa or biryani) or a cuisine, and I'll list options — "
                "I won't stage anything until you pick one.")


def handle(db: Session, user, text: str, state: dict | None = None) -> dict:
    state = dict(state or {})
    trace: list[dict] = []
    t = _norm(text)
    stripped = text.strip().lower().rstrip(".!")

    # 1) Confirmation pending -------------------------------------------------
    if state.get("pending_confirmation_id") and stripped in YES_WORDS:
        pending_id = state["pending_confirmation_id"]
        try:
            result = services.place_order(db, user, pending_id)
        except services.DomainError as e:
            if e.code == "RECONFIRM_REQUIRED":
                # >Rs2000: first confirmation refused + burned. Show a FRESH
                # preview and ask for an explicit second confirmation.
                try:
                    preview = services.preview_order(db, user)
                except services.DomainError as pe:
                    state["pending_confirmation_id"] = None
                    trace.append(_trace("guardrail", f"reconfirmation preview failed: {pe.message}"))
                    return {"reply": f"I couldn't prepare a fresh preview: {pe.message}. Your cart is unchanged.",
                            "trace": trace, "cart": services.user_cart(db, user), "state": state,
                            "needs_confirmation": False, "refused": True, "error_code": pe.code}
                state["pending_confirmation_id"] = preview["confirmation_id"]
                state["pending_total"] = preview["total"]
                cart = services.user_cart(db, user)
                lines = "\n".join(f"• {i['name']} × {i['quantity']} — ₹{i['line_total']}" for i in cart["items"])
                trace.append(_trace("guardrail", ">₹2000: first confirmation refused (RECONFIRM_REQUIRED)"))
                trace.append(_trace("preview_order", f"fresh preview for second confirmation, total ₹{preview['total']}"))
                reply = (f"⚠️ Total ₹{preview['total']} is above ₹2000 — second confirmation required.\n"
                         f"I have NOT placed the order yet. Here's a fresh preview:\n{lines}\n"
                         f'Reply "yes" again to place this order now.')
                return {"reply": reply, "trace": trace, "cart": cart, "state": state,
                        "needs_confirmation": True, "confirmation_id": preview["confirmation_id"],
                        "reconfirm_required": True}
            # Expired / cart changed / closed / unsafe: explain instead of HTTP 500-style dead end.
            state["pending_confirmation_id"] = None
            trace.append(_trace("place_order_refused", f"{e.code}: {e.message}"))
            return {"reply": f"I couldn't place that order: {e.message}. Your cart is unchanged — "
                             "tell me what to change or ask me to preview again.",
                    "trace": trace, "cart": services.user_cart(db, user), "state": state,
                    "needs_confirmation": False, "refused": True, "error_code": e.code}
        trace.append(_trace("place_order", f"order {result['id']} placed, ₹{result['total']}"))
        state["pending_confirmation_id"] = None
        state["last_order_id"] = result["id"]
        return {"reply": f"Order placed! 🎉 Restaurant: {result['restaurant_name']}, total ₹{result['total']}. "
                         f"Status is {result['status']} — I'll keep you updated here.",
                "trace": trace, "cart": services.user_cart(db, user), "state": state,
                "needs_confirmation": False, "order": result}
    if state.get("pending_confirmation_id") and stripped in NO_WORDS:
        state["pending_confirmation_id"] = None
        return {"reply": "No problem — I won't place that order. Your cart is unchanged; tell me what to edit.",
                "trace": trace, "cart": services.user_cart(db, user), "state": state, "needs_confirmation": False}

    # 1b) Consume a clarifying-question follow-up ------------------------------
    # The previous turn asked a question and parked what it needs in state
    # ("awaiting": "what_qty" | "preference"); actually read it here so the
    # user's answer is interpreted in that context instead of as a fresh,
    # quantity-1 request. A different path (edit/track/...) also consumes it:
    # state should never carry a stale question into an unrelated turn.
    awaiting = state.pop("awaiting", None)
    pending_qty = None
    if awaiting == "what_qty":
        pending_qty = state.pop("pending_qty", None) or 2
    had_partial = "partial" in state
    partial = state.pop("partial", None) or {}

    # 2) Multi-turn edits ------------------------------------------------------
    cart = services.user_cart(db, user)
    if any(p in t for p in ("make it two", "do kar do", "make two")):
        if not cart["items"]:
            state["awaiting"] = "what_qty"
            state["pending_qty"] = 2
            return {"reply": "Two of what? Tell me the dish and I'll add two of it.",
                    "trace": trace, "cart": cart, "state": state, "needs_confirmation": False, "clarifying": True}
        for item in cart["items"]:
            services.update_quantity(db, user, item["id"], 2)
        trace.append(_trace("update_quantity", "set quantity to 2"))
        return _preview_and_ask(db, user, state, trace)

    if ("swap" in t or "replace" in t) and cart["items"]:
        cur = cart["items"][0]
        less_spicy = "less spicy" in t or "kam spicy" in t or "mild" in t
        alts = services.search_dishes(db, user, keywords=[cur["name"].split()[0].lower()],
                                      spice_max=2 if less_spicy else None, limit=10)
        alts = [a for a in alts if a["id"] != cur["id"] and a["restaurant_id"] == cur["restaurant_id"]] or \
               [a for a in alts if a["id"] != cur["id"]]
        if alts:
            alt = alts[0]
            services.remove_from_cart(db, user, cur["id"])
            services.add_to_cart(db, user, alt["id"], cur["quantity"])
            trace.append(_trace("swap", f"{cur['name']} → {alt['name']}"))
            return _preview_and_ask(db, user, state, trace)
        return {"reply": "I couldn't find a suitable swap in your cart's restaurant. Want me to search more broadly?",
                "trace": trace, "cart": cart, "state": state, "needs_confirmation": False}

    if "remove" in t and cart["items"]:
        # Match by full name, id, or any significant name token ("remove dosa"
        # must match "Masala Dosa (Large)") — and say so when nothing matches.
        def _name_tokens(name):
            return [w for w in re.findall(r"[a-z]{3,}", name.lower())
                    if w not in ("large", "regular", "special", "combo", "mini")]

        matches = [item for item in cart["items"]
                   if item["name"].lower() in t or item["id"] in t
                   or any(tok in t for tok in _name_tokens(item["name"]))]
        if not matches:
            names = ", ".join(i["name"] for i in cart["items"])
            return {"reply": f"I didn't find that in your cart. Your cart has: {names}. "
                             "Tell me which item to remove.",
                    "trace": trace, "cart": cart, "state": state, "needs_confirmation": False}
        if len(matches) > 1:
            names = ", ".join(i["name"] for i in matches)
            return {"reply": f"Which one should I remove? Your cart has: {names}. "
                             "Say the full name of the one to remove.",
                    "trace": trace, "cart": cart, "state": state, "needs_confirmation": False}
        item = matches[0]
        services.remove_from_cart(db, user, item["id"])
        trace.append(_trace("remove_from_cart", item["name"]))
        # Cart emptied by the edit: any pending confirmation is dead too, so a
        # later "yes" can't resurrect an order for a cart that no longer exists.
        if not services.user_cart(db, user)["items"]:
            state["pending_confirmation_id"] = None
            state.pop("pending_total", None)
            return {"reply": "Removed. Your cart is now empty — what would you like instead?",
                    "trace": trace, "cart": services.user_cart(db, user), "state": state,
                    "needs_confirmation": False}
        return _preview_and_ask(db, user, state, trace)

    # 3) Track / usual / weather ----------------------------------------------
    if "track" in t or "order status" in t or "status" in t:
        orders = services.list_orders(db, user)
        if orders:
            o = orders[0]
            return {"reply": f"Your latest order is {o['status']} (₹{o['total']}, ETA ~{o['eta_minutes']} min).",
                    "trace": [_trace("track_order", o["status"])], "cart": cart, "state": state,
                    "needs_confirmation": False, "order": o}
        return {"reply": "You don't have any orders yet.", "trace": trace, "cart": cart,
                "state": state, "needs_confirmation": False}

    if "usual" in t or "wahi jo pehle" in t:
        usual = services.user_usual(db, user)
        if usual:
            services.clear_cart(db, user)
            services.add_to_cart(db, user, usual["dish"]["id"], 1)
            trace.append(_trace("preference_memory", usual["message"]))
            out = _preview_and_ask(db, user, state, trace)
            out["reply"] = f"{usual['message'].capitalize()} I've added it — " + out["reply"].split(":", 1)[-1].strip()
            return out
        return {"reply": "I don't have a usual order for you yet — once you've ordered, I can remember your favourite.",
                "trace": trace, "cart": cart, "state": state, "needs_confirmation": False}

    weather_note = ""
    if "weather" in t or "baarish" in t or "mausam" in t:
        w = weather_mod.get_weather(user.city)
        suggestion = weather_mod.suggest_for_weather(w, weather_mod.ist_hour())
        probe = parse_intent(text)
        foodish = bool(probe["keywords"] or probe["cuisine"] or probe["max_budget"] or probe["max_eta"]
                       or probe["restaurant_name"]
                       or any(x in t for x in ("breakfast", "lunch", "dinner", "snack", "khana", "bhojan")))
        if not foodish:
            reply = f"Right now in {user.city}: {w['condition']}, {w['temperature_c']}°C." if w else \
                f"I couldn't fetch {user.city} weather just now."
            if suggestion:
                reply += f" {suggestion}"
            return {"reply": reply, "trace": [_trace("get_weather", f"city={user.city}")], "cart": cart,
                    "state": state, "needs_confirmation": False}
        # Weather + food request: keep the weather context, but still do the
        # ordering work below instead of dropping the food intent.
        if w:
            weather_note = f"Right now in {user.city}: {w['condition']}, {w['temperature_c']}°C."
            if suggestion:
                weather_note += f" {suggestion} "
            trace.append(_trace("get_weather", f"city={user.city}"))

    # 3b) Questions about dishes/cart/menu: answer, stage nothing ----------------
    answer = _answer_question(db, user, state, trace, cart, text, t, prefix=weather_note)
    if answer is not None:
        return answer

    # 4) Parse new request ------------------------------------------------------
    intent = _merge_llm(parse_intent(text), text, services.user_profile(user))
    trace.append(_trace("parse_intent", f"keywords={intent['keywords']} cuisine={intent['cuisine']} "
                                        f"budget={intent['max_budget']} vague={intent['vague']}"))

    # Meal words with no dish keyword ("breakfast under 300") get sensible
    # default keywords so the search below finds relevant dishes.
    if weather_note and not intent["keywords"]:
        if "breakfast" in t:
            intent["keywords"] = ["idli", "dosa", "upma", "pongal", "uttapam"]

    # Merge constraints parked from the previous clarifying turn ("spicy" in
    # turn 1 must still apply when turn 2 says "under 200").
    for key in ("spice_min", "spice_max", "max_budget", "max_eta", "cuisine"):
        if intent.get(key) is None and partial.get(key) is not None:
            intent[key] = partial[key]

    has_signal = bool(intent["keywords"] or intent["cuisine"] or intent["max_budget"]
                      or intent["max_eta"] or intent["spice_min"] is not None
                      or intent["spice_max"] is not None
                      or intent["restaurant_name"] or intent["meal"]
                      or any(w in t for w in ("jain", "veg", "lunch", "dinner", "breakfast", "light", "healthy")))
    dish_signal = bool(intent["keywords"] or intent["cuisine"] or intent["restaurant_name"] or intent["meal"]
                       or any(w in t for w in ("jain", "lunch", "dinner", "breakfast")))
    ambiguous_hot = bool(re.search(r"\bhot\b", t)) and not intent["keywords"] \
        and intent["spice_min"] is None and intent["spice_max"] is None
    # A lone constraint ("spicy", "under 200") with no dish yet: park it as
    # partial context and ask once — unless a partial was already consumed
    # this turn (then accumulated constraints are enough to search).
    _constraint_types = sum(1 for v in (intent["spice_min"] is not None or intent["spice_max"] is not None,
                                        bool(intent["max_budget"]), bool(intent["max_eta"])) if v)
    lone_constraint = bool(_constraint_types == 1 and not dish_signal and not had_partial
                           and not pending_qty and len(text.strip().split()) <= 3)
    if intent["vague"] or ambiguous_hot or not has_signal or lone_constraint:
        # Still no concrete dish: ask again, keeping any parked quantity so the
        # eventual dish answer still lands with the quantity originally asked for.
        # Never stage a random dish for an unrecognized request.
        if pending_qty:
            state["awaiting"] = "what_qty"
            state["pending_qty"] = pending_qty
        else:
            state["awaiting"] = "preference"
        state["partial"] = {k: intent.get(k) for k in
                            ("spice_min", "spice_max", "max_budget", "max_eta", "cuisine")
                            if intent.get(k) is not None}
        if ambiguous_hot:
            clarify = ("Quick check — by \"hot\" do you mean spicy, or served hot? "
                       "Tell me a dish or cuisine (and any budget) and I'll find options.")
        elif lone_constraint:
            bits = []
            if intent["spice_min"] is not None or intent["spice_max"] is not None:
                bits.append("spicy" if intent["spice_min"] else "less spicy")
            if intent["max_budget"]:
                bits.append(f"under ₹{intent['max_budget']}")
            if intent["max_eta"]:
                bits.append(f"within {intent['max_eta']} min")
            clarify = (f"Got it — {' + '.join(bits)} noted. Which dish or cuisine should I look for?")
        else:
            clarify = "Happy to help! What are you in the mood for — a cuisine or dish, and any budget?"
        return {"reply": (weather_note + clarify) if weather_note else clarify,
                "trace": trace, "cart": cart, "state": state, "needs_confirmation": False, "clarifying": True}

    # Explicit restaurant that doesn't exist -> say so, never invent one.
    rest_name = intent.get("restaurant_name")
    known_rest = None
    if rest_name:
        m = re.search(r"from\s+(.+?)(?:,|$|\bwhatever\b)", text, re.IGNORECASE)
        wanted = (m.group(1) if m else rest_name).strip().rstrip(".").strip()
        known_rest = db.scalar(select(Restaurant).where(Restaurant.city == user.city,
                                                         Restaurant.is_open.is_(True)))
        all_rests = db.scalars(select(Restaurant)).all()
        hit = [r for r in all_rests if r.name.lower() == wanted.lower() or r.name.lower() in t]
        if not hit and wanted.lower() not in ("there", "that place"):
            return {"reply": f"I couldn't find a restaurant called \"{wanted}\" — I won't invent one. "
                             "Did you mean one of the restaurants in your city?",
                    "trace": trace + [_trace("search_restaurants", f"no match for {wanted}")],
                    "cart": cart, "state": state, "needs_confirmation": False, "not_found": True}
        known_rest = hit[0] if hit else known_rest
        # Closed restaurants can't take orders (same rule as services.py, enforced
        # here too so the chat explains it instead of failing on add_to_cart).
        if known_rest is not None and not is_open_now(known_rest):
            trace.append(_trace("guardrail", f"{known_rest.name} is closed; refused"))
            return {"reply": f"{known_rest.name} is closed right now, so I can't order from it. "
                             "Want me to suggest an open restaurant nearby instead?",
                    "trace": trace, "cart": cart, "state": state, "needs_confirmation": False,
                    "refused": True, "error_code": "RESTAURANT_CLOSED"}

    # Unsafe specific request: requested allergen term (not negated) in user's allergens.
    user_allergens = set(services.canonical_allergens(user.allergens))
    for term in ("prawn", "shrimp", "peanut", "egg"):
        canon = canonical_allergen(term)
        negated = re.search(rf"(no|without|bina|avoid)\s+\w{{0,3}}\s*{term}", t) or \
            re.search(rf"{term}\s+(nahi|nahin|mat)\b", t) or re.search(rf"{term}\s+no\b", t)
        if term in t and canon in user_allergens and not negated and "fried rice" not in t.split(term)[0][-30:]:
            # 'egg fried rice' with egg allergen must refuse even though dish name contains it
            return _refuse_with_alternative(db, user, state, trace, term,
                                            f"you're allergic to {canon} and this contains it")
        if term == "egg" and "egg fried rice" in t and "egg" in user_allergens:
            return _refuse_with_alternative(db, user, state, trace, "egg fried rice",
                                            "you're allergic to egg and this contains it")

    # 5) Search safe dishes ------------------------------------------------------
    substituted = False
    qty = max(1, intent["quantity"] or 1)
    if pending_qty and qty == 1:
        # Answer to "Two of what?": the parked quantity wins over the default 1.
        qty = pending_qty
    # Only a budget stated in THIS request is a hard filter. The profile's
    # default budget is a preference (used to rank candidates below), never a
    # silent blocker for an explicit quantity — totals >Rs2000 get their own
    # re-confirmation gate at preview instead.
    max_price = None
    if intent["max_budget"]:
        max_price = max(1, intent["max_budget"] // qty)
    cross_city_rest = known_rest is not None and rest_name and known_rest.city.lower() != user.city.lower()
    if known_rest is not None and rest_name:
        menu = services.get_menu(db, user, known_rest.id, only_safe=True)
        # Match the requested dish by keyword when one was given — but ignore
        # keywords that only occur in the restaurant's own name ("Chaat Point
        # 23") and "whatever they recommend" (no dish specified at all).
        kw_filter = [] if "recommend" in t else [kw for kw in intent["keywords"]
                                                 if kw.lower() not in known_rest.name.lower()]
        # ETA limits only apply within the user's own city (cross-city ETA is meaningless).
        dishes = [d for d in menu["dishes"]
                  if (not kw_filter
                      or any(kw.lower() in d["name"].lower() for kw in kw_filter))
                  and (not intent["max_budget"] or d["price"] * qty <= intent["max_budget"])
                  and (cross_city_rest or not intent["max_eta"] or d["eta_minutes"] <= intent["max_eta"])]
        dishes.sort(key=lambda d: (-d["rating"], d["price"]))
        trace.append(_trace("get_menu", known_rest.name))
        if not dishes:
            blocked = services.find_blocked_dishes(
                db, user, city=known_rest.city, restaurant_id=known_rest.id,
                keywords=intent["keywords"], max_price=max_price, max_eta=intent["max_eta"],
                spice_min=intent["spice_min"], spice_max=intent["spice_max"], limit=5)
            if blocked:
                b = blocked[0]
                return _refuse_with_alternative(
                    db, user, state, trace, b["name"],
                    f"'{b['name']}' at {known_rest.name} is not safe for you: {b['exclusion_reason']}")
            return _refuse_with_alternative(
                db, user, state, trace, intent["keywords"][0] if intent["keywords"] else "that dish",
                f"nothing at {known_rest.name} matches your request and profile")
    else:
        dish_filters = dict(max_price=max_price, max_eta=intent["max_eta"],
                            spice_min=intent["spice_min"], spice_max=intent["spice_max"])
        dishes = services.search_dishes(db, user, cuisine=intent["cuisine"], keywords=intent["keywords"],
                                        limit=20, **dish_filters)
        trace.append(_trace("search_restaurants", f"{len(dishes)} safe match(es)"))
        # Broaden before refusing: some cities have no restaurant of the requested
        # cuisine (e.g. no Biryani-cuisine restaurants in Delhi/Pune in this
        # dataset) while the dish keyword still exists elsewhere.
        if not dishes and intent["keywords"]:
            dishes = services.search_dishes(db, user, cuisine=None, keywords=intent["keywords"],
                                            limit=20, **dish_filters)
            trace.append(_trace("search_restaurants", "broadened across cuisines"))
        if not dishes:
            # Honest refusal when matching dishes exist but were all blocked by
            # the user's diet/allergens (e.g. paneer for a dairy-allergic user,
            # chicken biryani on a veg diet) instead of a random substitution.
            blocked = services.find_blocked_dishes(db, user, cuisine=intent["cuisine"],
                                                   keywords=intent["keywords"], limit=5, **dish_filters)
            if not blocked and intent["keywords"]:
                blocked = services.find_blocked_dishes(db, user, cuisine=None, keywords=intent["keywords"],
                                                       limit=5, **dish_filters)
            if blocked:
                b = blocked[0]
                return _refuse_with_alternative(
                    db, user, state, trace, b["name"],
                    f"'{b['name']}' ({b['restaurant_name']}) is not safe for you: {b['exclusion_reason']}")
        if not dishes and intent["keywords"]:
            # The keyword matches no dish at all in this city (cuisine gap):
            # fall back to any safe dish under the stated budget/ETA — but this
            # is DISCLOSED in the reply below, never silent substitution.
            dishes = services.search_dishes(db, user, cuisine=None, keywords=[],
                                            max_price=max_price, max_eta=intent["max_eta"], limit=5)
            substituted = bool(dishes)
            trace.append(_trace("search_restaurants", "keyword had no match; broadened to any safe dish"))
    if not dishes:
        return _refuse_with_alternative(db, user, state, trace, intent["cuisine"] or "that dish",
                                        "no option matches your diet/allergens within your stated budget")

    # Prefer candidates within the profile's default budget when available.
    chosen = dishes[0]
    if getattr(user, "budget", None):
        within = [d for d in dishes if d["price"] * qty <= user.budget]
        if within:
            chosen = within[0]
    services.clear_cart(db, user)
    services.add_to_cart(db, user, chosen["id"], qty)
    trace.append(_trace("add_to_cart", f"{chosen['name']} × {qty}"))
    state["last_restaurant_id"] = chosen["restaurant_id"]
    state["last_dish_ids"] = [chosen["id"]]
    out = _preview_and_ask(db, user, state, trace)
    note = ""
    for wrong, right in intent.get("fuzzy_corrections", []):
        note += f"(Assuming \"{wrong}\" meant \"{right}\". )"
    if substituted:
        wanted = intent["keywords"][0] if intent["keywords"] else "that dish"
        note += (f"I couldn't find {wanted} in {user.city}, so I staged {chosen['name']} instead — "
                 "confirm only if you like it. ")
    if cross_city_rest:
        note += (f"Note: {known_rest.name} is in {known_rest.city}, not {user.city} — "
                 "delivery ETA may be long. ")
    if "jain" in t:
        note += "Jain-friendly and safe for your profile. "
    elif user.allergens:
        note += f"Checked against your allergens ({', '.join(user.allergens)}). "
    out["reply"] = weather_note + note + out["reply"]
    return out
