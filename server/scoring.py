from datetime import date, datetime
from math import radians, sin, cos, asin, sqrt

MOSCOW_CENTER = (55.7558, 37.6173)
ROAD_FACTOR = 1.25
MONEY = {1: "с НДС", 23: "на карту", 2: "без НДС", 3: "наличными", 0: "запрос"}
MAX_RADIUS = 999
SHORT_KM = 100

DISTRICTS = {
    "ЦФО": ("Центральный", "ee634ef8-e210-e311-b4ec-00259038ec34",
            "москв москов белгород брянск владимир воронеж иванов калуж костром курск липецк орлов рязан смолен "
            "тамбов твер тульск тула ярослав"),
    "УФО": ("Уральский", "54654ef8-e210-e311-b4ec-00259038ec34", "курган свердлов екатеринбург тюмен челябин ханты ямал"),
    "ПФО": ("Приволжский", "7c654ef8-e210-e311-b4ec-00259038ec34",
            "нижегород нижний башкор марий мордов татарстан удмурт чуваш пермск пермь кировск оренбург пензен самар "
            "саратов ульянов"),
    "СЗФО": ("Северо-Западный", "6f5e4ef8-e210-e311-b4ec-00259038ec34",
             "петербург ленинград карел коми архангел вологод калинингр мурман новгород псков"),
    "ЮФО": ("Южный", "79644ef8-e210-e311-b4ec-00259038ec34", "адыге калмык крым краснодар астрахан волгоград ростов"),
    "СКФО": ("Северо-Кавказский", "9f654ef8-e210-e311-b4ec-00259038ec34",
             "дагестан ингуш кабардин карачаев осети чечен ставрополь"),
    "СФО": ("Сибирский", "1f654ef8-e210-e311-b4ec-00259038ec34",
            "алтай тыва тува хакас краснояр иркут кемеров кузбасс новосибир омск томск бурят забайкал"),
    "ДФО": ("Дальневосточный", "e1644ef8-e210-e311-b4ec-00259038ec34",
            "саха якут камчат примор хабаров амур магадан сахалин еврей чукот"),
}


def district(loc):
    loc = loc or {}
    name = str(loc.get("region") or loc.get("city") or "").lower()
    return next((code for code, (_, _id, stems) in DISTRICTS.items() if any(w in name for w in stems.split())), None)


def km(a, b):
    lat1, lon1, lat2, lon2 = map(radians, (*a, *b))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * asin(sqrt(h))


def _d(s):
    return datetime.fromisoformat(s[:10]).date() if s else None


def net_price(rate, vat):
    if rate.get("priceNoNds"):
        return rate["priceNoNds"]
    p = rate.get("price") or rate.get("priceNds") or 0
    if not p:
        return None
    return p / (1 + vat / 100) if rate.get("moneyType") == 1 else p


def gross_price(rate):
    return rate.get("price") or rate.get("priceNds") or None


def pay_terms(rate):
    out = []
    if rate.get("prepayEnabled") and rate.get("prepay"):
        out.append(f"предоплата {rate['prepay']}%")
    if rate.get("payOnUnload"):
        out.append("оплата на выгрузке")
    elif rate.get("payDaysEnabled") and rate.get("payDays"):
        out.append(f"отсрочка {rate['payDays']} дн.")
    return ", ".join(out)


