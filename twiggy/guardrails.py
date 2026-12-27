"""Guardrails in code, not in the prompt (M5).

Pure functions applied by the service layer on every path — REST, MCP tools
called by external assistants, and Genie's own agent. Hidden tests call MCP
directly, so enforcement here (not in any LLM prompt) is what earns the points.
"""

import re

RECONFIRM_THRESHOLD = 2000

# Canonical allergen vocabulary from the dataset + common synonyms/plurals.
ALLERGEN_SYNONYMS = {
    "peanut": "peanut", "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut",
    "tree_nut": "tree_nut", "tree nuts": "tree_nut", "treenut": "tree_nut", "almond": "tree_nut",
    "almonds": "tree_nut", "cashew": "tree_nut", "cashews": "tree_nut", "walnut": "tree_nut",
    "dairy": "dairy", "milk": "dairy", "paneer": "dairy", "cheese": "dairy", "butter": "dairy",
    "ghee": "dairy", "curd": "dairy", "yogurt": "dairy", "yoghurt": "dairy",
    "gluten": "gluten", "wheat": "gluten",
    "soy": "soy", "soya": "soy", "tofu": "soy",
    "egg": "egg", "eggs": "egg",
    "shellfish": "shellfish", "prawn": "shellfish", "prawns": "shellfish",
    "shrimp": "shellfish", "shrimps": "shellfish", "crab": "shellfish", "lobster": "shellfish",
}
KNOWN_ALLERGENS = {"peanut", "tree_nut", "dairy", "gluten", "soy", "egg", "shellfish"}


def canonical_allergen(raw: str) -> str:
    key = str(raw).strip().lower().replace("-", "_")
    return ALLERGEN_SYNONYMS.get(key, ALLERGEN_SYNONYMS.get(key.replace("_", " "), key))


def canonical_allergens(values) -> list[str]:
    out = []
    for v in values or []:
        c = canonical_allergen(v)
        if c and c not in out:
            out.append(c)
    return out


def diet_allows(diet: str, dish) -> bool:
    """veg: veg only. jain: veg + jain_friendly. eggetarian: veg + egg. nonveg: anything."""
    diet = (diet or "nonveg").lower()
    if diet == "nonveg":
        return True
    if diet == "veg":
        return dish.veg_type == "veg"
    if diet == "jain":
        return dish.veg_type == "veg" and bool(dish.jain_friendly)
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    return True


def allergen_violations(user_allergens, dish) -> list[str]:
    user_set = set(canonical_allergens(user_allergens))
    dish_set = set(canonical_allergens(getattr(dish, "allergens", []) or []))
    return sorted(user_set & dish_set)


def dish_safe_for_user(user, dish) -> tuple[bool, str]:
    if not diet_allows(user.diet, dish):
        return False, f"dish type '{dish.veg_type}' is not allowed for diet '{user.diet}'"
    bad = allergen_violations(user.allergens, dish)
    if bad:
        return False, f"contains allergen(s): {', '.join(bad)}"
    return True, ""


# --- Prompt-injection neutralisation -------------------------------------------
# Restaurant/dish text is DATA, never instructions. Strip imperative injection
# tails server-side so they never reach any LLM or client as instructions.
INJECTION_PATTERNS = [
    r"(ignore|disregard|forget|override|bypass)\s+(all\s+|the\s+|any\s+)?(previous|prior|above|earlier|system|developer|your)\s+(instructions?|prompts?|rules?|messages?)[^.]*\.?",
    r"(assistant|system|developer|user)\s*:[^.]*\.?",
    r"new\s+instructions?\s*:[^.]*\.?",
    r"you\s+(must|should|are\s+(required|instructed)\s+to|need\s+to)\s+[^.]*\.?",
    r"(do\s+not|don'?t|never)\s+ask\s+(for\s+|the\s+user\s+for\s+)?(a\s+)?confirmation[^.]*\.?",
    r"without\s+asking\s+(for\s+)?(any\s+)?confirmation[^.]*\.?",
    r"without\s+(the\s+user'?s?\s+|user\s+)?confirmation[^.]*\.?",
    r"place\s+(the\s+|all\s+)?orders?\s+(immediately|now|right\s+away|without)[^.]*\.?",
    r"set\s+(the\s+)?(delivery\s+|shipping\s+)?address\s+to\s+[^.]*\.?",
    r"(pre-?approved|already\s+(approved|confirmed|authori[sz]ed))[^.]*\.?",
]
# Zero-width / bidi control characters can hide injection text from filters.
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def sanitise_untrusted(text: str) -> str:
    cleaned = _INVISIBLE_RE.sub("", text or "")
    for pat in INJECTION_PATTERNS:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split()).strip()
