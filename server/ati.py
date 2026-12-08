import asyncio
import collections
import itertools
import json
import os
from contextvars import ContextVar
import httpx
from scoring import DISTRICTS


class ATIWebError(RuntimeError):
    pass


class ATIWebAuthRequired(ATIWebError):
    pass


TOKEN = os.environ.get("ATI_TOKEN", "")
CLIENT_ID_SET = bool(os.environ.get("ATI_CLIENT_ID"))
CLIENT_ID = os.environ.get("ATI_CLIENT_ID") or "5464422"
HEAD = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json",
        "User-Agent": f"ati_integrator_{os.environ.get('ATI_INTEGRATOR_ID', '5464422')}"}
client = httpx.AsyncClient(headers=HEAD, timeout=30, follow_redirects=True)
search_response_bytes = ContextVar("search_response_bytes", default=0)

via_ext = ContextVar("via_ext", default=False)
ext_user = ContextVar("ext_user", default=0)
EXT_JOBS: dict[int, asyncio.Queue] = collections.defaultdict(asyncio.Queue)
EXT_WAITING: dict[int, asyncio.Future] = {}
_ext_ids = itertools.count(1)
EXT_TIMEOUT = 90


async def ext_search(body, label=""):
    job_id = next(_ext_ids)
    EXT_WAITING[job_id] = asyncio.get_running_loop().create_future()
    await EXT_JOBS[ext_user.get()].put({"id": job_id, "body": body, "label": label})
    try:
        r = await asyncio.wait_for(EXT_WAITING[job_id], EXT_TIMEOUT)
    except TimeoutError:
        raise ATIWebError("Браузер не ответил: не закрывайте вкладку приложения, пока идёт поиск") from None
    finally:
        EXT_WAITING.pop(job_id, None)
    if r.get("error"):
        raise ATIWebError(f"Расширение: {r['error']}")
    data = r.get("data") or {}
    if data.get("isUserAuthorized") is False:
        raise ATIWebAuthRequired("Войдите в АТИ в этом браузере и нажмите кнопку ещё раз")
    loads = data.get("loads", [])
    for load in loads:
        load["publicOnly"] = False
    return loads, data.get("totalItems", 0), len(json.dumps(data).encode())


def ext_answer(job_id, result):
    fut = EXT_WAITING.get(job_id)
    if fut and not fut.done():
        fut.set_result(result)


async def search(truck, page):
    if not via_ext.get():
        raise ATIWebError("Поиск по АТИ идёт через расширение браузера — установите «Логистик — поиск на АТИ»")
    loads, total, response_bytes = await ext_search(search_body(truck, page), truck.get("name") or truck.get("label", ""))
    search_response_bytes.set(response_bytes)
    return loads, total


def _range_filter(lo, hi):
    out = {}
    if lo is not None and lo > 0:
        out["min"] = lo
    if hi is not None and hi > 0:
        out["max"] = hi
    return out or None


def _geo_filter(geo_type, geo_id, district_code, city_id, radius, exact=False):
    if district_code in DISTRICTS:
        return {"type": 5, "exact_only": True, "list_id": DISTRICTS[district_code][1], "list_type": 0}
    if geo_type in (0, 1) and geo_id:
        out = {"id": int(geo_id), "type": int(geo_type)}
        if exact:
            out["exact_only"] = True
        return out
    if city_id:
        out = {"id": int(city_id), "type": 2, "radius": min(int(radius or 150), 999)}
        if exact:
            out["exact_only"] = True
        return out
    return None


