"""Group orders (bonus): the host shares a link, friends pick dishes WITHOUT an account, the host reviews and orders.

The part most people would get wrong: every friend has their own diet and allergies. A pick is checked against
THAT friend's profile, by the same policy code as everything else, the moment it is made and again at merge time.
The host's own profile only applies to dishes the host eats. Placing the order still goes through the normal
preview -> yes -> place_order gate, so a link can never place an order by itself."""
from __future__ import annotations

import json
import re
import secrets
import time

from . import config, policy, service
from .catalog import get_catalog
from .db import get_db
from .service import HOST_EATER, DomainError

MAX_GUESTS, MAX_PICKS = 12, 60


def _name(raw: str) -> str:
    name = re.sub(r"[^\w .'-]", "", (raw or "").strip(), flags=re.UNICODE)[:24].strip()
    if not name or name.lower() in {"you", "host", "@host"}:
        raise DomainError("INVALID_NAME", "Please give a short first name (letters only).", status=422)
    return name


def _group(code: str, *, open_only: bool = True) -> dict:
    row = get_db().one("SELECT * FROM groups WHERE code=?", ((code or "").strip(),))
    if not row:
        raise DomainError("GROUP_NOT_FOUND", "This group link is not valid.", status=404)
    if open_only and row["status"] != "OPEN":
        raise DomainError("GROUP_CLOSED", "The host has already closed this group order.", status=409)
    return dict(row)


def create_group(host: dict, restaurant_id: str) -> dict:
    r = get_catalog().restaurant(restaurant_id)
    if not r:
        raise DomainError("RESTAURANT_NOT_FOUND", f"No restaurant {restaurant_id!r}.", status=404)
    if not r["is_open"]:
        raise DomainError("RESTAURANT_CLOSED", f"{r['name']} is closed, so a group order cannot start.", status=409)
    code = secrets.token_urlsafe(9)                      # unguessable: the link IS the invitation
    get_db().run("INSERT INTO groups(code,host_id,restaurant_id,status,created_at) VALUES(?,?,?,?,?)",
                 (code, host["id"], r["id"], "OPEN", time.time()))
    return {"code": code, "path": f"/g/{code}", "restaurant_id": r["id"], "restaurant_name": r["name"]}


def public_view(code: str, diet: str | None = None, allergens: list[str] | None = None) -> dict:
    """What a friend sees. If they say what they eat, the menu is already filtered for them."""
    g = _group(code, open_only=False)
    r = get_catalog().restaurants[g["restaurant_id"]]
    diet_n = policy.normalize_diet(diet) if diet else None
    allergens_n = policy.normalize_allergens(allergens or [])
    menu = []
    for d in get_catalog().menu[r["id"]]:
        bad = policy.dish_violations(d, diet_n, allergens_n) if diet_n else []
        menu.append({"id": d["id"], "name": d["name"], "price": d["price"], "veg_type": d["veg_type"],
                     "allergens": d["allergens"], "spice_level": d["spice_level"],
                     "ok_for_you": not bad, "why_not": bad[0].reason if bad else None})
    rows = get_db().all("SELECT guest, dish_id, qty FROM group_picks WHERE code=? ORDER BY guest", (code,))
    people: dict[str, list] = {}
    for p in rows:
        people.setdefault(p["guest"], []).append({"dish_id": p["dish_id"], "name": get_catalog().dishes[p["dish_id"]]["name"],
                                                   "qty": p["qty"], "price": get_catalog().dishes[p["dish_id"]]["price"]})
    return {"code": code, "status": g["status"], "restaurant": {"id": r["id"], "name": r["name"], "cuisine": r["cuisine"],
            "city": r["city"], "is_open": r["is_open"]}, "menu": menu, "people": people,
            "total": sum(x["qty"] * x["price"] for v in people.values() for x in v)}


