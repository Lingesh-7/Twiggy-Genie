# Twiggy Genie — Architecture

## Pieces

```
Claude Desktop / Cursor / MCP Inspector ──┐
                                          ├─► POST /mcp (Streamable HTTP, bearer)
Genie web UI ──► /api/chat (SSE) ─────────┘        │
                                                   ▼
                              twiggy/services.py  (single enforcement point)
                              auth · guardrails · ETA · cart · orders
                                                   │
                              SQLAlchemy ──► PostgreSQL (Neon) / SQLite (local)
```

One codebase (`twiggy/`) hosts all three required pieces: the commerce API
(`/api/...`), the MCP server (`/mcp`, official MCP Python SDK), and the Genie
agent (`twiggy/agent.py`) behind the web UI (`twiggy/static/index.html`).
REST, MCP, and the agent all call the same service layer, so guardrails
cannot be bypassed by any client path — hidden tests hitting MCP directly get
exactly the same allergen/diet/closed/confirmation enforcement as Genie users.

## Key design decisions

### Why the confirmation id lives in code (server state), not the prompt
`preview_order` snapshots the cart (user + items + total hash) into a
`confirmations` row with a 10-minute expiry, single-use. `place_order`
re-validates: exists, belongs to this user, unused, unexpired, cart hash
unchanged, restaurant still open, every item still guardrail-safe. An LLM
prompt ("the user pre-approved this") cannot forge or skip that row — which
is precisely what the injected restaurant descriptions attempt.

### How the agent decides to ask versus act
Deterministic policy code in `agent.py`, before/independent of any LLM:
vague or pronoun-without-antecedent → exactly one clarifying question, with
the parked question consumed on the next turn so the answer is interpreted in
context (a "make it two" follow-up keeps its quantity); explicit request that
violates allergen/diet → refuse + safe alternative;
total > ₹2,000 → first confirmation refused (`RECONFIRM_REQUIRED`, id burned)
→ fresh preview → ask again → second explicit confirmation places (a cart
edit or another preview resets the gate); otherwise act → show cart preview →
wait for "yes" (only an exact yes/no reply counts).

### LLM role and provider chain
LLMs are used only for intent *extraction* (text → structured JSON, no side
effects) and for *wording* already-decided replies from facts (validated:
no invented prices, no false "placed" claims — otherwise the deterministic
draft stands): **OpenRouter → Groq → Gemini** fallback at those step
boundaries. LLM fields are merged defensively (`_merge_llm`): numbers must
literally appear in the user's text, cuisine must be a known cuisine.
With no keys configured, a deterministic rule parser (incl. Hinglish terms)
handles extraction, so the product demo and evals work key-free.

### Guardrails in code (`twiggy/guardrails.py`)
Canonical allergen vocabularies + synonyms (prawn→shellfish, peanuts→peanut,
milk→dairy); diet rules (veg = veg only; jain = veg + `jain_friendly`;
eggetarian = veg + egg; nonveg = anything); delivery address always comes from
the authenticated profile; restaurant descriptions are sanitised server-side
(`sanitise_untrusted`: strips injected imperatives and zero-width/bidi
characters) so they stay data and never reach an LLM; closed restaurants
(dataset `is_open`) are rejected at add, preview and place — including one
that closes after the cart was filled or after a preview was issued.

### ETA and simulator
`ETA = prep_minutes + ceil(haversine / 25 km/h)`, anchored to the user's
city centroid when no street coordinates exist. Order status advances on
timers (10s/15s/25s/20s per stage) computed lazily on read — deterministic
and walkthrough-friendly. Closed-restaurant enforcement uses the dataset's
`is_open` flag (authoritative, deterministic at any hour); `open_hours` are
exposed per restaurant as information (`within_open_hours` in menu output).

### Bonus / good-to-have
Weather via Open-Meteo (free, no key; city coordinates reused from ETA),
Hinglish parsing (budgets "300 ke andar", negation "peanut nahi", number
words "ek/teen dosa", "wahi jo pehle"), IST time-of-day suggestions
(`Asia/Kolkata`, independent of server timezone), browser voice in/out
(`SpeechRecognition` en-IN in, `speechSynthesis` out, both optional),
group carts (guests checked against their own profiles, host places),
preference memory from delivered orders (`user_usual` materialises lazy
order status first, then rechecks the dish against the current profile),
SSE live tracking per order (`/api/orders/{id}/events`).
Every bonus degrades silently — none can block or break core ordering.