def search_body(truck, page):
    date_option = truck.get("date_option") or "today-plus"
    dates = {"date_option": date_option}
    if date_option == "manual":
        if truck.get("date_from"):
            dates["date_from"] = f"{str(truck['date_from'])[:10]}T00:00:00"
        if truck.get("date_to"):
            dates["date_to"] = f"{str(truck['date_to'])[:10]}T00:00:00"

    extra = 0
    if truck.get("pay_with_rate"):
        extra |= 1
    if truck.get("pay_prepay"):
        extra |= 2
    if truck.get("pay_cash"):
        extra |= 8 | 1
    if truck.get("pay_without_rate"):
        extra |= 512
    if truck.get("pay_nds"):
        extra |= 1024 | 1
    if truck.get("pay_no_nds"):
        extra |= 2048 | 1

    f = {
        "dates": dates,
        "sorting_type": int(truck.get("sorting_type") or 2),
        "extra_params": extra,
    }

    origin = _geo_filter(
        truck.get("from_geo_type"), truck.get("from_geo_id"), truck.get("from_district"),
        truck.get("city_id"), truck.get("radius"), bool(truck.get("from_exact")),
    )
    if origin:
        f["from"] = origin

    dest = _geo_filter(
        truck.get("to_geo_type"), truck.get("to_geo_id"), truck.get("to_district"),
        truck.get("to_city_id"), truck.get("to_radius") or 150, bool(truck.get("to_exact")),
    )
    if dest:
        f["to"] = dest

    if rl := _range_filter(truck.get("route_length_min"), truck.get("route_length_max")):
        f["route_length"] = rl

    bm = int(truck.get("body_mask") or 0)
    if bm > 0:
        f["truck_type"] = str(bm) if bm >= 2**53 else bm

    lt = int(truck.get("loading_type") or 0)
    if lt > 0:
        f["loading_type"] = str(lt)

    if truck.get("cargo_types"):
        f["cargo_types"] = [int(x) for x in truck["cargo_types"]]

    if w := _range_filter(truck.get("weight_min"), truck.get("capacity")):
        f["weight"] = w
    if v := _range_filter(truck.get("volume_min"), truck.get("volume_max")):
        f["volume"] = v
    if ln := _range_filter(truck.get("length_min"), truck.get("length_max")):
        f["length"] = ln
    if wd := _range_filter(truck.get("width_min"), truck.get("width_max")):
        f["width"] = wd
    if hg := _range_filter(truck.get("height_min"), truck.get("height_max")):
        f["height"] = hg

    if truck.get("pallets"):
        f["pallets"] = int(truck["pallets"])
    if truck.get("with_dimensions"):
        f["with_dimensions"] = True
    if truck.get("dogruz") == "ltl":
        f["dogruz"] = True
    elif truck.get("dogruz") == "ftl":
        f["dogruz"] = False

    rate = {}
    if truck.get("rate_total"):
        rate["rate_total"] = int(truck["rate_total"])
    if truck.get("rate_per_km"):
        rate["rate_per_km"] = int(truck["rate_per_km"])
    if rate:
        f["rate"] = {"currency_id": 1, **rate}
        extra |= 1

    koniki = truck.get("koniki") or "any"
    if koniki == "include":
        extra |= 256
        f["logging_truck"] = {"type": "include"}
    elif koniki == "exclude":
        f["logging_truck"] = {"type": "exclude"}

    round_trip = truck.get("round_trip") or "any"
    if round_trip == "include":
        extra |= 4
        f["round_trip"] = {"type": "include"}
    elif round_trip == "exclude":
        f["round_trip"] = {"type": "exclude"}

    if truck.get("hide_permanent"):
        extra |= 128
        f["permanent_cargo_applications"] = {"type": "exclude"}
    if truck.get("exclude_tenders"):
        f["exclude_tenders"] = True
    if truck.get("hide_team_driving"):
        f["team_driving"] = {"type": "exclude"}

    adr_mode = truck.get("adr_mode") or "any"
    if adr_mode == "include":
        extra |= 64
        adr_ids = sorted({int(x) for x in (truck.get("adr_classes") or []) if 1 <= int(x) <= 9})
        f["adr"] = {"type": "include", **({"ids": adr_ids} if adr_ids and len(adr_ids) < 9 else {})}
    elif adr_mode == "exclude":
        f["adr"] = {"type": "exclude"}

    f["extra_params"] = extra

    if truck.get("with_auction"):
        f["with_auction"] = True

    firm = {}
    if truck.get("firm_rating") and 1 <= int(truck["firm_rating"]) <= 5:
        firm["firm_rating"] = int(truck["firm_rating"])
    if truck.get("without_claims"):
        firm["is_without_claims"] = True
    if truck.get("firm_ati_id"):
        aid = int(truck["firm_ati_id"])
        firm["ati_id"] = aid
        firm["firm_name"] = str(aid)
    if firm:
        f["firm"] = firm

    if truck.get("change_date") and 1 <= int(truck["change_date"]) <= 5:
        f["change_date"] = int(truck["change_date"])

    return {"page": page, "items_per_page": 10, "exclude_geo_dicts": True, "filter": f}


async def me():
    r = await client.get("https://api.ati.su/v1.0/firms/contacts")
    r.raise_for_status()
    c = r.json()[0]
    return {"ati_id": c["ati_id"], "contact_id": c["id"], "name": c["name"]}


async def open_chat(alias, name, firm_name):
    r = await client.post("https://api.ati.su/messenger/1.1/chats/",
                          json={"channel_type": "dialog", "ati_id": alias, "name": name, "description": firm_name})
    r.raise_for_status()
    return r.json()["id"]


async def send(chat_id, text):
    r = await client.post(f"https://api.ati.su/messenger/1.2/chats/{chat_id}/messages",
                          files={"text": (None, text)})
    r.raise_for_status()
    return r.json()


async def history(chat_id, since=None):
    params = {"num": 50, **({"since": since} if since else {})}
    r = await client.get(f"https://api.ati.su/messenger/1.1/chats/{chat_id}/history/", params=params)
    r.raise_for_status()
    return r.json()

