import asyncio
import json
import time
from datetime import date, timedelta

import pytest

import calls
import main

ORIG_NEGOTIATE = main.agent.negotiate

TODAY = date.today()
TOMORROW = (TODAY + timedelta(days=1)).isoformat()
UNLOAD = (TODAY + timedelta(days=3)).isoformat()
PHONE = "+79215550011"
SPB = {"CityName": "Санкт-Петербург", "CityId": 1, "Latitude": 59.9387, "Longitude": 30.3162}


def ati_load(lid="A1", firm=True):
    l = {"id": lid, "loadNumber": "777", "note": "", "similarCount": 0, "route": {"distance": 710},
         "loading": {"location": {"city": "Санкт-Петербург", "lat": 59.95, "lon": 30.33, "cityId": 1}, "firstDate": TOMORROW},
         "unloading": {"location": {"city": "Москва", "lat": 55.75, "lon": 37.62, "cityId": 3611}, "firstDate": UNLOAD},
         "load": {"cargoType": "ТНП", "weight": 10, "height": 2.4}, "truck": {"carTypesBitSum": 1},
         "rate": {"priceNds": 70000, "price": 70000, "moneyType": 1}}
    if firm:
        l["firm"] = {"id": 42, "name": "ООО Груз", "profile": "грузовладелец", "isConfirmedShipper": True,
                     "rating": {"score": 5}, "contacts": [{"id": 7, "name": "Ольга", "phones": [{"number": PHONE}]}]}
    return l


class FakeATI:
    def __init__(self, loads):
        self.loads, self.sent, self.chats = loads, [], []

    async def search(self, truck, page):
        return (self.loads, len(self.loads)) if page == 1 else ([], len(self.loads))

    async def open_chat(self, alias, name, firm_name):
        self.chats.append(alias)
        return f"chat-{len(self.chats)}"

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return {"id": f"msg-{len(self.sent)}", "ts": time.time()}

    async def history(self, chat_id, since=None):
        return []


def negotiate_fake(seen):
    async def negotiate(load, metrics, truck, goal, chat, notes, me_name):
        seen.append({"goal": goal, "chat": chat})
        called = [x["text"] for x in chat if x["text"].startswith("[РАСШИФРОВКА ЗВОНКА]")]
        if not called:
            return {"reply": "Добрый день! Груз актуален? Подскажите адрес и время погрузки.", "status": "waiting",
                    "summary": "Спросили актуальность", "facts": {k: None for k in ("actual", "price", "payment", "address", "time", "other")}}
        return {"reply": None, "status": "ready", "summary": "По звонку: актуален, 60 000 с НДС, 5 б.д.",
                "facts": {"actual": "актуален", "price": "60 000 ₽ с НДС", "payment": "5 банковских дней",
                          "address": None, "time": "завтра с 9:00", "other": None}}
    return negotiate


@pytest.fixture
def world(monkeypatch, make_client):
    for t in ("trucks", "loads", "dialogs", "messages", "rules", "kv", "calls", "do_not_call", "scans"):
        main.DB.execute(f"delete from {t}")
    main.STEPPING.clear()
    fake = FakeATI([ati_load()])
    for name in ("search", "open_chat", "send", "history"):
        monkeypatch.setattr(main.ati, name, getattr(fake, name))

    async def city(name):
        return SPB if "Петербург" in name else {"CityName": name, "CityId": 3611, "Latitude": 55.75, "Longitude": 37.62}
    monkeypatch.setattr(main, "city", city)
    seen = []
    monkeypatch.setattr(main.agent, "negotiate", negotiate_fake(seen))
    monkeypatch.setattr(main.asyncio, "sleep", lambda s, _r=asyncio.sleep: _r(0))
    monkeypatch.setenv("MOCK_CALL_SECONDS", "0")
    monkeypatch.setattr(main, "PHONE", main.telephony.MockProvider(main.apply_call_result))
    owner, logist = make_client("owner", "boss"), make_client("logist", "olga")
    return {"ati": fake, "seen": seen, "owner": owner, "logist": logist}


async def settle():
    for _ in range(50):
        await asyncio.sleep(0)
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if not pending and not main.TASKS:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def run(coro_fn):
    async def go():
        r = await coro_fn()
        await settle()
        return r
    return asyncio.run(go())


def truck_body(name, status="free", free_from=None):
    return {"name": name, "city_name": "Санкт-Петербург", "radius": 150, "body_mask": 1, "body_name": "тент",
            "height": 2.7, "capacity": 20, "free_from": free_from or TODAY.isoformat(), "status": status}


