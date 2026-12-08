import asyncio

import pytest

import main
from test_fleet import load_raw


@pytest.fixture(autouse=True)
def clean_search_data():
    for table in ("trucks", "loads", "rules", "kv", "scans"):
        main.DB.execute(f"delete from {table}")


def test_general_search_without_fleet_uses_filters_and_returns_real_shape(monkeypatch, make_client):
    async def city(name):
        return {"CityId": 1 if name == "СПб" else 3611, "Latitude": 59.94, "Longitude": 30.32}

    pages = []

    async def search(profile, page):
        assert profile["city_id"] == 1 and profile["to_city_id"] == 3611
        assert profile["body_mask"] == 0 and profile["capacity"] == 12
        pages.append(page)
        return [{**load_raw(), "publicOnly": True}], 123

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main, "human_pause", lambda: asyncio.sleep(0))
    monkeypatch.setattr(main.ati, "search", search)
    client = make_client("logist")
    response = client.post("/api/search", json={"city_name": "СПб", "to_city_name": "Москва",
                                               "body_mask": 0, "capacity": 12, "sorting_type": 2, "page": 2})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total"] == 123 and result["public_only"] is True
    assert result["loads"][0]["id"] == "L1" and len(result["loads"]) == 1
    assert pages == [4, 5, 6] and result["more"]
    assert main.q("select count(*) n from trucks")[0]["n"] == 0


def test_saved_search_profile_requires_owner_and_survives_read(make_client):
    owner = make_client("owner")
    profile = {"city_name": "Казань", "body_mask": 4, "capacity": 10, "default_mode": "trucks"}
    assert make_client("logist").put("/api/search/profile", json=profile).status_code == 403
    assert owner.put("/api/search/profile", json=profile).status_code == 200
    result = owner.get("/api/search/profile").json()
    assert result["routes"][0]["from_city"] == "Казань" and result["default_mode"] == "trucks"


def test_search_cache_avoids_requests_and_survives_failed_refresh(monkeypatch, make_client):
    import httpx
    requests = []

    async def city(name):
        return {"CityId": 1, "Latitude": 59.94, "Longitude": 30.32}

    async def search(profile, page):
        requests.append(page)
        if len(requests) > 1:
            raise httpx.ConnectError("provider unavailable")
        return [load_raw()], 1

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    client = make_client("logist")
    assert client.get("/api/search/cache").json() is None
    original = client.post("/api/search", json={"refresh": True}).json()
    assert original["updated_at"]
    assert client.post("/api/search", json={}).json() == original
    assert requests == [1]
    assert client.post("/api/search", json={"refresh": True}).status_code == 502
    assert client.get("/api/search/cache").json() == original


def test_cache_keeps_last_hundred_searches(monkeypatch, make_client):
    async def fetch(query):
        return {"loads": [], "total": 0, "page": query.page, "profile": query.model_dump(),
                "public_only": False}

    monkeypatch.setattr(main, "fetch_general_search", fetch)
    client = make_client("logist")
    for radius in range(100, 202):
        assert client.post("/api/search", json={"routes": [{"from_radius": radius}], "refresh": True}).status_code == 200
    keys = main.kv_get("search_cache_keys")
    assert len(keys) == 100
    assert len(main.q("select k from kv where k like 'search_cache:%'")) == 100
    latest = client.get("/api/search/cache").json()
    assert latest["profile"]["routes"][0]["from_radius"] == 201


def test_general_search_exposes_provider_failure(monkeypatch, make_client):
    import httpx

    async def city(name):
        return {"CityId": 1, "Latitude": 59.94, "Longitude": 30.32}

    async def search(profile, page):
        response = httpx.Response(403, request=httpx.Request("POST", "https://loads.ati.su/search"))
        response.raise_for_status()

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    response = make_client("logist").post("/api/search", json={})
    assert response.status_code == 502 and "403" in response.json()["detail"]
    assert main.health()["ati_search_ok"] is False