def score(load, truck, rules, settings):
    reasons, s, blocked = [], 60, False

    def add(text, delta=0, kind=None):
        nonlocal s, blocked
        kind = kind or ("plus" if delta > 0 else "minus" if delta < 0 else "info")
        if kind == "block":
            blocked = True
        s += delta
        reasons.append({"t": text, "d": delta, "kind": kind})

    ld, un, cargo, firm = load["loading"], load["unloading"], load["load"], load.get("firm") or {}
    lpos = (ld["location"]["lat"], ld["location"]["lon"])
    upos = (un["location"]["lat"], un["location"]["lon"])
    dist = load["route"].get("distance") or km(lpos, upos) * ROAD_FACTOR

    dead = 0.0
    if truck.get("lat") is not None and truck.get("lon") is not None:
        straight = km((truck["lat"], truck["lon"]), lpos)
        dead = straight * ROAD_FACTOR
        if dead <= 30:
            add(f"Погрузка рядом с {'машиной' if truck.get('name') else 'точкой поиска'} (≈{dead:.0f} км)", 10)
        elif straight <= truck["radius"]:
            add(f"{'Холостой пробег' if truck.get('name') else 'От точки поиска'} ≈{dead:.0f} км", -round(dead / 30))
        else:
            add(f"Погрузка далеко: {straight:.0f} км по прямой при радиусе {truck['radius']}", kind="block")

    if truck.get("to_district"):
        got = district(un["location"])
        want = DISTRICTS.get(truck["to_district"], (truck["to_district"],))[0]
        if got == truck["to_district"]:
            add(f"Выгрузка в нужном округе ({want})", 5)
        elif got:
            add(f"Выгрузка не в {want} ФО ({DISTRICTS[got][0]})", kind="block")
        else:
            add(f"Не удалось понять, в {want} ФО ли выгрузка", -5)
    elif truck.get("to_lat") is not None and truck.get("to_lon") is not None:
        to_km, r = km(upos, (truck["to_lat"], truck["to_lon"])), truck.get("to_radius") or 150
        if to_km <= r:
            add(f"Выгрузка в нужном направлении: {truck.get('to_city_name') or 'город назначения'}", 5)
        else:
            add(f"Выгрузка в {to_km:.0f} км от {truck.get('to_city_name') or 'города назначения'} (радиус {r})", kind="block")

    free = max(_d(truck["free_from"]) or date.today(), date.today())
    last = _d(ld.get("lastDate")) or _d(ld.get("firstDate"))
    if last and last < free:
        add(f"Погрузка до {last:%d.%m}, машина свободна с {free:%d.%m}", kind="block")
    elif _d(ld.get("firstDate")) and (_d(ld["firstDate"]) - free).days > 3:
        add("Погрузка позже чем через 3 дня после освобождения", -8)

    h = cargo.get("height") or 0
    if h and truck.get("height") and h > truck["height"]:
        add(f"Высота груза {h} м > кузова {truck['height']} м", kind="block")
    if truck.get("capacity") and (cargo.get("weight") or 0) > truck["capacity"]:
        add(f"Вес {cargo['weight']} т > {truck['capacity']} т", kind="block")
    bm = int(truck.get("body_mask") or 0)
    if bm and int(load["truck"].get("carTypesBitSum") or 0) & bm == 0:
        add("Кузов не подходит", kind="block")

    rate = load["rate"]
    net = net_price(rate, settings["vat"])
    per_km = net / max(dist + dead, SHORT_KM) if net else None
    if dist < SHORT_KM:
        add(f"Короткий рейс ≈{dist:.0f} км — ставка за км посчитана как за {SHORT_KM} км", -10)
    partial = bool(load.get("publicOnly")) and per_km is None
    asked = partial and rate.get("moneyType") == 0
    mt = MONEY.get(rate.get("moneyType"), "—")
    if per_km is None:
        add("Без ставки: оценены только маршрут, вес, кузов и даты" if partial and not asked else "Ставка «запрос» — агент уточнит", -8)
    elif per_km > 500:
        add(f"Подозрительная ставка {per_km:.0f} ₽/км — похожа на опечатку или рекламу", -30, "minus")
    else:
        target = settings["min_rate_km"]
        ratio = per_km / target
        if ratio >= 1:
            top = 8 if dist < SHORT_KM else 35
            add(f"Ставка {per_km:.0f} ₽/км чистыми ({mt})" + (" — выше нормы" if ratio >= 1.15 else ""), min(top, round(8 + 30 * (ratio - 1))))
        else:
            add(f"Ставка {per_km:.0f} ₽/км — {'чуть ' if ratio >= 0.85 else ''}ниже нормы {target}", max(-35, round(-8 - 60 * (1 - ratio))))

    if km(upos, MOSCOW_CENTER) < 7:
        add("Выгрузка в центре Москвы — сложный заезд", -10)

    if not firm:
        add("Заказчик скрыт", -5)
    else:
        if (firm.get("userLists") or {}).get("black"):
            add("Фирма в вашем чёрном списке", kind="block")
        if firm.get("claims") and not any(r["active"] and "claims" in (r["match"], r.get("match2")) for r in rules):
            add(f"Претензии к фирме: {firm['claims']}", -15)
        if firm.get("isConfirmedShipper"):
            add("Подтверждённый грузовладелец", 6)
        elif (firm.get("profile") or "").startswith("эксп"):
            add("Экспедитор (посредник)", -3)
        if (firm.get("rating") or {}).get("score", 0) >= 4:
            add(f"Рейтинг АТИ {firm['rating']['score']}★", 4)
    if (load.get("similarCount") or 0) >= 15:
        add(f"Массовая рассылка: ещё {load['similarCount']} похожих", -12)

    for r in rules:
        if r["active"] and rule_hits(r, load):
            add(f"База знаний: {r['text']}", r.get("delta") or 0, "block" if r["block"] else None)

    s = max(0, min(100, round(s)))
    verdict = "filtered" if blocked or s < settings["threshold"] else "relevant"
    metrics = {"dist": round(dist), "dead": round(dead), "net": round(net) if net else None, "gross": gross_price(rate),
               "per_km": round(per_km, 1) if per_km else None, "money": mt, "partial": partial, "asked": asked, "pay": pay_terms(rate)}
    return s, verdict, reasons, metrics