def add_pick(code: str, guest: str, diet: str, allergens: list[str], dish_id: str, qty: int = 1, host: dict | None = None) -> dict:
    g = _group(code)
    if host is not None:                                  # the host eats too, using their saved profile
        if host["id"] != g["host_id"]:
            raise DomainError("FORBIDDEN", "Only the host can pick as the host.", status=403)
        name, diet_n, allergens_n = HOST_EATER, host["diet"], list(host["allergens"])
    else:
        name, diet_n, allergens_n = _name(guest), policy.normalize_diet(diet), policy.normalize_allergens(allergens or [])
    dish = get_catalog().dish(dish_id)
    if not dish or dish["restaurant_id"] != g["restaurant_id"]:
        raise DomainError("DISH_NOT_IN_GROUP", "That dish is not on this restaurant's menu.", status=404)
    if not isinstance(qty, int) or not 0 <= qty <= 10:
        raise DomainError("INVALID_QUANTITY", "quantity must be 0 to 10.", status=422)
    db = get_db()
    if qty == 0:
        db.run("DELETE FROM group_picks WHERE code=? AND guest=? AND dish_id=?", (code, name, dish["id"]))
        return public_view(code)
    bad = policy.dish_violations(dish, diet_n, allergens_n)
    if bad:
        service.log_event(g["host_id"], "GROUP_PICK_BLOCKED", {"guest": name if name != HOST_EATER else "host",
                          "dish": dish["name"], "reasons": [b.reason for b in bad]})
        raise DomainError(bad[0].code, f"{dish['name']} {bad[0].reason}. It was NOT added for {name if name != HOST_EATER else 'you'}.",
                          "Pick something marked OK for you.", 409)
    guests = {r["guest"] for r in db.all("SELECT DISTINCT guest FROM group_picks WHERE code=?", (code,))}
    n_picks = db.one("SELECT COUNT(*) c FROM group_picks WHERE code=?", (code,))["c"]
    if (name not in guests and len(guests) >= MAX_GUESTS) or n_picks >= MAX_PICKS:
        raise DomainError("GROUP_FULL", "This group order is full.", status=409)
    db.run("INSERT INTO group_picks(code,guest,diet,allergens,dish_id,qty) VALUES(?,?,?,?,?,?) "
           "ON CONFLICT(code,guest,dish_id) DO UPDATE SET qty=excluded.qty, diet=excluded.diet, allergens=excluded.allergens",
           (code, name, diet_n, json.dumps(allergens_n), dish["id"], qty))
    return public_view(code)


def merge_into_cart(host: dict, code: str):
    """Host turns everyone's picks into ONE cart. Every pick is re-checked against its owner's profile first."""
    g = _group(code)
    if g["host_id"] != host["id"]:
        raise DomainError("FORBIDDEN", "Only the host can build the order from this group.", status=403)
    r = get_catalog().restaurants[g["restaurant_id"]]
    if not r["is_open"]:
        raise DomainError("RESTAURANT_CLOSED", f"{r['name']} is closed.", status=409)
    rows = get_db().all("SELECT * FROM group_picks WHERE code=?", (code,))
    if not rows:
        raise DomainError("GROUP_EMPTY", "Nobody has picked anything yet.", status=409)
    merged: dict[str, dict] = {}
    for p in rows:
        d = get_catalog().dishes[p["dish_id"]]
        bad = policy.dish_violations(d, p["diet"], json.loads(p["allergens"]))      # defence in depth: check again
        if bad:
            raise DomainError(bad[0].code, f"{d['name']} {bad[0].reason} for {p['guest']}.", status=409)
        m = merged.setdefault(d["id"], {"qty": 0, "eaters": []})
        m["qty"] = min(m["qty"] + p["qty"], config.MAX_QTY_PER_ITEM)
        m["eaters"].append(p["guest"])
    db = get_db()
    with db.transaction() as tx:
        tx.conn.execute("DELETE FROM cart_items WHERE user_id=?", (host["id"],))
        for did, m in merged.items():
            tx.conn.execute("INSERT INTO cart_items(user_id,dish_id,restaurant_id,qty,eaters) VALUES(?,?,?,?,?)",
                            (host["id"], did, r["id"], m["qty"], json.dumps(sorted(set(m["eaters"])))))
        tx.conn.execute("UPDATE groups SET status='MERGED' WHERE code=?", (code,))
    return service.view_cart(host)