def test_hidden_rate_is_partial_and_rescored_with_own_rate(monkeypatch, make_client):
    from test_fleet import load_raw

    async def city(name):
        return {"CityId": 1, "Latitude": 59.94, "Longitude": 30.32}

    async def search(profile, page):
        return [{**load_raw(), "id": "pub", "rate": {"moneyType": 1}, "publicOnly": True}], 1
    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    c = make_client("logist")
    page = c.post("/api/search", json={}).json()
    l = page["loads"][0]
    assert l["metrics"]["partial"] and l["metrics"]["money"] == "с НДС" and not l["metrics"]["asked"]
    texts = " ".join(x["t"] for x in l["reasons"])
    assert "Без ставки" in texts and "точкой поиска" in texts and "машиной" not in texts

    def rate(**kw):
        return c.post("/api/search/rate", json={"load": l["raw"], "profile": page["profile"], "price": 90000, "money": 1, **kw})
    good, bad = rate().json(), rate(price=15000).json()
    assert not good["metrics"]["partial"] and good["metrics"]["gross"] == 90000 and good["metrics"]["per_km"] > 55
    assert good["score"] > l["score"] > bad["score"]
    assert rate(price=0).status_code == 422 and rate(money=9).status_code == 400 and rate(load={"id": "x"}).status_code == 400
    assert not main.q("select 1 from loads where id='pub'")


def test_public_pay_terms_and_request():
    from scoring import pay_terms, score
    from test_fleet import iso, load_raw
    p = {"lat": 59.94, "lon": 30.32, "radius": 150, "body_mask": 1, "capacity": 20, "height": 2.7, "free_from": iso(0)}
    st = {"vat": 22, "min_rate_km": 55, "threshold": 55}
    def m(**rate):
        _, _, why, x = score({**load_raw(), "rate": rate, "publicOnly": True}, p, [], st)
        return x, " ".join(r["t"] for r in why)
    x, why = m(moneyType=0)
    assert x["asked"] and x["money"] == "запрос" and "запрос" in why and "скрыта" not in why
    x, _ = m(moneyType=23, prepayEnabled=True, prepay=50, payDaysEnabled=True, payDays=5)
    assert x["money"] == "на карту" and x["pay"] == "предоплата 50%, отсрочка 5 дн."
    assert pay_terms({"payOnUnload": True, "payDaysEnabled": True, "payDays": 5}) == "оплата на выгрузке"
    assert pay_terms({"prepay": 50, "payDays": 5}) == ""


def test_take_general_load_under_truck(make_client):
    import json
    from test_fleet import truck
    tid = truck()
    raw = {**load_raw(), "id": "take-1", "firm": {"id": "1", "name": "Фирма", "contacts": [{"id": 1, "name": "Анна"}]}}
    main.kv_set("search_cache:test", json.dumps({"loads": [{"id": "take-1", "raw": raw}]}))
    main.kv_set("search_cache_keys", ["search_cache:test"])
    client = make_client("logist")
    r = client.post("/api/loads/take", json={"load_id": "take-1", "truck_id": tid})
    assert r.status_code == 200, r.text
    assert r.json()["truck_id"] == tid and r.json()["raw"]["firm"]["name"] == "Фирма"
    assert main.q("select truck_id from loads where id='take-1'")[0]["truck_id"] == tid
    assert client.post("/api/loads/take", json={"load_id": "nope", "truck_id": tid}).status_code == 404


def test_several_routes_each_with_own_radius(monkeypatch, make_client):
    coords = {"СПб": (1, 59.94, 30.32), "Москва": (3611, 55.75, 37.62), "Казань": (80, 55.78, 49.12)}

    async def city(name):
        cid, lat, lon = coords[name]
        return {"CityId": cid, "CityName": name, "Latitude": lat, "Longitude": lon}

    got = []

    async def search(profile, page):
        got.append((profile["city_id"], profile["radius"], profile["to_city_id"], profile["to_radius"]))
        return [{**load_raw(), "id": f"L{profile['city_id']}"}], 1

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    routes = [{"from_city": "СПб", "from_radius": 999, "to_city": "Москва", "to_radius": 50},
              {"from_city": "Казань", "from_radius": 300}]
    r = make_client("logist").post("/api/search", json={"routes": routes, "refresh": True})
    assert r.status_code == 200, r.text
    assert got == [(1, 999, 3611, 50), (80, 300, None, 150)]
    assert {l["id"]: l["route"] for l in r.json()["loads"]} == {"L1": 0, "L80": 1}
    over = make_client("logist").post("/api/search", json={"routes": [{"from_radius": 1000}]})
    assert over.status_code == 422


def test_old_saved_profile_becomes_one_route():
    p = main.SearchProfile.model_validate({"city_name": "Казань", "to_city_name": "Москва", "radius": 2000})
    r = p.routes[0]
    assert (r.from_city, r.from_radius, r.to_city, r.to_radius) == ("Казань", 999, "Москва", 150)


