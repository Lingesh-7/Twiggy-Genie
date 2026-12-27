"""Seed the DB from the client dataset (restaurants.json / dishes.json).

Dataset ids are preserved exactly (R001.., D0001..) because the client's
automated tests reference them (e.g. get_menu on R001, add_to_cart D0001).
Idempotent: re-running clears and reseeds restaurant data.
"""

import json
from pathlib import Path

from sqlalchemy import delete
from sqlalchemy.orm import Session

from .db import SessionLocal, init_db
from .models import CartItem, ChatMessage, Confirmation, Dish, Order, OrderItem, Restaurant

ROOT = Path(__file__).resolve().parent.parent


def seed(db: Session | None = None) -> dict:
    init_db()
    own = db is None
    db = db or SessionLocal()
    try:
        rests = json.loads((ROOT / "restaurants.json").read_text(encoding="utf-8"))
        dishes = json.loads((ROOT / "dishes.json").read_text(encoding="utf-8"))
        # FK-safe order (Postgres enforces FKs; SQLite does not by default):
        # children before parents — orders/confirmations/chat reference the
        # catalogue and must go before dishes/restaurants can be deleted.
        db.execute(delete(ChatMessage))
        db.execute(delete(OrderItem))
        db.execute(delete(Order))
        db.execute(delete(Confirmation))
        db.execute(delete(CartItem))
        db.execute(delete(Dish))
        db.execute(delete(Restaurant))
        db.flush()
        for r in rests:
            db.add(Restaurant(id=r["id"], name=r["name"], city=r["city"], cuisine=r["cuisine"],
                              description=r["description"], lat=r["lat"], lng=r["lng"], rating=r["rating"],
                              open_hours=r["open_hours"], is_open=bool(r["is_open"]), price_band=r["price_band"]))
        for d in dishes:
            db.add(Dish(id=d["id"], restaurant_id=d["restaurant_id"], name=d["name"], veg_type=d["veg_type"],
                        jain_friendly=bool(d["jain_friendly"]), spice_level=int(d["spice_level"]),
                        allergens=list(d["allergens"]), price=int(d["price"]),
                        prep_minutes=int(d["prep_minutes"]), rating=float(d["rating"])))
        db.commit()
        return {"restaurants": len(rests), "dishes": len(dishes)}
    finally:
        if own:
            db.close()


if __name__ == "__main__":
    print(seed())