def rule_hits(rule, load):
    m2 = rule.get("match2")
    return cond_hits(rule["match"], rule["value"], load) and (not m2 or m2 == "none" or cond_hits(m2, rule.get("value2"), load))


GEO_ALIASES = {"севастопол": "крым"}


def _place(loc):
    loc = loc or {}
    text = " ".join(str(loc.get(k) or "") for k in ("city", "region", "fullGeoName")).lower()
    return text + "".join(f" {extra}" for key, extra in GEO_ALIASES.items() if key in text)


def _age_hours(load):
    try:
        added = datetime.fromisoformat(load["addDate"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return None
    return (datetime.now(added.tzinfo) - added).total_seconds() / 3600


def cond_hits(m, v, load):
    v = (v or "").lower()
    firm = load.get("firm") or {}
    if m == "claims":
        return v.isdigit() and int(firm.get("claims") or 0) >= max(1, int(v))
    if m == "adr":
        return int(load["load"].get("adr") or 0) > 0
    if m == "pay_on_unload":
        return bool((load.get("rate") or {}).get("payOnUnload"))
    if m == "extra_points":
        return bool(load["loading"].get("extraLoadings") or load["unloading"].get("extraLoadings"))
    if m == "age_hours":
        age = _age_hours(load)
        return v.isdigit() and age is not None and age > int(v)
    field = {
        "firm_id": str(firm.get("id", "")),
        "firm_name": (firm.get("name") or "").lower(),
        "cargo": (load["load"].get("cargoType") or "").lower(),
        "load_city": _place(load["loading"].get("location")),
        "unload_city": _place(load["unloading"].get("location")),
        "note": (load.get("note") or "").lower(),
        "profile": (firm.get("profile") or "").lower(),
    }.get(m)
    if field is None:
        return False
    return field == v if m == "firm_id" else any(x.strip() and x.strip() in field for x in v.split("|"))


if __name__ == "__main__":
    truck = {"lat": 59.94, "lon": 30.32, "radius": 300, "free_from": date.today().isoformat(),
             "height": 2.7, "capacity": 20, "body_mask": 1}
    base = {"loading": {"location": {"lat": 59.93, "lon": 30.36, "city": "Санкт-Петербург"},
                        "firstDate": date.today().isoformat()},
            "unloading": {"location": {"lat": 55.48, "lon": 37.46, "city": "Андреевское"}},
            "load": {"weight": 20, "height": 0, "cargoType": "Кирпич"},
            "truck": {"carTypesBitSum": "129"}, "route": {"distance": 700},
            "firm": {"id": 7, "isConfirmedShipper": True, "rating": {"score": 5}}}
    st = {"vat": 22, "min_rate_km": 55, "threshold": 55}
    card = {**base, "rate": {"price": 48000, "moneyType": 23}}
    nds = {**base, "rate": {"price": 48000, "moneyType": 1}}
    assert score(card, truck, [], st)[0] > score(nds, truck, [], st)[0], "карта должна быть лучше НДС"
    tall = {**card, "load": {**card["load"], "height": 2.9}}
    assert score(tall, truck, [], st)[1] == "filtered"
    rule = {"active": 1, "match": "cargo", "value": "кирпич", "block": 1, "text": "кирпич не возим", "delta": 0}
    assert score(card, truck, [rule], st)[1] == "filtered"
    adr = {**card, "load": {**card["load"], "adr": 8}}
    no_adr = {"active": 1, "match": "adr", "value": "", "block": 1, "text": "ADR не возим", "delta": 0}
    assert score(adr, truck, [no_adr], st)[1] == "filtered" and score(card, truck, [no_adr], st)[1] == "relevant"
    crimea = {**card, "unloading": {"location": {"lat": 44.95, "lon": 34.1, "city": "Симферополь", "fullGeoName": "Симферополь, Республика Крым, Россия"}}}
    no_crimea = {"active": 1, "match": "unload_city", "value": "крым|донецк|запорож", "block": 1, "text": "", "delta": 0}
    assert cond_hits("unload_city", no_crimea["value"], crimea) and not cond_hits("unload_city", no_crimea["value"], card)
    sevastopol = {**card, "unloading": {"location": {"city": "Севастополь", "region": "Севастополь", "fullGeoName": "Севастополь, Россия"}}}
    assert cond_hits("unload_city", no_crimea["value"], sevastopol)
    assert cond_hits("age_hours", "24", {**card, "addDate": "2020-01-01T00:00:00Z"})
    assert not cond_hits("age_hours", "24", {**card, "addDate": datetime.now().astimezone().isoformat()})
    print("ok", score(card, truck, [], st)[:2], score(nds, truck, [], st)[:2])