def test_truck_destination_saved_and_sent_to_ati(monkeypatch, make_client):
    coords = {"Тверь": (251, 56.86, 35.92), "Санкт-Петербург": (1, 59.94, 30.32)}

    async def city(name):
        cid, lat, lon = coords[name]
        return {"CityId": cid, "CityName": name, "Latitude": lat, "Longitude": lon}

    monkeypatch.setattr(main, "city", city)
    owner = make_client("owner")
    truck = {"name": "T", "city_name": "Тверь", "free_from": "2026-11-25", "radius": 999,
             "to_city_name": "Санкт-Петербург", "to_radius": 100}
    assert owner.post("/api/trucks", json={**truck, "radius": 1000}).status_code == 422
    assert owner.post("/api/trucks", json={**truck, "to_district": "XX"}).status_code == 422
    assert owner.post("/api/trucks", json=truck).status_code == 200
    t = main.q("select * from trucks")[0]
    assert (t["to_city_id"], t["to_lat"], t["to_radius"], t["to_district"]) == (1, 59.94, 100, None)
    assert main.ati.search_body(t, 1)["filter"]["to"] == {"id": 1, "type": 2, "radius": 100}
    assert owner.put(f"/api/trucks/{t['id']}", json={**truck, "to_district": "СЗФО"}).status_code == 200
    t = main.q("select * from trucks")[0]
    assert (t["to_city_name"], t["to_city_id"], t["to_district"]) == ("", None, "СЗФО")
    body = main.ati.search_body(t, 1)
    assert body["filter"]["to"] == {"type": 5, "exact_only": True, "list_type": 0,
                                    "list_id": "6f5e4ef8-e210-e311-b4ec-00259038ec34"}
    assert body["items_per_page"] == 10


def test_cached_result_from_old_version_gets_routes(make_client):
    import json
    old = {"loads": [], "total": 0, "page": 1, "public_only": False,
           "profile": {"city_name": "Санкт-Петербург", "to_city_name": "", "radius": 150, "body_mask": 1,
                       "capacity": 20, "height": 2.7, "default_mode": "general"}}
    main.kv_set("search_last_result", json.dumps(old))
    profile = make_client("logist").get("/api/search/cache").json()["profile"]
    assert profile["routes"][0]["from_city"] == "Санкт-Петербург" and profile["routes"][0]["from_radius"] == 150


def test_full_ati_criteria_serialized_for_extension(monkeypatch, make_client):
    async def city(name):
        return {"CityId": 1, "CityName": name, "Latitude": 59.94, "Longitude": 30.32}

    captured = []

    async def search(profile, page):
        captured.append(main.ati.search_body(profile, page))
        return [load_raw()], 1

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    payload = {
        "routes": [{
            "from_city": "Санкт-Петербург", "from_radius": 120, "from_exact": True,
            "to_city": "Ленинградская область", "to_geo_type": 1, "to_geo_id": 2, "to_exact": True,
        }],
        "body_mask": "144115188075855872",
        "loading_type": "7",
        "cargo_types": [46, 1],
        "weight_min": 5, "capacity": 20,
        "volume_min": 40, "volume_max": 90,
        "length_min": 10, "length_max": 13.6,
        "width_min": 2.4, "width_max": 2.5,
        "height_min": 2.5, "height": 3.0,
        "pallets": 33, "with_dimensions": True, "dogruz": "ftl",
        "date_option": "manual", "date_from": "2026-12-10", "date_to": "2026-12-15",
        "route_length_min": 300, "route_length_max": 1500,
        "pay_nds": True, "pay_prepay": True, "rate_total": 80000, "rate_per_km": 75,
        "koniki": "include", "round_trip": "exclude",
        "hide_permanent": True, "exclude_tenders": True, "hide_team_driving": True,
        "adr_mode": "include", "adr_classes": [3, 8],
        "with_auction": True,
        "firm_rating": 4, "without_claims": True, "firm_ati_id": 1094067,
        "change_date": 3, "sorting_type": 5,
        "refresh": True,
    }
    r = make_client("logist").post("/api/search", json=payload)
    assert r.status_code == 200, r.text
    f = captured[0]["filter"]
    assert f["from"] == {"id": 1, "type": 2, "radius": 120, "exact_only": True}
    assert f["to"] == {"id": 2, "type": 1, "exact_only": True}
    assert f["truck_type"] == "144115188075855872"
    assert f["loading_type"] == "7"
    assert f["cargo_types"] == [46, 1]
    assert f["weight"] == {"min": 5.0, "max": 20.0}
    assert f["volume"] == {"min": 40.0, "max": 90.0}
    assert f["length"] == {"min": 10.0, "max": 13.6}
    assert f["width"] == {"min": 2.4, "max": 2.5}
    assert f["height"] == {"min": 2.5, "max": 3.0}
    assert f["pallets"] == 33 and f["with_dimensions"] is True and f["dogruz"] is False
    assert f["dates"] == {"date_option": "manual", "date_from": "2026-12-10T00:00:00", "date_to": "2026-12-15T00:00:00"}
    assert f["route_length"] == {"min": 300, "max": 1500}
    assert f["rate"] == {"currency_id": 1, "rate_total": 80000, "rate_per_km": 75}
    assert f["extra_params"] == (1 | 2 | 1024 | 256 | 128 | 64)
    assert f["logging_truck"] == {"type": "include"}
    assert f["round_trip"] == {"type": "exclude"}
    assert f["permanent_cargo_applications"] == {"type": "exclude"}
    assert f["exclude_tenders"] is True
    assert f["team_driving"] == {"type": "exclude"}
    assert f["adr"] == {"type": "include", "ids": [3, 8]}
    assert f["with_auction"] is True
    assert f["firm"] == {"firm_rating": 4, "is_without_claims": True, "ati_id": 1094067, "firm_name": "1094067"}
    assert f["change_date"] == 3 and f["sorting_type"] == 5


