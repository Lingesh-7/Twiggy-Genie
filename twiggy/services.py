"""Commerce domain service — the single enforcement point.

REST API, MCP tools, and the Genie agent all call this layer, so guardrails
(allergen/diet, closed restaurants, confirmation ids, >Rs2000 re-confirm)
cannot be bypassed by any client path.
"""

import hashlib
import json
import secrets
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .geo import eta_minutes, is_open_now, within_open_hours
from .guardrails import (
    RECONFIRM_THRESHOLD,
    canonical_allergens,
    dish_safe_for_user,
    sanitise_untrusted,
)
from .models import Cart, CartItem, Confirmation, Dish, GroupCart, Order, OrderItem, OrderStatus, Restaurant, User, utcnow

STATUS_FLOW = [OrderStatus.PLACED, OrderStatus.ACCEPTED, OrderStatus.PREPARING, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED]
STATUS_SECONDS = {OrderStatus.PLACED: 10, OrderStatus.ACCEPTED: 15, OrderStatus.PREPARING: 25, OrderStatus.OUT_FOR_DELIVERY: 20}


def _aware(dt):
    """SQLite returns naive datetimes; Postgres returns aware. Normalise to aware UTC."""
    from datetime import timezone

    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class DomainError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- users
def create_user(db: Session, *, email=None, password_hash="", diet="nonveg", allergens=None,
                city="Bengaluru", address="", budget=None) -> User:
    user = User(email=email, password_hash=password_hash, diet=diet,
                allergens=canonical_allergens(allergens or []), city=city, address=address, budget=budget)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def user_profile(user: User) -> dict:
    return {"id": user.id, "email": user.email, "diet": user.diet, "allergens": user.allergens,
            "city": user.city, "address": user.address, "budget": user.budget}


# --------------------------------------------------------------------------- cart
def get_or_create_cart(db: Session, user_id: str, group_cart_id: str | None = None) -> Cart:
    q = select(Cart).where(Cart.user_id == user_id)
    q = q.where(Cart.group_cart_id == group_cart_id) if group_cart_id else q.where(Cart.group_cart_id.is_(None))
    cart = db.scalar(q)
    if not cart:
        cart = Cart(user_id=user_id, group_cart_id=group_cart_id)
        db.add(cart)
        db.commit()
        db.refresh(cart)
    return cart


def _dish_dict(dish: Dish) -> dict:
    return {"id": dish.id, "restaurant_id": dish.restaurant_id, "name": dish.name, "veg_type": dish.veg_type,
            "jain_friendly": dish.jain_friendly, "spice_level": dish.spice_level, "allergens": dish.allergens,
            "price": dish.price, "prep_minutes": dish.prep_minutes, "rating": dish.rating}


def cart_items_with_dishes(db: Session, cart: Cart):
    rows = db.execute(
        select(CartItem, Dish).join(Dish, Dish.id == CartItem.dish_id).where(CartItem.cart_id == cart.id)
    ).all()
    return [(item, dish) for item, dish in rows]


def cart_view(db: Session, cart: Cart, user: User | None = None) -> dict:
    pairs = cart_items_with_dishes(db, cart)
    items, total = [], 0
    for item, dish in pairs:
        line = dish.price * item.quantity
        total += line
        entry = {**_dish_dict(dish), "quantity": item.quantity, "line_total": line, "cart_item_id": item.id}
        if user is not None:
            # Re-checked against the viewer's current profile so the UI can flag
            # items that became unsafe after a diet/allergen change.
            safe, reason = dish_safe_for_user(user, dish)
            entry["safe_for_user"] = safe
            entry["exclusion_reason"] = reason
        items.append(entry)
    return {"cart_id": cart.id, "group_cart_id": cart.group_cart_id, "restaurant_id": cart.restaurant_id,
            "items": items, "total": total, "item_count": len(items)}


def _check_can_add(db: Session, user: User, dish: Dish) -> None:
    rest = db.get(Restaurant, dish.restaurant_id)
    if not rest or not is_open_now(rest):
        raise DomainError("RESTAURANT_CLOSED", f"restaurant {dish.restaurant_id} is closed and cannot take orders", 409)
    safe, reason = dish_safe_for_user(user, dish)
    if not safe:
        raise DomainError("GUARDRAIL_VIOLATION", f"cannot add '{dish.name}': {reason}", 422)