def test_acceptance_end_to_end(world):
    ati, owner, logist = world["ati"], world["owner"], world["logist"]

    assert owner.post("/api/trucks", json=truck_body("Volvo")).status_code == 200
    assert owner.post("/api/trucks", json=truck_body("Scania", "busy", (TODAY + timedelta(days=10)).isoformat())).status_code == 200
    trucks = {t["name"]: t for t in logist.get("/api/trucks").json()}
    assert trucks["Volvo"]["status"] == "free" and trucks["Scania"]["status"] == "busy"

    where, args = main.fleet.scan_filter()
    scanned = [t["name"] for t in main.q(f"select * from trucks where {where}", *args)]
    assert scanned == ["Volvo"]
    for t in main.q(f"select * from trucks where {where}", *args):
        run(lambda t=t: main.scan_truck(t))
    loads = logist.get("/api/loads").json()
    assert [l["id"] for l in loads] == ["A1"] and loads[0]["truck_id"] == trucks["Volvo"]["id"]

    run(main.auto_start)
    assert ati.sent == [] and main.q("select count(*) n from dialogs")[0]["n"] == 0
    assert run(main.call_tick) == []

    assert logist.put("/api/settings", json={"send_enabled": True}).status_code == 403
    assert logist.get("/api/users").status_code == 403
    assert "threshold" not in logist.get("/api/settings").json()

    r = owner.put("/api/settings", json={"send_enabled": True, "auto_start": True, "auto_score": 50, "call_enabled": True,
                                         "call_hours": "00:00-24:00", "call_after_min": 15})
    assert r.status_code == 200

    run(main.auto_start)
    d = logist.get("/api/dialogs").json()[0]
    assert d["status"] == "waiting" and d["chat_id"] == "chat-1" and ati.chats == ["42.7"]
    assert ati.sent and ati.sent[0][0] == "chat-1" and "актуален" in ati.sent[0][1]
    assert world["seen"][0]["goal"] == main.settings()["default_goal"].replace("{min_rate_km}", "55")

    assert run(main.call_tick) == []

    main.DB.execute("update messages set ts=? where dialog_id=?", (time.time() - 16 * 60, d["id"]))
    made = run(main.call_tick)
    assert [(x[0], x[2]) for x in made] == [(d["id"], None)]

    d = logist.get("/api/dialogs").json()[0]
    c = d["calls"][0]
    assert c["status"] == "done" and c["duration"] == 74 and c["cost"] > 0 and c["phone"] == PHONE
    assert main.telephony.MOCK_MARK in c["transcript"]
    assert "Шестьдесят тысяч" in c["transcript"]
    kinds = [m["kind"] for m in d["messages"]]
    assert kinds[-1] == "call" and "Шестьдесят тысяч" in d["messages"][-1]["text"]
    assert d["status"] == "ready" and d["facts"]["price"] == "60 000 ₽ с НДС"
    assert any(x["text"].startswith("[РАСШИФРОВКА ЗВОНКА]") for x in world["seen"][-1]["chat"])
    assert world["seen"][-1]["goal"] == world["seen"][0]["goal"]

    assert run(main.call_tick) == []

    r = logist.patch(f"/api/dialogs/{d['id']}", json={"status": "taken"})
    assert r.status_code == 200
    v = logist.get("/api/trucks").json()
    volvo = next(t for t in v if t["name"] == "Volvo")
    assert volvo["status"] == "busy" and volvo["free_from"] == UNLOAD and volvo["city_name"] == "Москва"

    acts = [(a["login"], a["action"]) for a in owner.get("/api/actions").json()]
    assert ("olga", "dialog_taken") in acts
    assert ("boss", "settings") in acts and ("boss", "truck_add") in acts

    main.DB.execute("update trucks set free_from=? where name='Volvo'", ((TODAY - timedelta(days=1)).isoformat(),))
    assert volvo["id"] in main.fleet.release_due(main.DB)
    assert main.q("select status from trucks where name='Volvo'")[0]["status"] == "free"


def mk_waiting_dialog(lid, phone=PHONE, minutes_silent=20):
    raw = ati_load(lid)
    raw["firm"]["contacts"][0]["phones"] = [{"number": phone}]
    main.DB.execute("insert into loads(id,truck_id,raw,score,verdict,reasons,metrics,status,updated) values(?,?,?,?,?,?,?,?,?)",
                    (lid, 1, json.dumps(raw), 90, "relevant", "[]", json.dumps({"dist": 710}), "dialog", time.time()))
    did = main.DB.execute("insert into dialogs(load_id,chat_id,goal,status,auto,created,updated) values(?,?,?,?,1,?,?)",
                          (lid, f"c-{lid}", "цель", "waiting", time.time(), time.time())).lastrowid
    main.DB.execute("insert into messages(id,dialog_id,mine,text,ts) values(?,?,?,?,?)",
                    (f"m-{lid}", did, 1, "Актуально?", time.time() - minutes_silent * 60))
    return did