def test_region_district_and_destination_only_search_scores_cleanly(monkeypatch, make_client):
    async def city(name):
        return {"CityId": 3611, "CityName": "Москва", "Latitude": 55.75, "Longitude": 37.62}

    captured = []

    async def search(profile, page):
        captured.append(main.ati.search_body(profile, page))
        return [load_raw()], 1

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main.ati, "search", search)
    r = make_client("logist").post("/api/search", json={
        "routes": [
            {"from_city": "", "to_city": "Москва", "to_radius": 80},
            {"from_city": "СЗФО — Северо-Западный ФО", "from_geo_type": 5, "from_geo_id": "СЗФО",
             "to_city": "Беларусь", "to_geo_type": 0, "to_geo_id": 3},
        ],
        "body_mask": 0, "capacity": None, "height": None,
        "adr_mode": "exclude", "dogruz": "ltl", "refresh": True,
    })
    assert r.status_code == 200, r.text
    assert "from" not in captured[0]["filter"] and captured[0]["filter"]["to"] == {"id": 3611, "type": 2, "radius": 80}
    assert captured[1]["filter"]["from"] == {"type": 5, "exact_only": True, "list_type": 0,
                                             "list_id": "6f5e4ef8-e210-e311-b4ec-00259038ec34"}
    assert captured[1]["filter"]["to"] == {"id": 3, "type": 0}
    assert captured[1]["filter"]["adr"] == {"type": "exclude"}
    assert captured[1]["filter"]["dogruz"] is True
    assert "weight" not in captured[1]["filter"] and "height" not in captured[1]["filter"]
    bad = make_client("logist").post("/api/search", json={"routes": [{"from_city": "", "to_city": ""}]})
    assert bad.status_code == 422


def test_geo_hints_returns_districts_and_gis_items(monkeypatch, make_client):
    async def suggest(prefix):
        return [
            {"type": 2, "region": {"id": 2, "name": "Ленинградская область"}, "country": {"id": 1, "name": "Россия"},
             "address": "Ленинградская область, Россия"},
            {"type": 1, "city": {"id": 1, "name": "Санкт-Петербург"}, "region": {"id": 152, "name": "Санкт-Петербург"},
             "country": {"id": 1, "name": "Россия"}, "address": "Санкт-Петербург, Россия"},
        ]

    monkeypatch.setattr(main, "ati_geo_suggest", suggest)
    r = make_client("logist").get("/api/geo?q=СЗФО")
    assert r.status_code == 200
    items = r.json()
    assert items[0] == {"label": "СЗФО — Северо-Западный ФО", "type": 5, "id": "СЗФО", "kind": "округ"}
    assert any(x["type"] == 1 and x["id"] == 2 and x["kind"] == "область" for x in items)
    assert any(x["type"] == 2 and x["id"] == 1 and x["label"] == "Санкт-Петербург" for x in items)