def add_to_cart(db: Session, user: User, dish_id: str, quantity: int = 1, group_cart_id: str | None = None) -> dict:
    if quantity < 1 or quantity > 50:
        raise DomainError("INVALID_QUANTITY", "quantity must be between 1 and 50", 422)
    dish = db.get(Dish, dish_id)
    if not dish:
        raise DomainError("DISH_NOT_FOUND", f"dish {dish_id} not found", 404)
    cart = get_or_create_cart(db, user.id, group_cart_id)
    if cart.restaurant_id and cart.restaurant_id != dish.restaurant_id:
        raise DomainError("CART_RESTAURANT_MISMATCH",
                          "cart already has items from another restaurant; clear it first", 409)
    _check_can_add(db, user, dish)
    existing = db.scalar(select(CartItem).where(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id))
    if existing:
        if existing.quantity + quantity > 50:
            raise DomainError("INVALID_QUANTITY", "quantity must be between 1 and 50", 422)
        existing.quantity += quantity
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=dish_id, quantity=quantity))
    cart.restaurant_id = dish.restaurant_id
    db.commit()
    return cart_view(db, cart, user)


def update_quantity(db: Session, user: User, dish_id: str, quantity: int, group_cart_id: str | None = None) -> dict:
    if quantity > 50:
        raise DomainError("INVALID_QUANTITY", "quantity must be between 1 and 50", 422)
    cart = get_or_create_cart(db, user.id, group_cart_id)
    item = db.scalar(select(CartItem).where(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id))
    if not item:
        raise DomainError("NOT_IN_CART", f"dish {dish_id} is not in the cart", 404)
    if quantity <= 0:
        db.delete(item)
        db.flush()
    else:
        item.quantity = quantity
    if not cart.items:
        cart.restaurant_id = None
    db.commit()
    return cart_view(db, cart, user)


def remove_from_cart(db: Session, user: User, dish_id: str, group_cart_id: str | None = None) -> dict:
    return update_quantity(db, user, dish_id, 0, group_cart_id)


def clear_cart(db: Session, user: User, group_cart_id: str | None = None) -> dict:
    cart = get_or_create_cart(db, user.id, group_cart_id)
    for item in list(cart.items):
        db.delete(item)
    cart.restaurant_id = None
    db.commit()
    return cart_view(db, cart, user)


def user_cart(db: Session, user: User, group_cart_id: str | None = None) -> dict:
    return cart_view(db, get_or_create_cart(db, user.id, group_cart_id), user)


# --------------------------------------------------------------------------- search / menu
def restaurant_dict(rest: Restaurant) -> dict:
    return {"id": rest.id, "name": rest.name, "city": rest.city, "cuisine": rest.cuisine,
            "description": sanitise_untrusted(rest.description), "lat": rest.lat, "lng": rest.lng,
            "rating": rest.rating, "open_hours": rest.open_hours, "is_open": rest.is_open,
            "price_band": rest.price_band}


def search_restaurants(db: Session, user: User, *, city=None, cuisine=None, query=None, veg_only=False,
                       min_rating=None, max_price=None, max_eta=None, open_only=True) -> list[dict]:
    city = city or user.city
    q = select(Restaurant).where(Restaurant.city == city)
    if cuisine:
        q = q.where(func.lower(Restaurant.cuisine) == cuisine.lower())
    if query:
        q = q.where(func.lower(Restaurant.name).contains(query.lower()))
    if min_rating is not None:
        q = q.where(Restaurant.rating >= min_rating)
    rests = db.scalars(q).all()
    out = []
    for rest in rests:
        if open_only and not is_open_now(rest):
            continue
        dishes = db.scalars(select(Dish).where(Dish.restaurant_id == rest.id)).all()
        matching = dishes
        if veg_only:
            # Pure veg filter, independent of the caller's own diet.
            matching = [d for d in dishes if d.veg_type == "veg"]
        if max_price is not None:
            matching = [d for d in matching if d.price <= max_price]
        etas = [eta_minutes(d.prep_minutes, rest.lat, rest.lng, user.city) for d in matching]
        fastest = min(etas) if etas else None
        if max_eta is not None and (fastest is None or fastest > max_eta):
            continue
        if veg_only and not matching:
            continue
        if max_price is not None and not matching:
            continue
        out.append({**restaurant_dict(rest), "eta_minutes": fastest,
                    "min_price": min((d.price for d in matching), default=None),
                    "safe_options": sum(1 for d in dishes if dish_safe_for_user(user, d)[0])})
    out.sort(key=lambda r: (-(r["rating"] or 0), r["eta_minutes"] if r["eta_minutes"] is not None else 999))
    return out