def test_no_calls_outside_window_over_limit_or_dnc(world, monkeypatch):
    owner = world["owner"]
    owner.post("/api/trucks", json=truck_body("Volvo"))
    msk_03 = time.mktime(time.strptime(f"{TODAY.isoformat()} 03:00", "%Y-%m-%d %H:%M"))
    owner.put("/api/settings", json={"call_enabled": True, "call_hours": "09:00-19:00", "call_daily": 1})
    w1 = mk_waiting_dialog("W1", "+79215550001")
    monkeypatch.setattr(calls.time, "time", lambda: msk_03)
    assert run(main.call_tick) == []
    assert main.q("select count(*) n from calls")[0]["n"] == 0
    monkeypatch.undo()

    owner.put("/api/settings", json={"call_hours": "00:00-24:00"})
    w2 = mk_waiting_dialog("W2", "+79215550002")
    made = dict((x[0], x[2]) for x in run(main.call_tick))
    assert set(made) == {w1, w2}
    assert sorted([made[w1], made[w2]], key=str) == sorted([None, "дневной лимит звонков (1) исчерпан"], key=str)
    assert main.q("select count(*) n from calls")[0]["n"] == 1

    owner.put("/api/settings", json={"call_daily": 20})
    did = mk_waiting_dialog("W3", "+79215550003")
    owner.post("/api/dnc", json={"phone": "+7 921 555-00-03", "reason": "просили"})
    made = dict((x[0], x[2]) for x in run(main.call_tick))
    assert made[did] == "номер в стоп-листе"
    assert not main.q("select 1 from calls c join dialogs d on d.id=c.dialog_id where d.load_id='W3'")


def test_call_after_exactly_n_minutes(world):
    world["owner"].put("/api/settings", json={"call_enabled": True, "call_hours": "00:00-24:00", "call_after_min": 15})
    early = mk_waiting_dialog("E1", "+79215550021", minutes_silent=14.9)
    late = mk_waiting_dialog("E2", "+79215550022", minutes_silent=15.1)
    assert [x[0] for x in run(main.call_tick)] == [late] and early


def test_call_asks_not_to_call_goes_to_dnc(world, monkeypatch):
    owner = world["owner"]
    owner.put("/api/settings", json={"call_enabled": True, "call_hours": "00:00-24:00", "send_enabled": True})
    did = mk_waiting_dialog("D1", "+79215550009")
    run(main.call_tick)
    c = main.q("select * from calls where dialog_id=?", did)[0]

    async def result():
        await main.apply_call_result(c["id"], {"status": "done", "duration": 20,
                                               "transcript": "Агент: Добрый день!\nЗаказчик: Не звоните мне больше."})
    run(result)
    assert main.q("select 1 from do_not_call where phone='+79215550009'")


def test_chat_missing_but_phone_calls_right_away(world, monkeypatch):
    owner = world["owner"]
    owner.post("/api/trucks", json=truck_body("Volvo"))
    owner.put("/api/settings", json={"call_enabled": True, "call_hours": "00:00-24:00"})

    async def no_chat(*a):
        raise RuntimeError("мессенджер недоступен")
    monkeypatch.setattr(main.ati, "open_chat", no_chat)
    tid = main.q("select id from trucks")[0]["id"]
    main.DB.execute("insert into loads(id,truck_id,raw,score,verdict,reasons,metrics,status,updated) values(?,?,?,?,?,?,?,?,?)",
                    ("N1", tid, json.dumps(ati_load("N1")), 90, "relevant", "[]", json.dumps({"dist": 710}), "new", time.time()))
    r = world["logist"].post("/api/loads/N1/agent", json={"goal": "узнать ставку"})
    assert r.status_code == 200 and r.json()["chat_id"] is None
    made = run(main.call_tick)
    assert made and made[0][2] is None


def test_invalid_model_json_goes_to_summary(world, monkeypatch):
    import httpx
    world["owner"].post("/api/trucks", json=truck_body("Volvo"))
    did = mk_waiting_dialog("J1")
    monkeypatch.setattr(main.agent, "negotiate", ORIG_NEGOTIATE)
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setattr(main.llm, "TRANSPORT", httpx.MockTransport(
        lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "это не json"}}]})))
    run(lambda: main.agent_step(main.q("select * from dialogs where id=?", did)[0]))
    d = main.q("select * from dialogs where id=?", did)[0]
    assert d["status"] == "waiting" and "невалидный JSON" in d["summary"]


def test_step_error_before_model_is_visible(world):
    did = mk_waiting_dialog("J2")
    main.DB.execute("delete from trucks")
    run(lambda: main.agent_step(main.q("select * from dialogs where id=?", did)[0]))
    assert main.q("select summary from dialogs where id=?", did)[0]["summary"].startswith("Ошибка:")
