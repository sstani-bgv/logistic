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


def search_body(truck, page):
    body ={"page": page, "items_per_page": 10, "exclude_geo_dicts": True,
            "filter": {"from": {"id": truck["city_id"], "type": 2, "radius": min(truck["radius"], 999)},
                       "dates": {"date_option": "today-plus"}, "truck_type": truck["body_mask"],
                       "sorting_type": 2, "extra_params": 0}}
    if truck.get("to_district") in DISTRICTS:
        body["filter"]["to"] = {"type": 5, "exact_only": True, "list_id": DISTRICTS[truck["to_district"]][1], "list_type": 0}
    elif truck.get("to_city_id"):
        body["filter"]["to"] = {"id": truck["to_city_id"], "type": 2, "radius": min(truck.get("to_radius") or 150, 999)}
    if not truck["body_mask"]:
        body["filter"].pop("truck_type")
    if truck.get("capacity"):
        body["filter"]["weight"] = {"max": truck["capacity"]}
    return body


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

