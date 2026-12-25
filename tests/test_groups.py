"""Group orders: every friend is checked against THEIR OWN diet and allergies, and the order still needs the normal yes."""
import httpx
import pytest

PEANUT_VEG, VEG_PLAIN, NONVEG_PLAIN = "D0010", "D0001", "D0002"     # all on restaurant R001


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def c(server):
    with httpx.Client(base_url=server.url, timeout=30) as client:
        yield client


def host_token(c):
    return c.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 5000}).json()["token"]


def pick(c, code, tok=None, **kw):
    return c.post(f"/api/groups/{code}/picks", json=kw, headers=H(tok) if tok else {})


def test_each_friend_is_checked_against_their_own_profile(c):
    tok = host_token(c)
    code = c.post("/api/groups", headers=H(tok), json={"restaurant_id": "R001"}).json()["code"]

    # Ravi eats everything: the peanut dish and the non-veg dish are fine FOR HIM
    assert pick(c, code, guest="Ravi", diet="nonveg", dish_id=PEANUT_VEG).status_code == 200
    assert pick(c, code, guest="Ravi", diet="nonveg", dish_id=NONVEG_PLAIN, quantity=2).status_code == 200
    # Meera is vegetarian with a peanut allergy: both are refused for her
    r = pick(c, code, guest="Meera", diet="veg", allergens=["peanuts"], dish_id=PEANUT_VEG)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALLERGEN_CONFLICT"
    r = pick(c, code, guest="Meera", diet="veg", allergens=["peanut"], dish_id=NONVEG_PLAIN)
    assert r.status_code == 409 and r.json()["error"]["code"] == "DIET_CONFLICT"
    assert pick(c, code, guest="Meera", diet="veg", allergens=["peanut"], dish_id=VEG_PLAIN).status_code == 200
    # the host's own picks use the host's saved profile, which a request body cannot override
    r = pick(c, code, tok, as_host=True, dish_id=PEANUT_VEG, diet="nonveg", allergens=[])
    assert r.status_code == 409
    assert pick(c, code, tok, as_host=True, dish_id=VEG_PLAIN).status_code == 200


def test_merge_keeps_guest_dishes_even_though_the_host_could_not_eat_them(c):
    tok = host_token(c)
    code = c.post("/api/groups", headers=H(tok), json={"restaurant_id": "R001"}).json()["code"]
    pick(c, code, guest="Ravi", diet="nonveg", dish_id=PEANUT_VEG)
    pick(c, code, tok, as_host=True, dish_id=VEG_PLAIN)
    cart = c.post(f"/api/groups/{code}/merge", headers=H(tok)).json()
    lines = {line["dish_id"]: line for line in cart["lines"]}
    assert lines[PEANUT_VEG]["for_people"] == ["Ravi"] and lines[VEG_PLAIN]["for_people"] == ["You"]
    assert cart["warnings"] == []                                      # the host's peanut allergy is not applied to Ravi's plate
    # the same dish added by the host for themselves is still blocked
    c.delete("/api/cart", headers=H(tok))
    r = c.post("/api/cart/items", headers=H(tok), json={"dish_id": PEANUT_VEG})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALLERGEN_CONFLICT"


def test_group_still_needs_the_normal_confirmation_and_closes_after_merge(c):
    tok = host_token(c)
    code = c.post("/api/groups", headers=H(tok), json={"restaurant_id": "R001"}).json()["code"]
    pick(c, code, guest="Ravi", diet="nonveg", dish_id=NONVEG_PLAIN)
    c.post(f"/api/groups/{code}/merge", headers=H(tok))
    assert c.get("/api/orders", headers=H(tok)).json() == [] or not c.get("/api/orders", headers=H(tok)).json()
    pv = c.post("/api/orders/preview", headers=H(tok), json={}).json()
    assert pv["confirmation_id"].startswith("cnf_")
    assert c.post("/api/orders", headers=H(tok), json={"confirmation_id": pv["confirmation_id"]}).status_code in (200, 201)
    assert pick(c, code, guest="Late", diet="nonveg", dish_id=NONVEG_PLAIN).status_code == 409     # group closed


def test_strangers_cannot_merge_or_pick_as_host_and_bad_input_is_rejected(c):
    tok, other = host_token(c), host_token(c)
    code = c.post("/api/groups", headers=H(tok), json={"restaurant_id": "R001"}).json()["code"]
    pick(c, code, guest="Ravi", diet="nonveg", dish_id=NONVEG_PLAIN)
    assert c.post(f"/api/groups/{code}/merge", headers=H(other)).status_code == 403
    assert c.post(f"/api/groups/{code}/picks", headers=H(other), json={"as_host": True, "dish_id": VEG_PLAIN}).status_code == 403
    assert c.post(f"/api/groups/{code}/picks", json={"as_host": True, "dish_id": VEG_PLAIN}).status_code == 401
    assert pick(c, code, guest="You", diet="nonveg", dish_id=NONVEG_PLAIN).status_code == 422       # cannot impersonate the host
    assert pick(c, code, guest="Ravi", diet="nonveg", dish_id="D0999").status_code == 404           # dish from another restaurant
    assert c.get("/api/groups/nope").status_code == 404
    assert c.post("/api/groups", headers=H(tok), json={"restaurant_id": "R999"}).status_code == 404


def test_time_of_day_suggestions_are_always_safe_for_the_user(c):
    from app import policy, service
    from app.catalog import get_catalog
    tok = c.post("/api/eval/token", json={"diet": "jain", "allergens": ["peanut", "dairy"], "city": "Mumbai", "budget": 400}).json()["token"]
    ctx = c.get("/api/genie/context", headers=H(tok)).json()
    assert ctx["suggestions"], "expected at least one suggestion in Mumbai"
    for s in ctx["suggestions"]:
        dish = get_catalog().dishes[s["dish_id"]]
        assert not policy.dish_violations(dish, "jain", ["peanut", "dairy"]) and dish["price"] <= 400
        assert get_catalog().restaurants[s["restaurant_id"]]["is_open"]