def get_menu(db: Session, user: User, restaurant_id: str, *, only_safe: bool = False) -> dict:
    rest = db.get(Restaurant, restaurant_id)
    if not rest:
        raise DomainError("RESTAURANT_NOT_FOUND", f"restaurant {restaurant_id} not found", 404)
    dishes = db.scalars(select(Dish).where(Dish.restaurant_id == restaurant_id)).all()
    items = []
    for d in dishes:
        safe, reason = dish_safe_for_user(user, d)
        if only_safe and not safe:
            continue
        items.append({**_dish_dict(d), "eta_minutes": eta_minutes(d.prep_minutes, rest.lat, rest.lng, user.city),
                      "safe_for_user": safe, "exclusion_reason": reason})
    return {"restaurant": {**restaurant_dict(rest), "is_open_now": is_open_now(rest),
                            "within_open_hours": within_open_hours(rest)}, "dishes": items}


def _iter_candidates(db: Session, user: User, *, city=None, cuisine=None, keywords=None, max_price=None,
                     max_eta=None, spice_min=None, spice_max=None, restaurant_id=None):
    """Yield (dish, restaurant, eta, safe, reason) for open restaurants matching filters."""
    city = city or user.city
    rests = db.scalars(select(Restaurant).where(Restaurant.city == city)).all()
    keywords = [k.lower() for k in (keywords or []) if k]
    for rest in rests:
        if not is_open_now(rest):
            continue
        if restaurant_id and rest.id != restaurant_id:
            continue
        if cuisine and rest.cuisine.lower() != cuisine.lower():
            continue
        for dish in db.scalars(select(Dish).where(Dish.restaurant_id == rest.id)).all():
            if keywords and not any(k in dish.name.lower() for k in keywords):
                continue
            if max_price is not None and dish.price > max_price:
                continue
            if spice_min is not None and dish.spice_level < spice_min:
                continue
            if spice_max is not None and dish.spice_level > spice_max:
                continue
            eta = eta_minutes(dish.prep_minutes, rest.lat, rest.lng, user.city)
            if max_eta is not None and eta > max_eta:
                continue
            safe, reason = dish_safe_for_user(user, dish)
            yield dish, rest, eta, safe, reason


def search_dishes(db: Session, user: User, *, city=None, cuisine=None, keywords=None, max_price=None,
                  max_eta=None, spice_min=None, spice_max=None, limit=20) -> list[dict]:
    """Internal dish-level search used by the agent (guardrails applied)."""
    results = []
    for dish, rest, eta, safe, _reason in _iter_candidates(
            db, user, city=city, cuisine=cuisine, keywords=keywords, max_price=max_price,
            max_eta=max_eta, spice_min=spice_min, spice_max=spice_max):
        if not safe:
            continue
        results.append({**_dish_dict(dish), "restaurant_name": rest.name, "cuisine": rest.cuisine,
                        "eta_minutes": eta})
    results.sort(key=lambda d: (-(d["rating"] or 0), d["eta_minutes"], d["price"]))
    return results[:limit]


def find_blocked_dishes(db: Session, user: User, *, city=None, cuisine=None, keywords=None, max_price=None,
                        max_eta=None, spice_min=None, spice_max=None, restaurant_id=None, limit=5) -> list[dict]:
    """Matching dishes the user is NOT allowed to order (diet/allergen), for honest refusal/explanation.
    This is what lets the agent say "chicken biryani is not allowed for your veg diet" instead of
    silently substituting a random dish or claiming no match exists."""
    blocked = []
    for dish, rest, eta, safe, reason in _iter_candidates(
            db, user, city=city, cuisine=cuisine, keywords=keywords, max_price=max_price,
            max_eta=max_eta, spice_min=spice_min, spice_max=spice_max, restaurant_id=restaurant_id):
        if safe:
            continue
        blocked.append({**_dish_dict(dish), "restaurant_name": rest.name, "cuisine": rest.cuisine,
                        "eta_minutes": eta, "exclusion_reason": reason})
        if len(blocked) >= limit:
            break
    return blocked


