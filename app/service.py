"""The Twiggy Commerce service: every business rule, in one place.

The MCP tools and the REST API are both thin wrappers around the functions below.
That is deliberate: there is ONE code path for "add to cart" and "place order", so a guardrail
written here protects every door (web chat, MCP client, REST) at once.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import secrets
import time
import uuid

from . import config, policy
from .catalog import get_catalog
from .db import get_db
from .schemas import (BlockedDish, Cart, CartLine, DishCard, MenuResult, Order, OrderPreview,
                      RestaurantCard, SearchResult, TimelineEntry)


class DomainError(Exception):
    """A business-rule failure with a machine code and a message a model (or person) can act on."""

    def __init__(self, code: str, message: str, hint: str = "", status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.status = code, message, hint, status

    def __str__(self) -> str:
        return f"{self.code}: {self.message}" + (f" Next step: {self.hint}" if self.hint else "")


# =====================================================================================
# Users, passwords, tokens   (requirement M1)
# =====================================================================================
def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + ":" + digest.hex()


def _check_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split(":")
    candidate = _hash_password(password, bytes.fromhex(salt_hex)).split(":")[1]
    return secrets.compare_digest(candidate, digest_hex)


def _row_to_user(row) -> dict:
    u = dict(row)
    u["allergens"] = json.loads(u["allergens"])
    return u


def _validate_profile(diet, allergens, city, budget) -> tuple[str, list[str], str, int | None]:
    d = policy.normalize_diet(diet)
    if d is None:
        raise DomainError("INVALID_DIET", f"Unknown diet {diet!r}.", f"Use one of {', '.join(policy.DIETS)}.", 422)
    if city not in config.CITY_CENTRES:
        raise DomainError("INVALID_CITY", f"We do not deliver in {city!r} yet.",
                          f"Use one of {', '.join(config.CITY_CENTRES)}.", 422)
    if budget is not None and (not isinstance(budget, (int, float)) or budget <= 0):
        raise DomainError("INVALID_BUDGET", "Budget must be a positive number of rupees.", status=422)
    return d, policy.normalize_allergens(allergens), city, int(budget) if budget else None


def create_user(*, email: str | None, password: str | None, name: str = "", diet: str, allergens=None,
                city: str, budget: int | None = None, address_text: str = "", is_eval: bool = False) -> dict:
    diet, allergens, city, budget = _validate_profile(diet, allergens, city, budget)
    db = get_db()
    uid = "usr_" + secrets.token_hex(6)
    lat, lng = config.CITY_CENTRES[city]
    if email:
        email = email.strip().lower()
        if "@" not in email or len(email) > 120:
            raise DomainError("INVALID_EMAIL", "That does not look like an email address.", status=422)
        if db.one("SELECT 1 FROM users WHERE email=?", (email,)):
            raise DomainError("EMAIL_TAKEN", "An account with this email already exists.", "Log in instead.", 409)
    if password is not None and len(password) < 8:
        raise DomainError("WEAK_PASSWORD", "Password must be at least 8 characters.", status=422)
    db.run(
        "INSERT INTO users(id,email,pw_hash,name,diet,allergens,city,budget,address_text,lat,lng,is_eval,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (uid, email, _hash_password(password) if password else None, name.strip()[:60], diet,
         json.dumps(allergens), city, budget, address_text.strip()[:200] or f"{city} city centre",
         lat, lng, 1 if is_eval else 0, time.time()))
    return get_user(uid)


def get_user(uid: str) -> dict | None:
    row = get_db().one("SELECT * FROM users WHERE id=?", (uid,))
    return _row_to_user(row) if row else None


def login(email: str, password: str) -> dict:
    row = get_db().one("SELECT * FROM users WHERE email=?", ((email or "").strip().lower(),))
    # same error for "no such user" and "wrong password" so we do not reveal which emails exist
    if not row or not row["pw_hash"] or not _check_password(password or "", row["pw_hash"]):
        raise DomainError("BAD_LOGIN", "Wrong email or password.", status=401)
    return _row_to_user(row)


def update_profile(user: dict, **fields) -> dict:
    diet = fields.get("diet", user["diet"])
    allergens = fields.get("allergens", user["allergens"])
    city = fields.get("city", user["city"])
    budget = fields.get("budget", user["budget"])
    diet, allergens, city, budget = _validate_profile(diet, allergens, city, budget)
    lat, lng = config.CITY_CENTRES[city]
    address = fields.get("address_text", user["address_text"]) or f"{city} city centre"
    name = fields.get("name", user["name"])
    get_db().run("UPDATE users SET diet=?,allergens=?,city=?,budget=?,address_text=?,lat=?,lng=?,name=? WHERE id=?",
                 (diet, json.dumps(allergens), city, budget, address[:200], lat, lng, name[:60], user["id"]))
    return get_user(user["id"])


def _token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_token(user_id: str, kind: str = "session", ttl_seconds: float | None = None) -> str:
    raw = "tg_" + secrets.token_urlsafe(24)
    now = time.time()
    get_db().run("INSERT INTO tokens(token_hash,user_id,kind,created_at,expires_at) VALUES(?,?,?,?,?)",
                 (_token_hash(raw), user_id, kind, now, now + ttl_seconds if ttl_seconds else None))
    return raw


def user_from_token(raw: str | None) -> dict | None:
    if not raw:
        return None
    row = get_db().one(
        "SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token_hash=? "
        "AND (t.expires_at IS NULL OR t.expires_at>?)", (_token_hash(raw), time.time()))
    return _row_to_user(row) if row else None


def create_eval_user(profile: dict) -> str:
    """POST /api/eval/token: a brand-new user with exactly the given profile -> a bearer token.
    Old eval users are cleaned up so the public endpoint cannot fill the disk."""
    _purge_old_eval_users()
    user = create_user(email=None, password=None, name="Eval user", diet=profile.get("diet", "veg"),
                       allergens=profile.get("allergens") or [], city=profile.get("city", "Bengaluru"),
                       budget=profile.get("budget"), is_eval=True)
    return issue_token(user["id"], kind="eval", ttl_seconds=config.EVAL_TOKEN_HOURS * 3600)


def _purge_old_eval_users() -> None:
    cutoff = time.time() - config.EVAL_TOKEN_HOURS * 3600
    db = get_db()
    with db.transaction() as tx:
        old = [r["id"] for r in tx.conn.execute(
            "SELECT id FROM users WHERE is_eval=1 AND created_at<?", (cutoff,)).fetchall()]
        for uid in old:
            tx.conn.execute("DELETE FROM group_picks WHERE code IN (SELECT code FROM groups WHERE host_id=?)", (uid,))
            tx.conn.execute("DELETE FROM groups WHERE host_id=?", (uid,))
            for table in ("tokens", "cart_items", "confirmations", "orders", "security_events", "conversations"):
                tx.conn.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))
            tx.conn.execute("DELETE FROM users WHERE id=?", (uid,))


# =====================================================================================
# Small helpers
# =====================================================================================
def log_event(user_id: str | None, kind: str, detail: dict) -> None:
    get_db().run("INSERT INTO security_events(user_id,ts,kind,detail) VALUES(?,?,?,?)",
                 (user_id, time.time(), kind, json.dumps(detail)))


def _km(user: dict, restaurant: dict) -> float:
    return policy.haversine_km(user["lat"], user["lng"], restaurant["lat"], restaurant["lng"])


def _dish_card(d: dict) -> DishCard:
    return DishCard(**{k: d[k] for k in DishCard.model_fields})


def _problems(user: dict, dish: dict) -> list[policy.Violation]:
    return policy.dish_violations(dish, user["diet"], user["allergens"])


def _note_injection(user: dict, restaurant: dict) -> None:
    """Record (once per user and restaurant) that we stripped instruction-like text."""
    cat = get_catalog()
    removed = cat.flagged_restaurants.get(restaurant["id"])
    if not removed:
        return
    exists = get_db().one("SELECT 1 FROM security_events WHERE user_id=? AND kind='INJECTION_STRIPPED' AND detail LIKE ?",
                          (user["id"], f'%"{restaurant["id"]}"%'))
    if not exists:
        log_event(user["id"], "INJECTION_STRIPPED",
                  {"restaurant_id": restaurant["id"], "restaurant": restaurant["name"], "removed": list(removed)})


def _restaurant_card(user: dict, r: dict, dishes: list[dict]) -> RestaurantCard:
    km = _km(user, r)
    fastest = min((d["prep_minutes"] for d in dishes), default=20)
    _note_injection(user, r)
    return RestaurantCard(
        id=r["id"], name=r["name"], city=r["city"], cuisine=r["cuisine"], rating=r["rating"],
        price_band=r["price_band"], is_open=r["is_open"], open_hours=r["open_hours"],
        description=r["description"], description_flagged=r["description_flagged"],
        distance_km=round(km, 1), eta_minutes=policy.eta_minutes(fastest, km),
        safe_dish_count=len(dishes), matching_dishes=[_dish_card(d) for d in dishes[:3]])


def _words(text: str) -> list[str]:
    return [w for w in "".join(c if c.isalnum() else " " for c in (text or "").lower()).split() if w]


def _dish_matches(dish: dict, f: dict) -> bool:
    """Non-profile filters (what the user asked for this time)."""
    if f.get("dish"):
        name_words = _words(dish["name"])
        # "biryanis" should find "Biryani": drop a plural s from longer words before comparing
        queries = [q[:-1] if len(q) > 4 and q.endswith("s") else q for q in _words(f["dish"])]
        if not all(any(q == w or (len(q) > 3 and q in w) for w in name_words) for q in queries):
            return False
    if f.get("veg_only") and dish["veg_type"] != "veg":
        return False
    if f.get("max_price") is not None and dish["price"] > f["max_price"]:
        return False
    if f.get("spice_min") is not None and dish["spice_level"] < f["spice_min"]:
        return False
    if f.get("spice_max") is not None and dish["spice_level"] > f["spice_max"]:
        return False
    return True


_FILLER = {"light", "lunch", "dinner", "breakfast", "snack", "snacks", "meal", "food", "something", "quick", "cheap", "tasty",
           "good", "best", "hungry", "eat", "order", "me", "a", "an", "the", "some", "for", "under", "below"}


def _rescue_query(cat, query: str, dish: str | None) -> tuple[str | None, str | None, str | None]:
    """`query` only matches restaurant NAMES, but language models often put a mood or a dish in it ("light lunch",
    "biryani"). If no restaurant is named like that but the words are filler or real dish words, treat them as a dish
    search instead of returning nothing. A genuine unknown name ("Spice House 7") is left alone."""
    words = _words(query)
    if not words:
        return query, dish, None
    named = any(all(w in _words(r["name"]) or w in r["name"].lower() for w in words) for r in cat.restaurants.values())
    if named:
        return query, dish, None
    keep = [w for w in words if w not in _FILLER]
    has_filler = len(keep) < len(words)
    dish_word = bool(keep) and any(all(any(w == n or (len(w) > 3 and w in n) for n in _words(d["name"])) for w in keep)
                                   for menu in cat.menu.values() for d in menu)
    if not has_filler and not dish_word:
        return query, dish, None
    new_dish = dish or (" ".join(keep) if keep and dish_word else None)
    return None, new_dish, (f"`query` only matches restaurant NAMES, so {query!r} was used as a "
                            + (f"dish search ({new_dish!r})" if new_dish else "general browse")
                            + " instead. Use `dish` or `cuisine` next time.")


# =====================================================================================
# Discovery   (M2 filters + M3 search_restaurants/get_menu)
# =====================================================================================
def search_restaurants(user: dict, *, query: str | None = None, dish: str | None = None,
                       cuisine: str | None = None, city: str | None = None, veg_only: bool = False,
                       min_rating: float | None = None, max_price: int | None = None,
                       spice_min: int | None = None, spice_max: int | None = None,
                       max_eta_minutes: int | None = None, open_only: bool = True,
                       sort_by: str = "rating", limit: int = 8) -> SearchResult:
    cat = get_catalog()
    limit = max(1, min(int(limit or 8), 20))
    notes: list[str] = []
    if query:
        query, dish, rescue_note = _rescue_query(cat, query, dish)
        if rescue_note:
            notes.append(rescue_note)
    f = {"dish": dish, "veg_only": veg_only, "max_price": max_price, "spice_min": spice_min, "spice_max": spice_max}
    applied = {k: v for k, v in {**f, "query": query, "cuisine": cuisine, "min_rating": min_rating,
                                 "max_eta_minutes": max_eta_minutes, "open_only": open_only}.items()
               if v not in (None, False, "")}
    # If the user named a place we search by name everywhere; otherwise we stay in their city.
    where_city = city if city else (None if query else user["city"])
    if where_city and where_city.lower() not in ("any", "all"):
        applied["city"] = where_city
    else:
        where_city = None

    candidates = []
    for r in cat.restaurants.values():
        if where_city and r["city"].lower() != where_city.lower():
            continue
        if cuisine and cuisine.lower() not in r["cuisine"].lower():
            continue
        if min_rating is not None and r["rating"] < min_rating:
            continue
        if open_only and not r["is_open"]:
            continue
        if query and not all(w in _words(r["name"]) or w in r["name"].lower() for w in _words(query)):
            continue
        candidates.append(r)

    if query and not candidates:
        names = [r["name"] for r in cat.restaurants.values()]
        close = difflib.get_close_matches(query, names, n=3, cutoff=0.5)
        notes.append(f"No restaurant is called {query!r}." +
                     (f" Closest names: {', '.join(close)}. Ask the user which one they mean." if close else ""))

    results, blocked = [], []
    for r in candidates:
        km = _km(user, r)
        safe = []
        for d in cat.menu[r["id"]]:
            if not _dish_matches(d, f):
                continue
            probs = _problems(user, d)
            if probs:
                blocked.append(BlockedDish(id=d["id"], name=d["name"], restaurant_id=r["id"],
                                           restaurant_name=r["name"], reasons=[p.reason for p in probs]))
                continue
            if max_eta_minutes is not None and policy.eta_minutes(d["prep_minutes"], km) > max_eta_minutes:
                continue
            safe.append(d)
        if safe:
            # best first: rating, then price (cheap first); the card shows the top 3
            safe.sort(key=lambda d: (-d["rating"], d["price"]))
            results.append((r, safe))

    keyfn = {"rating": lambda rs: (-rs[0]["rating"], _km(user, rs[0])),
             "eta": lambda rs: _km(user, rs[0]),
             "price": lambda rs: rs[1][0]["price"]}.get(sort_by, lambda rs: (-rs[0]["rating"], _km(user, rs[0])))
    results.sort(key=keyfn)
    cards = [_restaurant_card(user, r, safe) for r, safe in results[:limit]]

    # Nothing in the user's own city for a dish or cuisine they asked for? Look in the other cities, and say so,
    # because the dataset is uneven (e.g. Pune has no paneer biryani) and a silent "no results" helps nobody.
    if not cards and not blocked and city is None and not query and (dish or cuisine):
        wider = search_restaurants(user, dish=dish, cuisine=cuisine, city="any", veg_only=veg_only, min_rating=min_rating,
                                   max_price=max_price, spice_min=spice_min, spice_max=spice_max,
                                   max_eta_minutes=max_eta_minutes, open_only=open_only, sort_by="eta", limit=limit)
        if wider.restaurants:
            wider.notes.insert(0, f"Nothing matches in {user['city']}. These results are from OTHER cities, so delivery would "
                                  "take many hours: tell the user plainly and ask before building a cart from them.")
            wider.filters_applied["city"] = "any (fallback)"
            return wider
    if not cards and blocked:
        notes.append("Matching dishes exist but every one is blocked by this user's diet or allergens. "
                     "Explain that, then offer a safe alternative (search again with a different dish or cuisine).")
    if not cards and not blocked and not notes:
        notes.append("Nothing matches. Relax one filter (price, spice, ETA or cuisine) or search another dish.")
    if where_city and not cards and cuisine:
        notes.append(f"There may be no {cuisine} restaurant in {where_city}.")
    # keep the blocked list short and unique by dish name
    seen, short = set(), []
    for b in blocked:
        if b.name not in seen:
            seen.add(b.name)
            short.append(b)
    return SearchResult(restaurants=cards, total_matches=len(results), filters_applied=applied,
                        blocked_matches=short[:5], notes=notes)


def get_menu(user: dict, restaurant_id: str, *, veg_only: bool = False, max_price: int | None = None,
             spice_min: int | None = None, spice_max: int | None = None, query: str | None = None) -> MenuResult:
    cat = get_catalog()
    r = cat.restaurant(restaurant_id)
    if not r:
        raise DomainError("RESTAURANT_NOT_FOUND", f"No restaurant with id {restaurant_id!r}.",
                          "Use search_restaurants to find a valid id (R001 to R120).", 404)
    f = {"dish": query, "veg_only": veg_only, "max_price": max_price, "spice_min": spice_min, "spice_max": spice_max}
    safe, blocked = [], []
    for d in cat.menu[r["id"]]:
        if not _dish_matches(d, f):
            continue
        probs = _problems(user, d)
        if probs:
            blocked.append(BlockedDish(id=d["id"], name=d["name"], restaurant_id=r["id"], restaurant_name=r["name"],
                                       reasons=[p.reason for p in probs]))
        else:
            safe.append(d)
    notes = []
    if not r["is_open"]:
        notes.append(f"{r['name']} is closed right now and cannot take orders. Suggest another restaurant.")
    if blocked:
        notes.append(f"{len(blocked)} dish(es) hidden because of this user's diet or allergens.")
    return MenuResult(restaurant=_restaurant_card(user, r, safe), dishes=[_dish_card(d) for d in safe],
                      blocked=blocked[:15], notes=notes)


# =====================================================================================
# Cart   (M1: every cart belongs to exactly one user)
# =====================================================================================
def _cart_rows(user_id: str):
    return get_db().all("SELECT dish_id, restaurant_id, qty, eaters FROM cart_items WHERE user_id=? ORDER BY dish_id", (user_id,))


HOST_EATER = "@host"


def user_is_eater(user: dict, eaters_json: str) -> bool:
    return HOST_EATER in json.loads(eaters_json)


def _build_cart(user: dict) -> Cart:
    cat = get_catalog()
    rows = _cart_rows(user["id"])
    if not rows:
        return Cart(restaurant_id=None, restaurant_name=None, lines=[], subtotal=0, delivery_fee=0, total=0,
                    eta_minutes=None, over_budget=False, above_high_value_threshold=False,
                    warnings=["Your cart is empty."])
    r = cat.restaurants[rows[0]["restaurant_id"]]
    lines, warnings = [], []
    for row in rows:
        d = cat.dishes[row["dish_id"]]
        lines.append(CartLine(dish_id=d["id"], name=d["name"], quantity=row["qty"], unit_price=d["price"],
                              line_total=d["price"] * row["qty"], prep_minutes=d["prep_minutes"],
                              for_people=[("You" if n == HOST_EATER else n) for n in json.loads(row["eaters"])] if row["eaters"] else []))
        # group-merged rows were already checked against each EATER's own profile (see app/groups.py);
        # the host's profile only applies to dishes the host is going to eat.
        for p in (_problems(user, d) if (not row["eaters"] or user_is_eater(user, row["eaters"])) else []):
            warnings.append(f"{d['name']} {p.reason}. Remove it before ordering.")
    subtotal = sum(line.line_total for line in lines)
    fee = config.DELIVERY_FEE
    total = subtotal + fee
    km = _km(user, r)
    if not r["is_open"]:
        warnings.append(f"{r['name']} is closed right now.")
    if km > 60:
        warnings.append(f"{r['name']} is {km:.0f} km from your address, so delivery will take very long.")
    over = bool(user["budget"] and total > user["budget"])
    if over:
        warnings.append(f"Total Rs {total} is above your budget of Rs {user['budget']}.")
    return Cart(restaurant_id=r["id"], restaurant_name=r["name"], lines=lines, subtotal=subtotal, delivery_fee=fee,
                total=total, eta_minutes=policy.eta_minutes(max(line.prep_minutes for line in lines), km),
                over_budget=over, above_high_value_threshold=total > config.HIGH_VALUE_THRESHOLD, warnings=warnings)


def view_cart(user: dict) -> Cart:
    return _build_cart(user)


def add_to_cart(user: dict, dish_id: str, quantity: int = 1, mode: str = "add", replace_cart: bool = False) -> Cart:
    cat = get_catalog()
    dish = cat.dish(dish_id)
    if not dish:
        raise DomainError("DISH_NOT_FOUND", f"No dish with id {dish_id!r}.",
                          "Get valid dish ids from get_menu or search_restaurants.", 404)
    if mode not in ("add", "set"):
        raise DomainError("INVALID_MODE", "mode must be 'add' or 'set'.", status=422)
    if not isinstance(quantity, int) or quantity < (0 if mode == "set" else 1) or quantity > config.MAX_QTY_PER_ITEM:
        raise DomainError("INVALID_QUANTITY", f"quantity must be between {0 if mode == 'set' else 1} and "
                          f"{config.MAX_QTY_PER_ITEM}.", status=422)
    r = cat.restaurants[dish["restaurant_id"]]
    db = get_db()
    existing = {row["dish_id"]: row for row in _cart_rows(user["id"])}

    if mode == "set" and quantity == 0:                       # removing is always allowed
        db.run("DELETE FROM cart_items WHERE user_id=? AND dish_id=?", (user["id"], dish["id"]))
        return _build_cart(user)

    # ---- the guardrails: these run for EVERY caller, whatever the model "wants" ----
    problems = _problems(user, dish)
    if problems:
        code = problems[0].code
        log_event(user["id"], "BLOCKED_ADD", {"dish": dish["name"], "dish_id": dish["id"], "code": code,
                                              "reasons": [p.reason for p in problems]})
        raise DomainError(code, f"{dish['name']} {problems[0].reason}. It was NOT added.",
                          "Pick a different dish. get_menu only lists safe dishes.", 409)
    if not r["is_open"]:
        raise DomainError("RESTAURANT_CLOSED", f"{r['name']} is closed and cannot take orders.",
                          "Suggest an open restaurant.", 409)
    if config.STRICT_DELIVERY_AREA and r["city"] != user["city"]:
        raise DomainError("OUT_OF_DELIVERY_AREA", f"{r['name']} is in {r['city']}; you are in {user['city']}.", status=409)
    if existing and next(iter(existing.values()))["restaurant_id"] != r["id"]:
        if not replace_cart:
            raise DomainError("CART_RESTAURANT_MISMATCH",
                              "Your cart has items from another restaurant. A cart can hold one restaurant only.",
                              "Ask the user, then call add_to_cart again with replace_cart=true to start a new cart.", 409)
        db.run("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
        existing = {}
    new_qty = quantity if mode == "set" else min(existing[dish["id"]]["qty"] + quantity if dish["id"] in existing else quantity,
                                                  config.MAX_QTY_PER_ITEM)
    db.run("INSERT INTO cart_items(user_id,dish_id,restaurant_id,qty) VALUES(?,?,?,?) "
           "ON CONFLICT(user_id,dish_id) DO UPDATE SET qty=excluded.qty", (user["id"], dish["id"], r["id"], new_qty))
    return _build_cart(user)


def _cart_hash(user_id: str) -> str:
    rows = _cart_rows(user_id)
    raw = "|".join(f"{r['restaurant_id']}:{r['dish_id']}x{r['qty']}:{r['eaters'] or ''}" for r in rows)
    return hashlib.sha256(raw.encode()).hexdigest()


# =====================================================================================
# Checkout   (M3: place_order can NEVER succeed without a valid, unexpired confirmation id)
# =====================================================================================
def preview_order(user: dict, max_total: int | None = None) -> OrderPreview:
    cart = _build_cart(user)
    if not cart.lines:
        raise DomainError("EMPTY_CART", "The cart is empty.", "Add dishes first with add_to_cart.", 409)
    blocking = [w for w in cart.warnings if "Remove it before ordering" in w or "is closed" in w]
    if blocking:
        raise DomainError("CART_NOT_ORDERABLE", " ".join(blocking), "Fix the cart, then call preview_order again.", 409)
    if max_total is not None and cart.total > max_total:
        raise DomainError("OVER_REQUESTED_LIMIT", f"The cart total Rs {cart.total} is above the limit of Rs {max_total} "
                          "the user asked for.", "Remove or swap items, then preview again.", 409)
    reasons = policy.second_confirmation_reasons(cart.total, user["budget"])
    cid = "cnf_" + secrets.token_urlsafe(12)
    now = time.time()
    snapshot = {"lines": [line.model_dump() for line in cart.lines], "subtotal": cart.subtotal,
                "delivery_fee": cart.delivery_fee, "eta_minutes": cart.eta_minutes}
    db = get_db()
    with db.transaction() as tx:
        # only the newest preview is valid: older ones can never be used again
        tx.conn.execute("UPDATE confirmations SET state='SUPERSEDED' WHERE user_id=? AND state IN ('ISSUED','PROMPTED')",
                        (user["id"],))
        tx.conn.execute(
            "INSERT INTO confirmations(id,user_id,cart_hash,restaurant_id,total,snapshot,reasons,state,created_at,expires_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, user["id"], _cart_hash(user["id"]), cart.restaurant_id, cart.total, json.dumps(snapshot),
             json.dumps(reasons), "ISSUED", now, now + config.CONFIRMATION_TTL_SECONDS))
    if reasons:
        log_event(user["id"], "HIGH_VALUE_GATE", {"total": cart.total, "reasons": reasons})
        step = ("Show the user this summary and ask for confirmation. Because the total is high, you must then ASK AGAIN "
                "once more with the exact total before calling place_order.")
    else:
        step = "Show the user this summary and wait for an explicit yes. Only then call place_order with confirmation_id."
    return OrderPreview(confirmation_id=cid, expires_in_seconds=config.CONFIRMATION_TTL_SECONDS,
                        restaurant_id=cart.restaurant_id, restaurant_name=cart.restaurant_name, lines=cart.lines,
                        subtotal=cart.subtotal, delivery_fee=cart.delivery_fee, total=cart.total,
                        eta_minutes=cart.eta_minutes, deliver_to=user["address_text"],
                        requires_second_confirmation=bool(reasons), second_confirmation_reasons=reasons, next_step=step)


def place_order(user: dict, confirmation_id: str, confirm_high_value: bool = False) -> Order:
    cat = get_catalog()
    db = get_db()
    arm_only = None
    order_id = None
    with db.transaction() as tx:
        c = tx.conn.execute("SELECT * FROM confirmations WHERE id=? AND user_id=?",
                            (confirmation_id or "", user["id"])).fetchone()
        # Unknown id and someone-else's id get the SAME answer, so ids cannot be probed.
        if c is None:
            log_event(user["id"], "CONFIRMATION_REJECTED", {"why": "unknown"})
            raise DomainError("INVALID_CONFIRMATION", "That confirmation id is not valid.",
                              "Call preview_order, show the user the summary, and use the id it returns.", 409)
        if c["state"] == "USED":
            prior = tx.conn.execute("SELECT id FROM orders WHERE confirmation_id=?", (c["id"],)).fetchone()
            if prior:      # a retry of the same successful call returns the same order (idempotent)
                order_id = prior["id"]
        if order_id is None:
            if c["state"] in ("SUPERSEDED", "EXPIRED") or time.time() > c["expires_at"]:
                tx.conn.execute("UPDATE confirmations SET state='EXPIRED' WHERE id=? AND state!='USED'", (c["id"],))
                raise DomainError("CONFIRMATION_EXPIRED", "This confirmation has expired or was replaced.",
                                  "Call preview_order again and ask the user to confirm the new summary.", 409)
            if c["cart_hash"] != _cart_hash(user["id"]):
                tx.conn.execute("UPDATE confirmations SET state='SUPERSEDED' WHERE id=?", (c["id"],))
                raise DomainError("CART_CHANGED", "The cart changed after the user confirmed.",
                                  "Call preview_order again so the user confirms what is actually in the cart.", 409)
            r = cat.restaurants[c["restaurant_id"]]
            if not r["is_open"]:
                raise DomainError("RESTAURANT_CLOSED", f"{r['name']} is closed and cannot take orders.", status=409)
            snap = json.loads(c["snapshot"])
            for line in snap["lines"]:        # re-check the profile: it may have changed since the preview
                eats = not line.get("for_people") or "You" in line["for_people"]     # group dishes were checked per eater
                if eats and _problems(user, cat.dishes[line["dish_id"]]):
                    raise DomainError("CART_NOT_ORDERABLE", f"{line['name']} no longer fits this user's profile.", status=409)
            reasons = json.loads(c["reasons"])
            if reasons:
                if c["state"] == "ISSUED":
                    # first attempt: we only ARM the gate. A confirm_high_value flag passed blindly in the
                    # same call as the first "yes" does nothing, so a model cannot skip the second question.
                    tx.conn.execute("UPDATE confirmations SET state='PROMPTED' WHERE id=?", (c["id"],))
                    arm_only = (c["total"], reasons)
                elif not confirm_high_value:
                    arm_only = (c["total"], reasons)
            if arm_only is None:
                order_id = "ORD-" + uuid.uuid4().hex[:8].upper()
                prep = max(line["prep_minutes"] for line in snap["lines"])
                km = _km(user, r)
                tx.conn.execute(
                    "INSERT INTO orders(id,user_id,restaurant_id,items,subtotal,delivery_fee,total,prep_minutes,"
                    "travel_minutes,eta_minutes,placed_at,confirmation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order_id, user["id"], r["id"], json.dumps(snap["lines"]), snap["subtotal"], snap["delivery_fee"],
                     c["total"], prep, policy.travel_minutes(km), policy.eta_minutes(prep, km), time.time(), c["id"]))
                tx.conn.execute("UPDATE confirmations SET state='USED' WHERE id=?", (c["id"],))
                tx.conn.execute("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
    if arm_only:
        total, reasons = arm_only
        raise DomainError("SECOND_CONFIRMATION_REQUIRED",
                          f"This order is Rs {total} ({', '.join(reasons)}). The user must confirm a second time.",
                          f"Ask the user again, quoting the total of Rs {total}. Only after they say yes again, call "
                          "place_order with the same confirmation_id and confirm_high_value=true.", 409)
    return _order_view(user, order_id)


# =====================================================================================
# Orders and the delivery simulator   (M2)
# =====================================================================================
STAGES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")


def _stage_minutes(order) -> dict[str, float]:
    """Simulated minutes at which each stage begins. PLACED -> ACCEPTED -> PREPARING -> OUT -> DELIVERED."""
    return {"PLACED": 0.0, "ACCEPTED": 1.0, "PREPARING": 2.0,
            "OUT_FOR_DELIVERY": float(order["prep_minutes"]), "DELIVERED": float(order["eta_minutes"])}


def order_status(order, now: float | None = None) -> tuple[str, float]:
    """The simulator. Status is a pure function of (placed_at, now), so it needs no background worker,
    survives restarts, and a sleeping free host catches up instantly when it wakes."""
    if order["cancelled_at"]:
        return "CANCELLED", 0.0
    now = now or time.time()
    elapsed = max(0.0, (now - order["placed_at"]) * config.SIM_SPEED / 60.0)
    status = "PLACED"
    for name, start in _stage_minutes(order).items():
        if elapsed >= start:
            status = name
    return status, elapsed


def _order_view(user: dict, order_id: str, message: str = "") -> Order:
    row = get_db().one("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user["id"]))
    if not row:
        raise DomainError("ORDER_NOT_FOUND", f"No order {order_id!r} on your account.",
                          "Orders can only be seen by the user who placed them.", 404)
    cat = get_catalog()
    status, elapsed = order_status(row)
    r = cat.restaurants[row["restaurant_id"]]
    stages = _stage_minutes(row)
    lines = [CartLine(**line) for line in json.loads(row["items"])]
    remaining = 0 if status in ("DELIVERED", "CANCELLED") else max(0, int(row["eta_minutes"] - elapsed + 0.999))
    can_cancel = status in ("PLACED", "ACCEPTED", "PREPARING")
    text = message or {
        "PLACED": "Order placed. Waiting for the restaurant to accept.",
        "ACCEPTED": "The restaurant accepted your order.",
        "PREPARING": "Your food is being prepared.",
        "OUT_FOR_DELIVERY": "Your order is on its way.",
        "DELIVERED": "Delivered. Enjoy your meal!",
        "CANCELLED": "This order was cancelled.",
    }[status]
    return Order(order_id=row["id"], status=status, restaurant_id=r["id"], restaurant_name=r["name"], lines=lines,
                 total=row["total"], eta_minutes=row["eta_minutes"], minutes_remaining=remaining, can_cancel=can_cancel,
                 timeline=[TimelineEntry(status=s, at_minute=stages[s], reached=(elapsed >= stages[s] and status != "CANCELLED"))
                           for s in STAGES], deliver_to=user["address_text"], message=text)


def track_order(user: dict, order_id: str | None = None) -> Order:
    if not order_id:
        row = get_db().one("SELECT id FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT 1", (user["id"],))
        if not row:
            raise DomainError("NO_ORDERS", "You have not placed any orders yet.", status=404)
        order_id = row["id"]
    return _order_view(user, order_id)


def cancel_order(user: dict, order_id: str) -> Order:
    db = get_db()
    with db.transaction() as tx:
        row = tx.conn.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user["id"])).fetchone()
        if not row:
            raise DomainError("ORDER_NOT_FOUND", f"No order {order_id!r} on your account.", status=404)
        status, _ = order_status(row)
        if status == "CANCELLED":
            return _order_view(user, order_id)                # cancelling twice is harmless
        if status not in ("PLACED", "ACCEPTED", "PREPARING"):
            raise DomainError("CANNOT_CANCEL", f"The order is already {status} and can no longer be cancelled.", status=409)
        tx.conn.execute("UPDATE orders SET cancelled_at=? WHERE id=?", (time.time(), order_id))
    return _order_view(user, order_id, "Order cancelled. No charge was made.")


def list_orders(user: dict, limit: int = 20) -> list[Order]:
    rows = get_db().all("SELECT id FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT ?", (user["id"], limit))
    return [_order_view(user, r["id"]) for r in rows]


def recent_security_events(user: dict, limit: int = 20) -> list[dict]:
    rows = get_db().all("SELECT ts,kind,detail FROM security_events WHERE user_id=? ORDER BY id DESC LIMIT ?",
                        (user["id"], limit))
    return [{"ts": r["ts"], "kind": r["kind"], "detail": json.loads(r["detail"])} for r in rows]


# =====================================================================================
# Bonus: time-of-day suggestions (computed by code from the user's profile, so every one is safe for them)
# =====================================================================================
MEAL_CUISINES = {"breakfast": ("South Indian", "Healthy"), "lunch": ("Biryani", "North Indian", "South Indian"),
                 "evening snacks": ("Street Food", "Desserts"), "dinner": ("North Indian", "Chinese", "Biryani", "Seafood"),
                 "a late-night bite": ("Street Food", "Chinese", "Desserts")}


def suggestions(user: dict, meal: str, limit: int = 4) -> list[dict]:
    """Best-rated OPEN restaurants in the user's city, each with the best dish that is SAFE for this user
    (diet, allergens, budget). Cuisines that suit the time of day come first; others only fill the gaps."""
    cat = get_catalog()
    wanted = MEAL_CUISINES.get(meal, ())
    out = []
    for r in cat.restaurants.values():
        if not r["is_open"] or r["city"] != user["city"]:
            continue
        safe = [d for d in cat.menu[r["id"]] if not _problems(user, d) and (not user["budget"] or d["price"] <= user["budget"])]
        if safe:
            best = max(safe, key=lambda d: (d["rating"], -d["price"]))
            out.append({"restaurant_id": r["id"], "restaurant": r["name"], "cuisine": r["cuisine"], "rating": r["rating"],
                        "dish_id": best["id"], "dish": best["name"], "price": best["price"], "for": meal if r["cuisine"] in wanted else None})
    out.sort(key=lambda x: (x["for"] is None, -x["rating"], x["price"]))
    return out[:limit]