def test_global_ranking_pool_sorts_strictly_across_pages(monkeypatch, make_client):
    async def city(name):
        return {"CityId": 1, "CityName": name, "Latitude": 59.94, "Longitude": 30.32}

    calls = []

    def mk(i, price):
        raw = load_raw()
        return {**raw, "id": f"G{i}", "rate": {**raw["rate"], "price": price, "priceNds": price, "priceNoNds": price}}

    async def search(profile, page):
        calls.append((profile["sorting_type"], profile.get("change_date", 0), page))
        s = profile["sorting_type"]
        if s == 1:
            return [mk(i, 40000 + i * 2000) for i in range(20)], 300
        if s == 6:
            return [mk(100 + i, 90000 + i * 5000) for i in range(20)], 300
        return [mk(200 + i, 30000 + i * 1000) for i in range(20)], 300

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main, "human_pause", lambda: asyncio.sleep(0))
    monkeypatch.setattr(main.ati, "search", search)
    c = make_client("logist")

    p1 = c.post("/api/search", json={"refresh": True}).json()
    assert calls == [(2, 0, 1), (1, 2, 1), (6, 2, 1)]
    assert p1["ranked"] == 60 and p1["pages"] == 2 and p1["more"] is True and len(p1["loads"]) == 30

    calls.clear()
    p2 = c.post("/api/search", json={"page": 2}).json()
    assert calls == []  # instant flip from cached global pool
    assert p2["page"] == 2 and p2["more"] is False and len(p2["loads"]) == 30

    all_keys = [(x["score"], x["metrics"]["per_km"] or 0, x["metrics"]["gross"] or 0) for x in p1["loads"] + p2["loads"]]
    assert all_keys == sorted(all_keys, reverse=True)


def test_scan_truck_deep_first_scan_fetches_top_slices_then_quick_followup(monkeypatch):
    from test_fleet import truck
    tid = truck()
    t = main.q("select * from trucks where id=?", tid)[0]
    calls = []

    async def search(tr, page):
        calls.append((tr.get("sorting_type"), tr.get("change_date", 0), page))
        s = tr.get("sorting_type")
        return [{**load_raw(), "id": f"S{s}P{page}"}], 500

    monkeypatch.setattr(main.ati, "search", search)
    monkeypatch.setattr(main, "human_pause", lambda: asyncio.sleep(0))

    asyncio.run(main.scan_truck(t))
    assert (1, 2, 1) in calls and (6, 2, 1) in calls and (2, 0, 1) in calls

    calls.clear()
    asyncio.run(main.scan_truck(t))  # 2nd auto scan same day — quick fresh only
    assert calls == [(2, 0, 1)]

    calls.clear()
    asyncio.run(main.scan_truck(t, manual=True))  # manual click behaves identically — quick fresh only
    assert calls == [(2, 0, 1)]


def test_absurd_spam_rate_is_penalized_not_top():
    from scoring import score
    from test_fleet import iso
    p = {"lat": 59.94, "lon": 30.32, "radius": 150, "body_mask": 1, "capacity": 20, "height": 2.7, "free_from": iso(0)}
    st = {"vat": 22, "min_rate_km": 55, "threshold": 55}
    raw = load_raw()
    spam = {**raw, "rate": {**raw["rate"], "price": 90_000_000, "priceNds": 90_000_000, "priceNoNds": 73_000_000}}
    s, verdict, reasons, _ = score(spam, p, [], st)
    assert s < 55 and verdict == "filtered"
    assert any("Подозрительная ставка" in r["t"] for r in reasons)


def test_global_pool_paginates_when_small_pages_and_skips_covered_3h_slice(monkeypatch, make_client):
    async def city(name):
        return {"CityId": 1, "CityName": name, "Latitude": 59.94, "Longitude": 30.32}

    calls = []

    def mk(tag):
        return {**load_raw(), "id": tag}

    async def search(profile, page):
        s, cd = profile["sorting_type"], profile.get("change_date", 0)
        calls.append((s, cd, page))
        if s == 2:
            # 16 items/page (10 + 6 priority ads) out of 500 -> should paginate 3 pages
            return [mk(f"F{page}_{i}") for i in range(16)], 500
        if s == 1:
            # Only 25 loads in last 3h total, returned in 1 page -> covers cd=2, skips s=6!
            return [mk(f"H{i}") for i in range(25)], 25
        return [mk(f"X{i}") for i in range(25)], 25

    monkeypatch.setattr(main, "city", city)
    monkeypatch.setattr(main, "human_pause", lambda: asyncio.sleep(0))
    monkeypatch.setattr(main.ati, "search", search)
    r = make_client("logist").post("/api/search", json={"refresh": True})
    assert r.status_code == 200
    assert calls == [(2, 0, 1), (2, 0, 2), (2, 0, 3), (1, 2, 1)]
    assert r.json()["ranked"] == 48 + 25