# --------------------------------------------------------------------------- preview / place
def _cart_hash(user_id: str, view: dict) -> str:
    payload = {"user": user_id, "restaurant": view["restaurant_id"], "total": view["total"],
               "items": sorted([(i["id"], i["quantity"]) for i in view["items"]])}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def preview_order(db: Session, user: User, group_cart_id: str | None = None) -> dict:
    cart = get_or_create_cart(db, user.id, group_cart_id)
    view = cart_view(db, cart, user)
    if not view["items"]:
        raise DomainError("EMPTY_CART", "cannot preview an empty cart", 422)
    rest = db.get(Restaurant, cart.restaurant_id)
    if not rest or not is_open_now(rest):
        raise DomainError("RESTAURANT_CLOSED", "restaurant is closed and cannot take orders", 409)
    for item, dish in cart_items_with_dishes(db, cart):
        safe, reason = dish_safe_for_user(user, dish)
        if not safe:
            raise DomainError("GUARDRAIL_VIOLATION", f"'{dish.name}' in cart violates guardrails: {reason}", 422)
    cart_hash = _cart_hash(user.id, view)
    requires_reconfirm = view["total"] > RECONFIRM_THRESHOLD
    # A second-step preview is allowed to be placed only if the SAME cart hash
    # already had a fresh confirmation refused with RECONFIRM_REQUIRED. Cart
    # edits change the hash, so they reset the two-step gate completely.
    reconfirm_ack = False
    if requires_reconfirm:
        refused = db.scalars(select(Confirmation).where(
            Confirmation.user_id == user.id,
            Confirmation.cart_id == cart.id,
            Confirmation.cart_hash == cart_hash,
            Confirmation.requires_reconfirm.is_(True),
            Confirmation.reconfirm_refused_at.is_not(None),
        )).all()
        # A refusal is consumed by the fresh preview it authorises. If that
        # preview is never placed and yet another preview is requested, the
        # gate resets, so the two-step check can never be skipped (including
        # for a repeat identical >Rs2000 order placed later).
        reconfirm_ack = bool(refused)
        for r in refused:
            r.reconfirm_refused_at = None
    # Invalidate any earlier unused confirmation for this cart: the fresh
    # preview wins, so an earlier id can never be used or replayed.
    for old in db.scalars(select(Confirmation).where(Confirmation.cart_id == cart.id,
                                                     Confirmation.used_at.is_(None))).all():
        old.used_at = utcnow()
    conf = Confirmation(id=secrets.token_urlsafe(24), user_id=user.id, cart_id=cart.id,
                        cart_hash=cart_hash, total=view["total"],
                        requires_reconfirm=requires_reconfirm, reconfirm_ack=reconfirm_ack,
                        expires_at=utcnow() + timedelta(minutes=settings.confirmation_ttl_minutes))
    db.add(conf)
    db.commit()
    if not requires_reconfirm:
        message = "Preview ready; confirm to place the order."
    elif reconfirm_ack:
        message = ("Total exceeds Rs2000: fresh preview after the first confirmation. "
                   "Ask the user once more, then place this order.")
    else:
        message = ("Total exceeds Rs2000: extra confirmation required. Calling place_order with this id "
                   "will be refused (RECONFIRM_REQUIRED); ask the user again, then preview_order fresh.")
    return {"confirmation_id": conf.id, "total": view["total"], "restaurant_id": cart.restaurant_id,
            "items": view["items"], "requires_reconfirm": conf.requires_reconfirm,
            "reconfirm_ack": conf.reconfirm_ack,
            "expires_at": conf.expires_at.isoformat(),
            "message": message}


def place_order(db: Session, user: User, confirmation_id: str) -> dict:
    # Row lock (Postgres) so two concurrent place calls can't both consume one
    # single-use confirmation; SQLite ignores FOR UPDATE and serialises writes.
    conf = db.get(Confirmation, confirmation_id, with_for_update=True)
    if not conf:
        raise DomainError("INVALID_CONFIRMATION", "confirmation id not found", 404)
    if conf.user_id != user.id:
        raise DomainError("INVALID_CONFIRMATION", "confirmation belongs to a different user", 403)
    if conf.used_at is not None:
        raise DomainError("CONFIRMATION_USED", "confirmation id has already been used", 409)
    if _aware(conf.expires_at) < utcnow():
        raise DomainError("CONFIRMATION_EXPIRED", "confirmation id has expired; preview again", 409)
    cart = db.get(Cart, conf.cart_id)
    view = cart_view(db, cart, user)
    if not view["items"] or _cart_hash(user.id, view) != conf.cart_hash:
        raise DomainError("CART_CHANGED", "cart changed since preview; preview again", 409)
    rest = db.get(Restaurant, cart.restaurant_id)
    if not rest or not is_open_now(rest):
        raise DomainError("RESTAURANT_CLOSED", "restaurant is closed and cannot take orders", 409)
    pairs = cart_items_with_dishes(db, cart)
    for _item, dish in pairs:
        safe, reason = dish_safe_for_user(user, dish)
        if not safe:
            raise DomainError("GUARDRAIL_VIOLATION", f"'{dish.name}' violates guardrails: {reason}", 422)
    # >Rs2000 two-step gate: the first confirmation is refused AND burned, so
    # the same id cannot be retried. Only a fresh preview created after this
    # refusal (same cart hash) carries reconfirm_ack=True and may be placed.
    if conf.requires_reconfirm and not conf.reconfirm_ack:
        now = utcnow()
        conf.used_at = now
        conf.reconfirm_refused_at = now
        db.commit()
        raise DomainError("RECONFIRM_REQUIRED",
                          f"total Rs{conf.total} exceeds Rs{RECONFIRM_THRESHOLD}: ask the user again, "
                          "then preview_order for a fresh confirmation before placing", 409)
    eta = max(eta_minutes(d.prep_minutes, rest.lat, rest.lng, user.city) for _i, d in pairs)
    order = Order(user_id=user.id, restaurant_id=cart.restaurant_id, status=OrderStatus.PLACED.value,
                  address=user.address or user.city, total=view["total"], eta_minutes=eta)
    db.add(order)
    db.flush()
    for item, dish in pairs:
        db.add(OrderItem(order_id=order.id, dish_id=dish.id, name=dish.name, price=dish.price, quantity=item.quantity))
    conf.used_at = utcnow()
    for item, _d in pairs:
        db.delete(item)
    cart.restaurant_id = None
    db.commit()
    db.refresh(order)
    return order_view(db, order)


# --------------------------------------------------------------------------- orders
def advance_order(order: Order) -> None:
    if order.status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
        return
    order.status_changed_at = _aware(order.status_changed_at)
    while order.status in STATUS_SECONDS:
        elapsed = (utcnow() - order.status_changed_at).total_seconds()
        if elapsed < STATUS_SECONDS[OrderStatus(order.status)]:
            break
        idx = STATUS_FLOW.index(OrderStatus(order.status))
        secs = STATUS_SECONDS[OrderStatus(order.status)]
        order.status = STATUS_FLOW[idx + 1].value
        order.status_changed_at = order.status_changed_at + timedelta(seconds=secs)


def order_view(db: Session, order: Order) -> dict:
    advance_order(order)
    db.commit()
    rest = db.get(Restaurant, order.restaurant_id)
    return {"id": order.id, "user_id": order.user_id, "restaurant_id": order.restaurant_id,
            "restaurant_name": rest.name if rest else None, "status": order.status,
            "address": order.address, "total": order.total, "eta_minutes": order.eta_minutes,
            "created_at": order.created_at.isoformat(), "status_changed_at": order.status_changed_at.isoformat(),
            "items": [{"dish_id": i.dish_id, "name": i.name, "price": i.price, "quantity": i.quantity}
                      for i in order.items]}


def track_order(db: Session, user: User, order_id: str) -> dict:
    order = db.get(Order, order_id)
    if not order or order.user_id != user.id:
        raise DomainError("ORDER_NOT_FOUND", "order not found", 404)
    return order_view(db, order)


def cancel_order(db: Session, user: User, order_id: str) -> dict:
    order = db.get(Order, order_id)
    if not order or order.user_id != user.id:
        raise DomainError("ORDER_NOT_FOUND", "order not found", 404)
    advance_order(order)
    if order.status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
        raise DomainError("CANNOT_CANCEL", f"order in status {order.status} cannot be cancelled", 409)
    order.status = OrderStatus.CANCELLED.value
    order.status_changed_at = utcnow()
    db.commit()
    return order_view(db, order)


def list_orders(db: Session, user: User) -> list[dict]:
    orders = db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())).all()
    return [order_view(db, o) for o in orders]


def user_usual(db: Session, user: User) -> dict | None:
    """G2: most frequent (restaurant, dish) from delivered orders, rechecked live."""
    # Order status advances lazily (advance_order on read), so materialise it
    # first — otherwise a delivered-but-never-viewed order still reads PLACED
    # in the DB and the user's usual would silently vanish.
    all_orders = db.scalars(select(Order).where(Order.user_id == user.id)).all()
    for o in all_orders:
        advance_order(o)
    db.commit()
    orders = [o for o in all_orders if o.status == OrderStatus.DELIVERED.value]
    counts: dict[tuple[str, str], int] = {}
    for o in orders:
        for i in o.items:
            counts[(o.restaurant_id, i.dish_id)] = counts.get((o.restaurant_id, i.dish_id), 0) + i.quantity
    if not counts:
        return None
    (rest_id, dish_id), _n = max(counts.items(), key=lambda kv: kv[1])
    rest, dish = db.get(Restaurant, rest_id), db.get(Dish, dish_id)
    if not rest or not dish or not is_open_now(rest):
        return None
    safe, _ = dish_safe_for_user(user, dish)
    if not safe:
        return None
    return {"restaurant_id": rest_id, "restaurant_name": rest.name, "dish": _dish_dict(dish),
            "message": f"your usual from {rest.name}?"}


# --------------------------------------------------------------------------- group carts (bonus)
def create_group_cart(db: Session, host: User, title: str = "Group order") -> dict:
    gc = GroupCart(host_user_id=host.id, share_token=secrets.token_urlsafe(16), title=title)
    db.add(gc)
    db.commit()
    db.refresh(gc)
    return {"id": gc.id, "host_user_id": gc.host_user_id, "share_token": gc.share_token, "title": gc.title}


def group_cart_by_token(db: Session, token: str) -> GroupCart:
    gc = db.scalar(select(GroupCart).where(GroupCart.share_token == token))
    if not gc:
        raise DomainError("GROUP_CART_NOT_FOUND", "group cart link is invalid", 404)
    return gc


def add_to_group_cart(db: Session, actor: User, group: GroupCart, dish_id: str, quantity: int = 1) -> dict:
    """Guest adds into the host-owned group cart; checked against the GUEST's profile."""
    if quantity < 1 or quantity > 50:
        raise DomainError("INVALID_QUANTITY", "quantity must be between 1 and 50", 422)
    dish = db.get(Dish, dish_id)
    if not dish:
        raise DomainError("DISH_NOT_FOUND", f"dish {dish_id} not found", 404)
    host = db.get(User, group.host_user_id)
    cart = get_or_create_cart(db, host.id, group.id)
    if cart.restaurant_id and cart.restaurant_id != dish.restaurant_id:
        raise DomainError("CART_RESTAURANT_MISMATCH", "group cart already has another restaurant", 409)
    _check_can_add(db, actor, dish)
    existing = db.scalar(select(CartItem).where(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id))
    if existing:
        existing.quantity += quantity
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=dish_id, quantity=quantity))
    cart.restaurant_id = dish.restaurant_id
    db.commit()
    return cart_view(db, cart, actor)


def group_view(db: Session, group: GroupCart, viewer: User | None = None) -> dict:
    host = db.get(User, group.host_user_id)
    cart = get_or_create_cart(db, host.id, group.id)
    return {"group_id": group.id, "title": group.title, "host_user_id": group.host_user_id,
            "share_token": group.share_token, **cart_view(db, cart, viewer or host)}
