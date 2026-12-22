import asyncio
import hmac
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time

os.environ.setdefault("TZ", "Europe/Moscow")
time.tzset()

import httpx
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

import agent
import llm
import ati
import auth
import calls
import fleet
import sip
import telephony
import voice
from urllib.parse import urlparse
from scoring import DISTRICTS, MAX_RADIUS, score

ROOT = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = sqlite3.connect(DATA_DIR / "data.db", check_same_thread=False, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.executescript("""
create table if not exists trucks(id integer primary key, name text, driver text, city_name text, city_id int,
  lat real, lon real, radius int, to_city_id int, to_city_name text, body_mask int, body_name text, height real,
  capacity real, free_from text, active int default 1);
create table if not exists loads(id text primary key, truck_id int, raw text, score int, verdict text, reasons text,
  metrics text, status text default 'new', reject_reason text, first_seen real, updated real);
create table if not exists rules(id integer primary key, match text, value text, block int, delta int, text text,
  source text, load_id text, active int default 1, created real);
create table if not exists dialogs(id integer primary key, load_id text, chat_id text, goal text, status text,
  summary text, facts text, auto int default 1, last_ts int default 0, created real, updated real);
create table if not exists messages(id text primary key, dialog_id int, mine int, text text, ts int);
create table if not exists kv(k text primary key, v text);
create table if not exists scans(ts real, truck_id int, seen int, total int);
""")

auth.init(DB)
calls.init(DB)
DB.execute("create table if not exists llm_usage(ts real, model text, prompt_tokens int, completion_tokens int, cost real)")
DB.execute("create table if not exists voice_usage(ts real, dialog_id int, seconds real, cost real, login text, reason text)")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


def migrate():
    cols = {r[1] for r in DB.execute("pragma table_info(trucks)")}
    if "status" not in cols:
        DB.execute("alter table trucks add column status text default 'free'")
        DB.execute("update trucks set status='busy' where free_from>?", (date.today().isoformat(),))
    for col, typ in (("to_lat", "real"), ("to_lon", "real"), ("to_radius", "int"), ("to_district", "text")):
        if col not in cols:
            DB.execute(f"alter table trucks add column {col} {typ}")
    DB.execute("update trucks set radius=999 where radius>999")
    dcols = {r[1] for r in DB.execute("pragma table_info(dialogs)")}
    if "draft" not in dcols:
        DB.execute("alter table dialogs add column draft text")
    if "fails" not in dcols:
        DB.execute("alter table dialogs add column fails int default 0")
    if "by_agent" not in dcols:
        DB.execute("alter table dialogs add column by_agent int default 0")
    if "phone" not in dcols:
        DB.execute("alter table dialogs add column phone text")
    if "match2" not in {r[1] for r in DB.execute("pragma table_info(rules)")}:
        DB.execute("alter table rules add column match2 text")
        DB.execute("alter table rules add column value2 text")
    if "transcript" not in {r[1] for r in DB.execute("pragma table_info(voice_usage)")}:
        DB.execute("alter table voice_usage add column transcript text")


migrate()
CALL_SCRIPT = """Как звонит наш логист — говори так же: быстро, коротко, без лишних слов.

— Здравствуйте, по загрузке звоню, с Питера в Мурманск. Актуально?
— Да, на воскресенье.
— А что везём? Какие там тонкости?
— Кока-кола, межсклад, выгрузка по приезду.
— Ага. Погрузка утром или можно после обеда?
— В любое время.
— Поняла. С НДС, без?
— С НДС.
— Сколько денег?
— Сто семьдесят три.
— Всё, поняла, спасибо!

— Здравствуйте, по загрузке звоню, с Питера в Североморск. Актуально?
— Да, на одиннадцатое.
— Только на одиннадцатое, раньше никак?
— Нет.
— А там трубы, да?
— Трубы.
— Пропуск в Североморск есть?
— Нет.
— Поняла, спасибо.

Частые вопросы заказчика и наши ответы:
— Машина в собственности? — Да, в собственности.
— Тент? — Да, тент.
— Когда машина будет? — Уточню и наберу вам."""

DEFAULTS = {"vat": 22, "min_rate_km": 55, "threshold": 55, "scan_minutes": 5, "pages": 4, "send_enabled": False, "company_info": "",
            "call_script": CALL_SCRIPT, "call_voice": "ivan", "call_role": "",
            "auto_start": False, "auto_score": 85, "auto_per_cycle": 1, "auto_daily": 3,
            "default_goal": "Узнать то, чего нет в объявлении: актуален ли груз; что за груз и вес; какая погрузка (зад/бок/верх) "
                            "и сколько ремней; со скольки до скольки работает склад; точный адрес погрузки; если ставка «запрос» — "
                            "какую дают. Если ставка ниже {min_rate_km} ₽/км чистыми — не торговаться, сразу отдать логисту.",
            "goal_presets": ["Груз ещё актуален? Сколько ставка и как платят",
                             "Точный адрес и время погрузки, нужна ли доверенность",
                             "Актуален ли и можно ли подвинуться по ставке до {min_rate_km} ₽/км"]}
DEFAULTS.update(calls.DEFAULTS)

SEED = [
    ("Volvo FH · А742КС", "Сергей", "Санкт-Петербург", 1, 59.9387, 30.3162, 150, 1, "тент", 2.7, 20, 0),
    ("Scania R450 · В118ОР", "Андрей", "Тверь", 251, 56.8587, 35.9208, 150, 1, "тент", 3.0, 20, 1),
    ("MAN TGX · Е905МН", "Игорь", "Великий Новгород", 138, 58.521, 31.2758, 200, 1, "тент", 2.7, 20, 0),
    ("DAF XF · К330ТТ", "Павел", "Ярославль", 290, 57.6264, 39.8934, 200, 1, "тент", 2.7, 20, 2),
]


def q(sql, *a):
    return [dict(r) for r in DB.execute(sql, a).fetchall()]


def settings():
    s = dict(DEFAULTS)
    for r in q("select * from kv"):
        if r["k"] in DEFAULTS:
            s[r["k"]] = json.loads(r["v"])
    return s


if os.environ.get("DEMO_SEED") == "1" and not q("select id from trucks limit 1"):
    for n, d, c, cid, lat, lon, rad, mask, body, h, cap, dd in SEED:
        DB.execute("insert into trucks(name,driver,city_name,city_id,lat,lon,radius,body_mask,body_name,height,capacity,free_from,status)"
                   " values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (n, d, c, cid, lat, lon, rad, mask, body, h, cap, (date.today() + timedelta(days=dd)).isoformat(),
                    "busy" if dd else "free"))

ME = {}
HEALTH = {k: {"ok": None, "err": "", "ts": 0.0} for k in ("ati", "ati_search", "llm", "phone")}


def mark(part, ok, err=""):
    old = HEALTH[part]
    err = str(err)[:300]
    if not ok and (old["ok"] is not False or old["err"] != err):
        log(f"{ {'ati': 'АТИ', 'ati_search': 'Поиск АТИ', 'llm': 'Модель', 'phone': 'Телефония'}[part] }: {err}", "error")
    HEALTH[part] = {"ok": ok, "err": "" if ok else err, "ts": time.time(), "user": search_user()}


def ati_err(e):
    if not ati.TOKEN:
        return "ATI_TOKEN не задан в .env — поиск и переписка не работают"
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 403:
            return "АТИ запретила доступ к этому методу (403) — проверьте разрешения интеграции"
        if code == 401:
            return f"АТИ отклонила токен ({code}) — проверьте ATI_TOKEN и тариф"
        return f"АТИ ответила {code}"
    if isinstance(e, httpx.TransportError):
        return f"АТИ недоступна: {type(e).__name__}"
    return f"{type(e).__name__}: {e}"


TASKS = set()
LOG = []


def search_user():
    return ati.ext_user.get() if ati.via_ext.get() else None


def use_ext():
    ati.via_ext.set(True)
    ati.ext_user.set((auth.current() or {}).get("id") or 0)


def mine(entry):
    return entry.get("user") in (None, (auth.current() or {}).get("id"))


def log(text, kind="info"):
    LOG.insert(0, {"ts": time.time(), "text": text, "kind": kind, "user": search_user() if kind == "error" else None})
    del LOG[200:]


async def human_pause():
    await asyncio.sleep(random.uniform(2.5, 6.0))


def _scanned_today(truck_id: int) -> bool:
    day = datetime.combine(date.today(), datetime.min.time()).timestamp()
    return bool(q("select 1 from scans where truck_id=? and ts>=? limit 1", truck_id, day))


async def scan_truck(t, deep=None, manual=False):
    st, rules = settings(), q("select * from rules where active=1")
    is_deep = (not _scanned_today(t["id"])) if deep is None else bool(deep)
    seen = total = 0
    seen_ids = set()

    def ingest(loads):
        nonlocal seen
        fresh = 0
        for l in loads:
            lid = l.get("id")
            if lid in seen_ids:
                continue
            seen_ids.add(lid)
            seen += 1
            try:
                s, verdict, reasons, m = score(l, t, rules, st)
            except Exception as e:
                log(f"Груз {lid} пропущен: {type(e).__name__}: {e}", "error")
                continue
            old = q("select truck_id, score, status from loads where id=?", lid)
            if not old:
                fresh += 1
            if old and old[0]["status"] != "new":
                DB.execute("update loads set raw=?, updated=? where id=?", (json.dumps(l, ensure_ascii=False), time.time(), lid))
                continue
            if old and old[0]["truck_id"] != t["id"] and old[0]["score"] >= s:
                continue
            DB.execute("""insert into loads(id,truck_id,raw,score,verdict,reasons,metrics,first_seen,updated)
                values(?,?,?,?,?,?,?,?,?) on conflict(id) do update set truck_id=excluded.truck_id, raw=excluded.raw,
                score=excluded.score, verdict=excluded.verdict, reasons=excluded.reasons, metrics=excluded.metrics,
                updated=excluded.updated""",
                       (lid, t["id"], json.dumps(l, ensure_ascii=False), s, verdict,
                        json.dumps(reasons, ensure_ascii=False), json.dumps(m), time.time(), time.time()))
        return fresh

    covered_all = False
    for page in range(1, st["pages"] + 1):
        try:
            loads, total = await ati.search({**t, "sorting_type": 2}, page)
        except ati.ATIWebAuthRequired:
            raise
        except ati.ATIWebError as e:
            if page == 1:
                raise
            log(f"{t['name']}: страница {page} АТИ не открылась ({e})", "error")
            break
        fresh = ingest(loads)
        per_page = max(len(loads), 10)
        if page * per_page >= total or not loads:
            covered_all = True
            break
        if not fresh:
            break
        if page < st["pages"]:
            await human_pause()

    extra_sorts = [(1, "топ ₽/км за 3ч"), (6, "топ ставка за 3ч")] if is_deep else []
    if not covered_all and total > 0:
        for sort_code, tag in extra_sorts:
            await human_pause()
            try:
                loads, _ = await ati.search({**t, "sorting_type": sort_code, "change_date": 2, "name": f"{t['name']} ({tag})"}, 1)
            except ati.ATIWebAuthRequired:
                raise
            except ati.ATIWebError as e:
                log(f"{t['name']} ({tag}): не открылось ({e})", "error")
                continue
            ingest(loads)

    DB.execute("insert into scans values(?,?,?,?)", (time.time(), t["id"], seen, total))
    mark("ati_search", True)
    mark("ati", True)
    log(f"{t['name']}: просмотрено {seen} грузов из {total} в радиусе {t['radius']} км от {t['city_name']}")


def rescore():
    st, rules, trucks = settings(), q("select * from rules where active=1"), {t["id"]: t for t in q("select * from trucks")}
    for l in q("select id, truck_id, raw from loads where status='new' and updated>=?", time.time() - LIST_TTL):
        t = trucks.get(l["truck_id"])
        if t:
            try:
                s, v, r, m = score(json.loads(l["raw"]), t, rules, st)
            except Exception as e:
                log(f"Груз {l['id']} не пересчитан: {type(e).__name__}: {e}", "error")
                continue
            DB.execute("update loads set score=?, verdict=?, reasons=?, metrics=? where id=?",
                       (s, v, json.dumps(r, ensure_ascii=False), json.dumps(m), l["id"]))


KEEP_LOADS_DAYS = 30


def purge_old_loads(now=None):
    edge = (now or time.time()) - KEEP_LOADS_DAYS * 86400
    n = DB.execute("delete from loads where status='new' and coalesce(updated, first_seen, 0)<? "
                   "and id not in (select load_id from dialogs)", (edge,)).rowcount
    if n:
        log(f"Удалено старых объявлений: {n} (старше {KEEP_LOADS_DAYS} дней, без переговоров)")
    return n


async def scan_once(manual=False):
    for tid in fleet.release_due(DB):
        log(f"Машина #{tid} освободилась по дате — снова ищем грузы")
    where, args = fleet.scan_filter()
    for t in q(f"select * from trucks where {where}", *args):
        try:
            await scan_truck(t, manual=manual)
        except ati.ATIWebAuthRequired:
            raise
        except Exception as e:
            mark("ati_search", False, f"поиск грузов: {ati_err(e)}")
            if ati.via_ext.get():
                raise
    await auto_start()


async def monitor():
    last_purge = 0.0
    while True:
        try:
            if time.time() - last_purge > 86400:
                purge_old_loads()
                last_purge = time.time()
            for tid in fleet.release_due(DB):
                log(f"Машина #{tid} освободилась по дате — грузы под неё найдутся при следующем обновлении")
        except Exception as e:
            log(f"Ошибка обслуживания: {e}", "error")
        await asyncio.sleep(300)


def dialog_ctx(d):
    l = q("select * from loads where id=?", d["load_id"])[0]
    t = q("select * from trucks where id=?", l["truck_id"])[0]
    return json.loads(l["raw"]), json.loads(l["metrics"]), t


def spawn(coro):
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(_task_done)


def _task_done(t):
    TASKS.discard(t)
    if not t.cancelled() and t.exception():
        log(f"Фоновая задача упала: {type(t.exception()).__name__}: {t.exception()}", "error")


STEPPING = set()
AGAIN = set()
FAIL_SQL = ("update dialogs set status=case when status='writing' then 'waiting' else status end, summary=?, "
            "fails=coalesce(fails,0)+1 where id=? and status in ('writing','waiting','ready')")


async def agent_step(d):
    if d["id"] in STEPPING:
        AGAIN.add(d["id"])
        return
    STEPPING.add(d["id"])
    try:
        while True:
            AGAIN.discard(d["id"])
            try:
                await _agent_step(d)
            except Exception as e:
                DB.execute(FAIL_SQL, (f"Ошибка: {type(e).__name__}: {e}", d["id"]))
                log(f"Ошибка агента в диалоге #{d['id']}: {e}", "error")
            if d["id"] not in AGAIN:
                break
            d = q("select * from dialogs where id=?", d["id"])[0]
    finally:
        STEPPING.discard(d["id"])
        AGAIN.discard(d["id"])


def prompt_inputs(d):
    load, m, t = dialog_ctx(d)
    t = {**t, "company_info": settings()["company_info"], "call_script": settings()["call_script"]}
    chat = [{"mine": bool(x["mine"]), "call": x.get("kind") == "call",
             "text": f"{agent.CALL_MARK} {x['text']}" if x.get("kind") == "call" else x["text"]}
            for x in q("select * from messages where dialog_id=? order by ts", d["id"])]
    notes = "; ".join(r["text"] for r in q("select text from rules where active=1"))
    goal = str(d["goal"] or "").replace("{min_rate_km}", str(settings()["min_rate_km"]))
    return load, m, t, goal, chat, notes


def instructions_for_call(d):
    load, m, t, goal, chat, _ = prompt_inputs(d)
    return agent.call_instructions(load, m, t, goal, chat, "", ME.get("name", "логист"), voice.effective(settings()["call_voice"]))


def greeting_for_call(d):
    load, *_ = prompt_inputs(d)
    return agent.greeting(load)


def safe_greeting(d):
    try:
        return greeting_for_call(d)
    except Exception:
        return None


def safe_instructions(d):
    try:
        return instructions_for_call(d)
    except Exception as e:
        log(f"Инструкции звонка по диалогу #{d['id']} не собрались: {type(e).__name__}: {e}", "error")
        return None


RISKY = re.compile(r"(?i)\b(подтверждаем|подтверждаю|забираем|договорились|бронируем|ставим машину|выезжаем)\b"
                   r"|\b(берём|берем|возьмём|возьмем)\b(?!\s+ли)|\b(нас|нам)\s+(устраивает|подходит)\b")


def risky_reply(reply, notes):
    if len(reply) > 600:
        return True
    if any(RISKY.search(s) for s in re.split(r"(?<=[.!…])\s+", reply) if s.strip() and not s.rstrip().endswith("?")):
        return True
    low = reply.lower()
    return any(len(frag) > 20 and frag in low for frag in (x.strip().lower() for x in notes.split(";")))


async def _agent_step(d):
    load, m, t, goal, chat, notes = prompt_inputs(d)
    prev = (q("select status from dialogs where id=?", d["id"]) or [{"status": "waiting"}])[0]["status"]
    if not DB.execute("update dialogs set status='writing', updated=? where id=? and status in ('writing','waiting','ready')",
                      (time.time(), d["id"])).rowcount:
        return
    try:
        res = await agent.negotiate(load, m, t, goal, chat, notes, ME.get("name", "логист"))
    except Exception as e:
        DB.execute("update dialogs set status=?, summary=?, fails=coalesce(fails,0)+1 where id=? and status='writing'",
                   ("ready" if prev == "ready" else "waiting", f"Ошибка агента: {e}", d["id"]))
        mark("llm", False, e)
        return
    mark("llm", True)
    now = q("select status from dialogs where id=?", d["id"])[0]["status"]
    if now in ("taken", "declined"):
        DB.execute("update dialogs set summary=?, facts=?, updated=? where id=?",
                   (res["summary"], json.dumps(res["facts"], ensure_ascii=False), time.time(), d["id"]))
        return
    hold = bool(res["reply"]) and risky_reply(res["reply"], notes)
    if hold:
        res["summary"] = f"⚠ Ответ задержан — проверьте черновик. {res['summary']}"
        log(f"Ответ агента по #{load.get('loadNumber')} похож на обещание — оставили черновиком для логиста", "agent")
    if res["reply"] and d["chat_id"] and settings()["send_enabled"] and not hold:
        try:
            msg = await ati.send(d["chat_id"], res["reply"])
        except Exception as e:
            mark("ati", False, f"отправка сообщения: {ati_err(e)}")
            raise
        DB.execute("insert or ignore into messages(id,dialog_id,mine,text,ts) values(?,?,?,?,?)", (msg["id"], d["id"], 1, res["reply"], msg["ts"]))
        DB.execute("update dialogs set last_ts=max(last_ts,?), draft=null where id=?", (msg["ts"], d["id"]))
        log(f"Агент → #{load.get('loadNumber')}: {res['reply']}", "agent")
    elif res["reply"] and d["chat_id"]:
        DB.execute("update dialogs set draft=? where id=?", (res["reply"], d["id"]))
        log(f"Черновик агента для #{load.get('loadNumber')} ждёт логиста", "agent")
    if not DB.execute("update dialogs set status=?, summary=?, facts=?, updated=?, fails=0 where id=? and status='writing'",
                      (res["status"], res["summary"], json.dumps(res["facts"], ensure_ascii=False), time.time(), d["id"])).rowcount:
        DB.execute("update dialogs set summary=?, facts=? where id=?",
                   (res["summary"], json.dumps(res["facts"], ensure_ascii=False), d["id"]))
        return
    if res["status"] == "ready":
        DB.execute("update loads set status='ready' where id=?", (d["load_id"],))
        log(f"Готово для логиста: #{load.get('loadNumber')} — {res['summary']}", "ready")
    elif res["status"] == "declined":
        DB.execute("update loads set status='declined' where id=?", (d["load_id"],))


def dialog_phone(d, raw):
    """Номер для звонка: ручной из диалога, иначе первый телефон заказчика в АТИ."""
    return d.get("phone") or calls.phone_of(raw)


def dnc_from_dialog(d, reason):
    l = q("select raw from loads where id=?", d["load_id"])
    phone = dialog_phone(d, json.loads(l[0]["raw"]) if l else {})
    if phone and not q("select 1 from do_not_call where phone=?", phone):
        DB.execute("insert or ignore into do_not_call values(?,?,?,?)", (phone, reason, time.time(), "агент"))
        log(f"{phone}: {reason} — номер в стоп-листе", "info")


def is_mine(user):
    me = str(ME.get("ati_id") or "")
    return bool(me) and str(user or "").split(".")[0] == me


FIRST_RETRY_SEC, FIRST_RETRIES = 300, 3


async def retry_failed(now=None):
    rows = q(f"select d.* from dialogs d where d.status='waiting' and d.auto=1 and d.chat_id is not null"
             f" and coalesce(d.fails,0) between 1 and ? and d.updated<? and (not exists(select 1 from messages m where m.dialog_id=d.id)"
             f" or (select m.mine from messages m where m.dialog_id=d.id order by {calls.TS_SEC} desc limit 1)=0)",
             FIRST_RETRIES, (now or time.time()) - FIRST_RETRY_SEC)
    for d in rows:
        log(f"Повторяем шаг агента в диалоге #{d['id']} после сбоя", "agent")
        await agent_step(d)
    return [d["id"] for d in rows]


async def poll_dialogs():
    while True:
        if not ME:
            try:
                ME.update(await ati.me())
                mark("ati", True)
            except Exception as e:
                mark("ati", False, f"аккаунт: {ati_err(e)}")
                await asyncio.sleep(60)
                continue
        await retry_failed()
        for d in q("select * from dialogs where status in ('waiting','ready') and chat_id is not null"):
            try:
                new = [x for x in await ati.history(d["chat_id"], d["last_ts"] or None)
                       if x.get("text") and not x.get("event") and x["ts"] > d["last_ts"]]
                mark("ati", True)
                incoming = False
                for x in sorted(new, key=lambda x: x["ts"]):
                    mine = is_mine(x.get("user"))
                    DB.execute("insert or ignore into messages(id,dialog_id,mine,text,ts) values(?,?,?,?,?)", (x["id"], d["id"], int(mine), x["text"], x["ts"]))
                    DB.execute("update dialogs set last_ts=max(last_ts,?) where id=?", (x["ts"], d["id"]))
                    incoming |= not mine
                    if not mine and calls.wants_no_calls(x["text"]):
                        dnc_from_dialog(d, "написали в чате АТИ: не звонить")
                if incoming:
                    log(f"Заказчик ответил в диалоге #{d['id']}", "reply")
                    fresh = q("select * from dialogs where id=?", d["id"])[0]
                    if fresh["auto"] and fresh["status"] == "waiting":
                        await agent_step(fresh)
            except Exception as e:
                log(f"Диалог #{d['id']}: переписка не прочиталась — {ati_err(e)}", "error")
                if isinstance(e, httpx.TransportError) or (isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403)):
                    mark("ati", False, f"чтение переписки: {ati_err(e)}")
        await asyncio.sleep(15)


RECORDINGS = DATA_DIR / "recordings"
CALL_RUB_PER_MIN = float(os.environ.get("CALL_RUB_PER_MIN", "3"))
SPEECH_RUB_PER_MIN = float(os.environ.get("SPEECH_RUB_PER_MIN") or voice.cfg()["rub_sec"] * 60)
ENV_WEBHOOK_SECRET = os.environ.get("TELEPHONY_WEBHOOK_SECRET", "")
if 0 < len(ENV_WEBHOOK_SECRET) < 32:
    log("TELEPHONY_WEBHOOK_SECRET короче 32 символов — используем секрет, созданный программой", "error")
    ENV_WEBHOOK_SECRET = ""


def kv_get(k, default=None):
    r = q("select v from kv where k=?", k)
    return json.loads(r[0]["v"]) if r else default


def kv_set(k, v):
    DB.execute("insert into kv values(?,?) on conflict(k) do update set v=excluded.v", (k, json.dumps(v)))


def webhook_secret():
    if ENV_WEBHOOK_SECRET:
        return ENV_WEBHOOK_SECRET
    s = kv_get("webhook_secret")
    if not s:
        s = secrets.token_hex(24)
        kv_set("webhook_secret", s)
    return s


def phone_cfg():
    return {"mode": kv_get("phone_mode") or os.environ.get("TELEPHONY") or "off",
            "url": kv_get("megafon_url") or "", "token": kv_get("megafon_key") or "", "user": kv_get("megafon_user") or "",
            "api": kv_get("megafon_api"), "number": kv_get("megafon_number") or ""}


def crm_token():
    s = kv_get("megafon_crm_token")
    if not s:
        s = secrets.token_hex(16)
        kv_set("megafon_crm_token", s)
    return s


def reload_phone():
    global PHONE
    PHONE = telephony.make(apply_call_result, phone_cfg())
    restart_line()
    return PHONE


LINE = None
LINE_ANSWER_SEC = 180


def line_cfg():
    e = sip.cfg_from_env()
    return {**e, "server": kv_get("sip_server") or e["server"], "login": kv_get("sip_login") or e["login"],
            "password": kv_get("sip_password") or e["password"]}


def pending_line_call():
    r = q("select * from calls where status in ('queued','ringing') and coalesce(started, created)>=? "
          "order by coalesce(started, created) desc limit 1", time.time() - LINE_ANSWER_SEC)
    return r[0] if r else None


TEST_CALL = 0
TEST_GOAL = "Узнать: актуален ли груз, ставку и форму оплаты, точный адрес и время погрузки."
TEST_ROUTE = ("Санкт-Петербург", "Москва")


def test_call_script():
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT09:00")
    load = {"loadNumber": "пробный", "note": "", "firm": {"name": "пробный звонок"},
            "loading": {"location": {"city": TEST_ROUTE[0], "street": ""}, "firstDate": day},
            "unloading": {"location": {"city": TEST_ROUTE[1], "street": ""}},
            "load": {"cargoType": "ТНП", "weight": 10}}
    t = q("select * from trucks order by id limit 1")
    truck = t[0] if t else {"name": "тягач", "body_name": "тент", "capacity": 20, "height": 2.7,
                            "city_name": TEST_ROUTE[0], "free_from": day[:10]}
    name = ME.get("name", "логист")
    return (agent.call_instructions(load, {"dist": 710}, truck, TEST_GOAL, [], "", name, voice.effective(settings()["call_voice"])), agent.greeting(load))


async def line_talk(line_call):
    c = pending_line_call()
    if not c:
        return
    d = None if c["dialog_id"] == TEST_CALL else q("select * from dialogs where id=?", c["dialog_id"])
    if d is not None and not d:
        return
    DB.execute("update calls set status='talking' where id=?", (c["id"],))
    vc = voice_cfg()
    reason, turns = "error", []
    try:
        instr, greet = test_call_script() if d is None else (instructions_for_call(d[0]), greeting_for_call(d[0]))
        reason, turns, _ = await voice.talk(line_call.recv, line_call.send, instr,
                                            {**vc, "rate": sip.VOICE_RATE}, greeting=greet)
    except Exception as e:
        log(f"Звонок #{c['id']}: голос агента не подключился — {voice.explain(e)}", "error")
    secs = round(line_call.seconds)
    heard = any(t["who"] != "Агент" for t in turns)
    log(f"Звонок #{c['id']} завершён: {secs} с, {reason}", "agent")
    await apply_call_result(c["id"], {"status": "done" if heard or secs > 5 else "failed", "duration": secs,
                                      "transcript": voice.transcript(turns) if turns else None})


def restart_line():
    global LINE
    if LINE:
        LINE.stop()
        LINE = None
    lc = line_cfg()
    if PHONE.mode != "megafon" or not (lc["server"] and lc["login"] and lc["password"]):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    LINE = sip.Phone(lc["server"], lc["login"], lc["password"], line_talk, public_ip=lc["public_ip"], port=lc["port"],
                     rtp_ports=lc["rtp_ports"], max_calls=CALL_LINES, accept=lambda m: pending_line_call() is not None)
    LINE.start()
MAX_RECORDING = 50 * 1024 * 1024
STALE_CALL_MIN = 20


async def start_call(d, manual=False):
    l = q("select raw from loads where id=?", d["load_id"])
    raw = json.loads(l[0]["raw"]) if l else {}
    phone = dialog_phone(d, raw)
    if not PHONE.ready:
        return None, PHONE.why
    why = calls.blocked_reason(DB, settings(), phone, d["id"], manual=manual)
    if not why and len(q("select 1 from calls where status in (%s)" % ",".join("?" * len(calls.ACTIVE)), *calls.ACTIVE)) >= CALL_LINES:
        why = "все линии заняты — позвоним следующим проходом"
    if why:
        return None, why
    u = auth.current() if manual else None
    by = u["login"] if u else "агент"
    cid = DB.execute("insert into calls(dialog_id,phone,status,created,by_login) values(?,?,?,?,?)",
                     (d["id"], phone, "queued", time.time(), by)).lastrowid
    call = q("select * from calls where id=?", cid)[0]
    ctx = {"goal": d["goal"], "route": f"{raw.get('loading', {}).get('location', {}).get('city', '')} — "
                                      f"{raw.get('unloading', {}).get('location', {}).get('city', '')}",
           "load": raw, "facts": json.loads(d.get("facts") or "{}"),
           "chat": [x["text"] for x in q("select text from messages where dialog_id=? order by ts", d["id"])][-10:],
           "instructions": safe_instructions(d), "greeting": safe_greeting(d)}
    try:
        pid = await PHONE.start(call, ctx)
        if not pid:
            pid = f"unknown-{cid}"
            log(f"Телефония не вернула id звонка #{cid} — итог может не прийти", "error")
        DB.execute("update calls set provider_id=?, status=case when status='queued' then 'ringing' else status end,"
                   " started=? where id=?", (pid, time.time(), cid))
    except Exception as e:
        DB.execute("update calls set status='failed', error=? where id=?", (str(e)[:500], cid))
        mark("phone", False, f"звонок не начался: {e}")
        return q("select * from calls where id=?", cid)[0], f"ошибка телефонии: {e}"
    mark("phone", True)
    log(f"{'Звоним' if not manual else by + ': звоним'} {phone} по диалогу #{d['id']}", "agent")
    return q("select * from calls where id=?", cid)[0], None


def clean_result(res):
    if not isinstance(res, dict):
        return {}
    out = {}
    if res.get("status") in calls.ACTIVE + telephony.FINAL:
        out["status"] = res["status"]
    try:
        if res.get("duration") is not None:
            out["duration"] = max(0, min(int(float(res["duration"])), 36000))
    except (TypeError, ValueError):
        pass
    if isinstance(res.get("recording_url"), str) and res["recording_url"].startswith(("http://", "https://")):
        out["recording_url"] = res["recording_url"][:2000]
    if isinstance(res.get("transcript"), str) and res["transcript"].strip():
        out["transcript"] = res["transcript"][:20000]
    return out


async def apply_call_result(call_id, res, by_provider=False, background=False):
    rows = q("select * from calls where provider_id=?" if by_provider else "select * from calls where id=?", str(call_id))
    if not rows:
        return None
    c, new = rows[0], clean_result(res)
    was_final = c["status"] in telephony.FINAL
    st = new.get("status")
    if st and was_final and (st not in telephony.FINAL or
                             (c["status"] == "done" and st != "done" and (c["transcript"] or c["duration"]))):
        new.pop("status")
    if "duration" in new:
        new["duration"] = max(new["duration"], c["duration"] or 0)
        new["cost"] = calls.cost(new["duration"], CALL_RUB_PER_MIN + SPEECH_RUB_PER_MIN)
    fresh_transcript = new.get("transcript") not in (None, c["transcript"])
    if not fresh_transcript:
        new.pop("transcript", None)
    if c["recording_url"] and c["recording_url"].startswith("/api/"):
        new.pop("recording_url", None)
    if new:
        DB.execute(f"update calls set {', '.join(f'{k}=?' for k in new)} where id=?", (*new.values(), c["id"]))
    c = q("select * from calls where id=?", c["id"])[0]
    if "recording_url" in new:
        spawn(fetch_recording(c["id"], new["recording_url"]))
    if c["status"] in telephony.FINAL and (not was_final or fresh_transcript):
        job = finish_call(c, fresh_transcript)
        if background:
            spawn(job)
        else:
            await job
    return c


async def finish_call(c, fresh_transcript):
    d = q("select * from dialogs where id=?", c["dialog_id"])
    if not d:
        return
    d = d[0]
    m, s = divmod(int(c["duration"] or 0), 60)
    log(f"Звонок {c['phone']}: {c['status']}, {m}:{s:02d}, {c['cost'] or 0} ₽", "info")
    have = q("select ts from messages where id=?", f"call-{c['id']}")
    if not c["transcript"] or (have and not fresh_transcript):
        return
    ts = have[0]["ts"] if have else msg_now(d["id"])
    DB.execute("insert or replace into messages(id,dialog_id,mine,text,ts,kind) values(?,?,?,?,?,?)",
               (f"call-{c['id']}", d["id"], 0, calls.call_message(c), ts, "call"))
    if calls.wants_no_calls(c["transcript"]):
        DB.execute("insert or ignore into do_not_call values(?,?,?,?)", (c["phone"], "попросили не звонить", time.time(), "агент"))
        log(f"{c['phone']} попросили не звонить — номер в стоп-листе", "info")
    if d["status"] not in ("taken", "declined"):
        await agent_step(d)


def msg_now(dialog_id):
    last = DB.execute("select max(ts) from messages where dialog_id=?", (dialog_id,)).fetchone()[0]
    return int(time.time() * calls.ts_unit(last))


def recording_hosts():
    hosts = {h.strip().lower() for h in os.environ.get("RECORDING_HOSTS", "").split(",") if h.strip()}
    api = os.environ.get("MEGAFON_API_URL", "")
    if api:
        hosts.add((httpx.URL(api).host or "").lower())
    return hosts - {""}


def safe_recording_url(url):
    import ipaddress
    import socket
    u = httpx.URL(url)
    host = (u.host or "").lower()
    if u.scheme not in ("https", "http") or host not in recording_hosts():
        raise ValueError(f"хост {host or '?'} не в RECORDING_HOSTS")
    for info in socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80)):
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError(f"{host} указывает на внутренний адрес {ip}")


async def fetch_recording(cid, url):
    f = RECORDINGS / f"{cid}.mp3"
    try:
        if f.exists():
            DB.execute("update calls set recording_url=? where id=?", (f"/api/calls/{cid}/recording", cid))
            return
        await asyncio.to_thread(safe_recording_url, url)
        RECORDINGS.mkdir(parents=True, exist_ok=True)
        tmp, size = f.with_suffix(".part"), 0
        verify = telephony.megafon_tls() if (httpx.URL(url).host or "").endswith(".cp.megafon.ru") else True
        async with httpx.AsyncClient(timeout=60, follow_redirects=False, verify=verify) as c:
            async with c.stream("GET", url) as r:
                r.raise_for_status()
                with open(tmp, "wb") as out:
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_RECORDING:
                            raise ValueError("запись больше 50 МБ")
                        out.write(chunk)
        tmp.rename(f)
        DB.execute("update calls set recording_url=? where id=?", (f"/api/calls/{cid}/recording", cid))
    except Exception as e:
        f.with_suffix(".part").unlink(missing_ok=True)
        DB.execute("update calls set error=? where id=?", (f"запись не скачалась: {e}"[:300], cid))
        log(f"Запись звонка #{cid} не скачалась: {e}", "error")


PHONE = telephony.make(apply_call_result, phone_cfg())
CALL_LINES = max(1, int(os.environ.get("CALL_LINES", "1")))
llm.USAGE_HOOK = lambda model, pin, pout, rub: DB.execute("insert into llm_usage values(?,?,?,?,?)",
                                                          (time.time(), model, pin, pout, rub))


def costs_today():
    day = calls.msk_day_start()
    u = q("select count(*) n, coalesce(sum(cost),0) rub, coalesce(sum(prompt_tokens+completion_tokens),0) tokens"
          " from llm_usage where ts>=?", day)[0]
    c = q("select count(*) n, coalesce(sum(cost),0) rub, coalesce(sum(duration),0) sec from calls where created>=?", day)[0]
    v = q("select count(*) n, coalesce(sum(cost),0) rub from voice_usage where ts>=?", day)[0]
    return {"llm_requests": u["n"], "llm_tokens": u["tokens"], "llm_rub": round(u["rub"], 2),
            "calls": c["n"], "call_minutes": round(c["sec"] / 60, 1), "calls_rub": round(c["rub"], 2),
            "voice_tests": v["n"], "voice_rub": round(v["rub"], 2)}


async def reap_stale_calls():
    edge = time.time() - STALE_CALL_MIN * 60
    for c in q("select * from calls where status in (%s) and created<?" % ",".join("?" * len(calls.ACTIVE)),
               *calls.ACTIVE, edge):
        DB.execute("update calls set error=? where id=?", ("нет итога от телефонии", c["id"]))
        await apply_call_result(c["id"], {"status": "done" if c["transcript"] else "failed"})


async def call_loop():
    while True:
        try:
            await call_tick()
        except Exception as e:
            log(f"Ошибка планировщика звонков: {e}", "error")
        await asyncio.sleep(60)


async def call_tick():
    if isinstance(PHONE, telephony.MegafonProvider) and PHONE.api == "cp" and PHONE.ready:
        pending = q("select * from calls where provider_id is not null and created>? "
                    "and (status in ('queued','ringing','talking') or (status='done' and recording_url is null)) "
                    "order by created desc limit 100", time.time() - 86400)
        try:
            for cid, result in await PHONE.completed_calls(pending):
                await apply_call_result(cid, result)
            if pending:
                mark("phone", True)
        except Exception as e:
            mark("phone", False, f"синхронизация итогов звонков: {e}")
    await reap_stale_calls()
    st, done = settings(), []
    if st["call_enabled"] and not PHONE.ready:
        return done
    if st["call_enabled"] and calls.in_window(st["call_hours"]):
        for d in calls.due_dialogs(DB, st):
            call, why = await start_call(d)
            done.append((d["id"], call, why))
            if why and (why.startswith("дневной лимит") or why.startswith("ошибка телефонии")):
                break
    return done


@asynccontextmanager
async def lifespan(app):
    try:
        ME.update(await ati.me())
        mark("ati", True)
    except Exception as e:
        mark("ati", False, f"аккаунт: {ati_err(e)}")
    for d in q("select * from dialogs where status='writing'"):
        spawn(agent_step(d))
    await reap_stale_calls()
    tasks = [asyncio.create_task(monitor()), asyncio.create_task(poll_dialogs()), asyncio.create_task(call_loop())]
    restart_line()
    yield
    for t in tasks:
        t.cancel()
    if LINE:
        LINE.stop()


app = FastAPI(lifespan=lifespan, dependencies=[Depends(auth.make_guard(DB))],
              docs_url=None, redoc_url=None, openapi_url=None)


class Login(BaseModel):
    login: str = Field(max_length=128)
    password: str = Field(max_length=128)


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.post("/api/login")
async def do_login(b: Login, request: Request, resp: Response):
    token, u = auth.login(DB, b.login, b.password, request.client.host if request.client else "")
    auth.set_cookie(resp, token)
    return auth.public_user(u)


@app.post("/api/logout")
async def do_logout(request: Request, resp: Response):
    auth.logout(DB, request.cookies.get(auth.COOKIE))
    resp.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
async def me():
    return auth.public_user(auth.current())


class NewUser(BaseModel):
    login: str
    password: str
    role: str = "logist"


class UserPatch(BaseModel):
    role: str | None = None
    active: bool | None = None
    password: str | None = None


@app.get("/api/users", dependencies=[Depends(auth.require_owner)])
async def users():
    return [auth.public_user(u) for u in q("select * from users order by id")]


@app.post("/api/users", dependencies=[Depends(auth.require_owner)])
async def add_user(b: NewUser):
    uid = auth.create_user(DB, b.login, b.password, b.role)
    auth.record(DB, "user_add", uid, f"{b.login} ({b.role})")
    return auth.public_user(q("select * from users where id=?", uid)[0])


@app.patch("/api/users/{uid}", dependencies=[Depends(auth.require_owner)])
async def patch_user(uid: int, b: UserPatch):
    u = q("select * from users where id=?", uid)
    if not u:
        raise HTTPException(404)
    demote = (b.role and b.role != "owner") or b.active is False
    if u[0]["role"] == "owner" and demote and not auth.owners_left(DB, uid):
        raise HTTPException(400, "Нельзя убрать последнего владельца")
    if b.role:
        auth.check_role(b.role)
    if b.password:
        auth.check_password(b.password)
    if b.role:
        DB.execute("update users set role=? where id=?", (b.role, uid))
    if b.active is not None:
        DB.execute("update users set active=? where id=?", (int(b.active), uid))
        if not b.active:
            auth.drop_sessions(DB, uid)
    if b.password:
        DB.execute("update users set password_hash=? where id=?", (auth.PH.hash(b.password), uid))
        auth.drop_sessions(DB, uid)
    auth.record(DB, "user_edit", uid, json.dumps({k: v for k, v in b.model_dump().items() if v is not None and k != "password"}
                                                 | ({"password": "сменён"} if b.password else {}), ensure_ascii=False))
    return auth.public_user(q("select * from users where id=?", uid)[0])


@app.get("/api/actions", dependencies=[Depends(auth.require_owner)])
async def actions(limit: int = Query(200, ge=1, le=1000)):
    return q("select * from actions order by ts desc limit ?", min(limit, 1000))


def load_row(r):
    raw = json.loads(r["raw"])
    return {**{k: r[k] for k in ("id", "truck_id", "score", "verdict", "status", "reject_reason", "first_seen")},
            "reasons": json.loads(r["reasons"]), "metrics": json.loads(r["metrics"]), "raw": raw}


LIST_TTL = 24 * 3600
RELEVANT_NOW = "verdict='relevant' and status='new' and updated>=?"


@app.get("/api/stats")
async def stats():
    day = datetime.combine(date.today(), datetime.min.time()).timestamp()
    seen = q("select count(*) n, sum(case when verdict='relevant' then 1 else 0 end) rel from loads where first_seen>=?", day)[0]
    scans = q("select count(*) n, coalesce(sum(seen),0) s from scans where ts>=?", day)[0]
    relevant = q(f"select count(*) n from loads where {RELEVANT_NOW}", time.time() - LIST_TTL)[0]["n"]
    return {"seen": seen["n"], "relevant": relevant, "filtered": seen["n"] - (seen["rel"] or 0),
            "views": scans["s"], "scans": scans["n"],
            "dialogs": q("select count(*) n from dialogs where status in ('writing','waiting')")[0]["n"],
            "ready": q("select count(*) n from dialogs where status='ready'")[0]["n"],
            "rules": q("select count(*) n from rules where active=1")[0]["n"],
            "me": ME, "log": [x for x in LOG if mine(x)][:40], "health": health()}


BACKUP_DIR = os.environ.get("BACKUP_DIR", "")


def backup_state(now=None):
    if not BACKUP_DIR:
        return None
    now = now or time.time()
    d = Path(BACKUP_DIR)
    try:
        ok = float((d / "last_ok").read_text().strip())
    except (OSError, ValueError):
        ok = 0.0
    err = (d / "last_error").read_text().strip()[:200] if (d / "last_error").is_file() else ""
    err_ts = (d / "last_error").stat().st_mtime if err else 0
    if err and err_ts > ok:
        return f"бэкап не удался: {err}"
    if not ok:
        return "бэкапов ещё не было — проверьте сервис backup"
    if now - ok > float(os.environ.get("BACKUP_MAX_AGE_HOURS", "26")) * 3600:
        return f"последний бэкап {int((now - ok) / 3600)} ч назад"
    return None


def health(now=None):
    now = now or time.time()
    st, out = settings(), []

    def add(part, text, level="error"):
        out.append({"part": part, "text": text, "level": level})
    a = HEALTH["ati"]
    if a["ok"] is False:
        add("ati", a["err"])
    search = HEALTH["ati_search"]
    if search["ok"] is False and mine(search):
        add("ati", search["err"])
    trucks = q("select count(*) n from trucks where active=1")[0]["n"]
    search_mode = json.loads(kv_get("search_profile") or "{}").get("default_mode", "general")
    if not trucks and search_mode == "trucks":
        add("ati", "Добавьте машину для автоматического подбора. Общий поиск доступен в разделе «Грузы».", "warn")
    last = q("select max(ts) t from scans")[0]["t"] or 0
    if not os.environ.get("LLM_BASE_URL"):
        add("llm", "модель не настроена: LLM_BASE_URL, LLM_MODEL, LLM_API_KEY в .env")
    elif HEALTH["llm"]["ok"] is False:
        add("llm", f"модель: {HEALTH['llm']['err']}")
    if PHONE.mode == "mock":
        add("phone", "телефония в режиме имитации (TELEPHONY=mock): звонки и расшифровки не настоящие", "warn")
    if st["call_enabled"] and not PHONE.ready:
        add("phone", f"звонки включены, но {PHONE.why}")
    elif HEALTH["phone"]["ok"] is False:
        add("phone", HEALTH["phone"]["err"])
    if PHONE.mode == "megafon" and getattr(PHONE, "api", None) != "cp" and not kv_get("megafon_webhook_seen"):
        add("phone", "ВАТС ещё не прислала ни одного уведомления о звонке — проверьте, что адрес из «Настройки» → «Телефония» "
                     "вставлен в кабинет ВАТС", "warn")
    if not ati.CLIENT_ID_SET:
        add("ati", "ATI_CLIENT_ID не задан — запросы идут с ID интегратора", "warn")
    if b := backup_state(now):
        add("backup", b)
    if st["auto_start"] and not st["send_enabled"]:
        add("agent", "агент сам берёт грузы, но отправка выключена — только черновики", "info")
    return {"problems": out, "ati_ok": False if search["ok"] is False else a["ok"],
            "ati_search_ok": search["ok"], "search_trucks": trucks,
            "ati_last_scan": last, "telephony": PHONE.mode}


@app.get("/api/loads")
async def loads(view: str = "relevant", truck: int | None = None, limit: int = Query(500, ge=1, le=1000)):
    where = {"relevant": f"{RELEVANT_NOW}", "filtered": "verdict='filtered' and status='new' and updated>=?",
             "rejected": "status='rejected'", "all": "1=1"}.get(view, "1=1")
    args = [time.time() - LIST_TTL] if view in ("relevant", "filtered") else []
    if truck:
        where += f" and truck_id={int(truck)}"
    order = ("score desc, coalesce(json_extract(metrics,'$.per_km'),0) desc, "
             "coalesce(json_extract(metrics,'$.gross'),0) desc, updated desc") if view == "relevant" else "updated desc"
    return [load_row(r) for r in q(f"select * from loads where {where} order by {order} limit ?", *args, limit)]


SCAN_NOW_LOCK = asyncio.Lock()


@app.get("/api/ext/job")
async def ext_job():
    try:
        return await asyncio.wait_for(ati.EXT_JOBS[(auth.current() or {}).get("id") or 0].get(), 20)
    except TimeoutError:
        return None


@app.post("/api/ext/job/{job_id}")
async def ext_job_done(job_id: int, result: dict):
    ati.ext_answer(job_id, result)
    return {"ok": True}


@app.post("/api/loads/scan")
async def scan_now(ext: bool = False, manual: bool = False):
    if SCAN_NOW_LOCK.locked():
        return {"ok": False, "reason": "Поиск уже идёт — подождите"}
    if ext:
        use_ext()
    async with SCAN_NOW_LOCK:
        before = q("select count(*) n from loads where status='new'")[0]["n"]
        try:
            await scan_once(manual=manual)
        except ati.ATIWebAuthRequired as e:
            raise HTTPException(409, str(e)) from e
        except ati.ATIWebError as e:
            raise HTTPException(502, str(e)) from e
        added = q("select count(*) n from loads where status='new'")[0]["n"] - before
    return {"ok": True, "added": max(0, added)}


class ManualLoad(BaseModel):
    truck_id: int
    from_city: str = Field(min_length=2, max_length=150)
    to_city: str = Field(min_length=2, max_length=150)
    load_date: date
    weight: float = Field(gt=0, le=60)
    cargo: str = Field("груз", max_length=120)
    price: int = Field(0, ge=0, le=100_000_000)
    money: int = 1
    distance: int = Field(0, ge=0, le=20000)
    firm: str = Field("", max_length=200)
    contact: str = Field("", max_length=120)
    phone: str = Field("", max_length=40)
    note: str = Field("", max_length=1000)


class AdText(BaseModel):
    text: str = Field(min_length=10, max_length=6000)


AD_PRICE_MIN = 1000
AD_MONEY = {"с ндс": 1, "без ндс": 2, "наличными": 3, "на карту": 23}


def ad_price_in_text(price, text):
    joined = re.sub(r"(?<=\d)[\s.,'](?=\d{3}(?!\d))", "", text)
    if re.search(rf"(?<!\d){price}(?!\d)", joined):
        return True
    return price % 1000 == 0 and re.search(rf"(?<!\d){price // 1000}\s*(тыс|т\.?\s*р|к\b)", text.lower()) is not None


def ad_phones(text):
    found = re.findall(r"(?<!\d)(?:\+?7|8)[\s\-.]*\(?\d{3}\)?(?:[\s\-.]*\d){7}(?!\d)", text)
    return list(dict.fromkeys(p for p in map(calls.norm_phone, found) if p))


@app.post("/api/loads/parse")
async def parse_ad(b: AdText):
    try:
        r = await agent.parse_ad(b.text)
    except llm.LLMError as e:
        mark("llm", False, e)
        raise HTTPException(502, f"ИИ не разобрал объявление: {e}") from e
    mark("llm", True)
    out, missing = {k: v for k, v in r.items() if v not in (None, "") and k not in ("money", "price", "phone", "load_date")}, []
    price = int(r["price"] or 0)
    if AD_PRICE_MIN <= price <= 100_000_000 and ad_price_in_text(price, b.text):
        out["price"] = price
        if m := AD_MONEY.get((r["money"] or "").strip().lower()):
            out["money"] = m
        else:
            missing.append("форма оплаты")
    else:
        missing.append("ставка")
    phones = ad_phones(b.text)
    if len(phones) == 1:
        out["phone"] = phones[0]
    else:
        missing.append("телефон (в тексте их несколько — выберите сами)" if phones else "телефон")
    try:
        out["load_date"] = date.fromisoformat((r["load_date"] or "")[:10]).isoformat()
    except ValueError:
        missing.append("дата погрузки")
    missing += [n for k, n in (("from_city", "откуда"), ("to_city", "куда"), ("weight", "вес")) if k not in out]
    return {"fields": out, "missing": missing}


@app.post("/api/loads/manual")
async def add_manual_load(b: ManualLoad):
    t = q("select * from trucks where id=?", b.truck_id)
    if not t:
        raise HTTPException(400, "Выберите машину")
    if b.money not in (1, 2, 3, 23):
        raise HTTPException(400, "Форма оплаты: с НДС, без НДС, наличными или на карту")
    phone = calls.norm_phone(b.phone) if b.phone.strip() else None
    if b.phone.strip() and not phone:
        raise HTTPException(400, "Телефон не похож на российский — например +7 921 123-45-67")
    a, z = await city(b.from_city), await city(b.to_city)

    def place(c, name):
        return {"city": name.strip(), "cityId": c["CityId"], "lat": c["Latitude"], "lon": c["Longitude"]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    day = b.load_date.isoformat() + "T00:00:00"
    name = b.contact.strip() or "контакт заказчика"
    raw = {"id": f"manual-{secrets.token_hex(6)}", "manual": True, "loadNumber": "вручную", "note": b.note.strip(),
           "addDate": now, "changeDate": now, "route": {"distance": b.distance or None},
           "loading": {"location": place(a, b.from_city), "firstDate": day, "lastDate": day},
           "unloading": {"location": place(z, b.to_city)},
           "load": {"weight": b.weight, "cargoType": b.cargo.strip() or "груз", "volume": 0, "height": 0},
           "truck": {"carTypesBitSum": t[0]["body_mask"]},
           "rate": {"price": b.price or None, "moneyType": b.money}}
    if b.firm.strip() or phone:
        raw["firm"] = {"name": b.firm.strip() or "Заказчик",
                       "contacts": [{"id": 0, "name": name, "phones": [{"number": phone}]}] if phone else []}
    s, verdict, reasons, m = score(raw, t[0], q("select * from rules where active=1"), settings())
    DB.execute("insert into loads(id,truck_id,raw,score,verdict,reasons,metrics,first_seen,updated) values(?,?,?,?,?,?,?,?,?)",
               (raw["id"], b.truck_id, json.dumps(raw, ensure_ascii=False), s, verdict,
                json.dumps(reasons, ensure_ascii=False), json.dumps(m), time.time(), time.time()))
    auth.record(DB, "load_manual", raw["id"], f"{b.from_city} → {b.to_city}")
    return load_row(q("select * from loads where id=?", raw["id"])[0])


class TakeLoad(BaseModel):
    load_id: str = Field(min_length=1, max_length=64)
    truck_id: int


def cached_search_load(load_id):
    for key in reversed(kv_get("search_cache_keys", [])):
        for load in json.loads(kv_get(key) or "{}").get("loads", []):
            if load["id"] == load_id:
                return load["raw"]
    return None


@app.post("/api/loads/take")
async def take_load(b: TakeLoad):
    t = q("select * from trucks where id=?", b.truck_id)
    if not t:
        raise HTTPException(400, "Выберите машину")
    raw = cached_search_load(b.load_id)
    if not raw:
        raise HTTPException(404, "Груза уже нет в выдаче — обновите грузы")
    s, verdict, reasons, m = score(raw, t[0], q("select * from rules where active=1"), settings())
    DB.execute("""insert into loads(id,truck_id,raw,score,verdict,reasons,metrics,first_seen,updated) values(?,?,?,?,?,?,?,?,?)
        on conflict(id) do update set truck_id=excluded.truck_id, raw=excluded.raw, score=excluded.score,
        verdict=excluded.verdict, reasons=excluded.reasons, metrics=excluded.metrics, updated=excluded.updated""",
               (raw["id"], b.truck_id, json.dumps(raw, ensure_ascii=False), s, verdict,
                json.dumps(reasons, ensure_ascii=False), json.dumps(m), time.time(), time.time()))
    auth.record(DB, "load_take", raw["id"], f"под машину #{b.truck_id}")
    return load_row(q("select * from loads where id=?", raw["id"])[0])


class Reason(BaseModel):
    reason: str
    learn: bool = True


@app.post("/api/loads/{lid}/reject")
async def reject(lid: str, b: Reason):
    l = q("select * from loads where id=?", lid)
    if not l:
        raise HTTPException(404)
    DB.execute("update loads set status='rejected', reject_reason=? where id=?", (b.reason, lid))
    who = auth.record(DB, "load_reject", lid, b.reason)
    log(f"{who}: отказ по грузу — {b.reason or 'без причины'}")
    rule = None
    if b.learn and b.reason.strip():
        try:
            rule = await add_rule_from_text(b.reason, json.loads(l[0]["raw"]), json.loads(l[0]["metrics"]), lid)
        except Exception as e:
            log(f"Правило из причины отказа не создано: {e}", "error")
            return {"rule": None, "error": f"Отказ сохранён, но правило не создано: {e}"}
        auth.record(DB, "rule_add", rule["id"], rule["text"])
    return {"rule": rule}


async def add_rule_from_text(text, load=None, metrics=None, lid=None):
    r = await agent.learn_rule(text, load, metrics)
    cur = DB.execute("insert into rules(match,value,match2,value2,block,delta,text,source,load_id,created) values(?,?,?,?,?,?,?,?,?,?)",
                     (r["match"], r["value"].lower(), r.get("match2") or "none", (r.get("value2") or "").lower(), int(r["block"]), r["delta"], r["text"], text,
                      lid, time.time()))
    rescore()
    log(f"База знаний пополнена: {r['text']}", "learn")
    return {**r, "id": cur.lastrowid}


class Goal(BaseModel):
    goal: str | None = Field(None, max_length=1500)


@app.post("/api/loads/{lid}/agent")
async def start_agent(lid: str, b: Goal):
    l = q("select * from loads where id=?", lid)
    if not l:
        raise HTTPException(404)
    auth.record(DB, "agent_start", lid, b.goal)
    try:
        return await start_dialog(l[0], b.goal or settings()["default_goal"])
    except ValueError as e:
        raise HTTPException(400, str(e))


async def start_dialog(l, goal, by_agent=False):
    goal = str(goal or "").replace("{min_rate_km}", str(settings()["min_rate_km"]))
    if q("select 1 from dialogs where load_id=? and status in ('writing','waiting','ready')", l["id"]):
        raise ValueError("По этому грузу агент уже ведёт переговоры")
    raw = json.loads(l["raw"])
    firm = raw.get("firm") or {}
    if not firm.get("contacts"):
        raise ValueError("У груза скрыт заказчик — написать некому")
    c = firm["contacts"][0]
    if raw.get("manual"):
        did = DB.execute("insert into dialogs(load_id,chat_id,goal,status,summary,created,updated,by_agent) values(?,?,?,?,?,?,?,?)",
                         (l["id"], None, goal, "waiting", "Груз внесён вручную — узнаем условия по телефону",
                          time.time(), time.time(), int(by_agent))).lastrowid
        DB.execute("update loads set status='dialog' where id=?", (l["id"],))
        log(f"Груз внесён вручную: диалог #{did} по телефону", "agent")
        return q("select * from dialogs where id=?", did)[0]
    try:
        chat_id = await ati.open_chat(f"{firm['id']}.{c['id']}", c["name"], firm.get("name", ""))
    except Exception as e:
        if not calls.phone_of(raw):
            raise ValueError(f"Чат с заказчиком не открылся ({e}), телефона нет") from e
        mark("ati", False, f"чат не открылся: {ati_err(e)}")
        cur = DB.execute("insert into dialogs(load_id,chat_id,goal,status,summary,created,updated,by_agent) values(?,?,?,?,?,?,?,?)",
                         (l["id"], None, goal, "waiting", f"Чат не открылся ({ati_err(e)}) — позвоним по телефону",
                          time.time(), time.time(), int(by_agent)))
        DB.execute("update loads set status='dialog' where id=?", (l["id"],))
        log(f"Чат с {firm.get('name')} не открылся ({e}) — поставили звонок", "agent")
        return q("select * from dialogs where id=?", cur.lastrowid)[0]
    cur = DB.execute("insert into dialogs(load_id,chat_id,goal,status,summary,created,updated,by_agent) values(?,?,?,?,?,?,?,?)",
                     (l["id"], chat_id, goal, "writing",
                      "Агент сам выбрал груз и готовит вопросы" if by_agent else "Агент готовит первое сообщение",
                      time.time(), time.time(), int(by_agent)))
    DB.execute("update loads set status='dialog' where id=?", (l["id"],))
    d = q("select * from dialogs where id=?", cur.lastrowid)[0]
    spawn(agent_step(d))
    return d


AUTO_LOCK = asyncio.Lock()
FRESH_SCANS = 3


def fresh_edge(st=None):
    st = st or settings()
    return time.time() - FRESH_SCANS * max(60, int(st["scan_minutes"]) * 60)


async def auto_start():
    async with AUTO_LOCK:
        await _auto_start()


async def _auto_start():
    st = settings()
    if not (st["auto_start"] and st["send_enabled"]):
        return
    day = datetime.combine(date.today(), datetime.min.time()).timestamp()
    left = st["auto_daily"] - q("select count(*) n from dialogs where created>=? and by_agent=1", day)[0]["n"]
    busy_firms = {(json.loads(r["raw"]).get("firm") or {}).get("id") for r in
                  q("select l.raw from dialogs d join loads l on l.id=d.load_id where d.status in ('writing','waiting','ready')")}
    started = 0
    where, args = fleet.scan_filter(alias="t")
    for l in q(f"select l.* from loads l join trucks t on t.id=l.truck_id where l.verdict='relevant' and l.status='new'"
               f" and l.score>=? and l.updated>=? and {where} order by l.score desc, l.updated desc", st["auto_score"], fresh_edge(st), *args):
        if started >= min(st["auto_per_cycle"], left):
            break
        raw = json.loads(l["raw"])
        firm = raw.get("firm") or {}
        if raw.get("manual") or not firm.get("contacts") or firm.get("id") in busy_firms:
            continue
        try:
            await start_dialog(l, st["default_goal"], by_agent=True)
            busy_firms.add(firm["id"])
            started += 1
            log(f"Агент сам взял груз в работу: {firm.get('name')} (оценка {l['score']})", "agent")
        except Exception as e:
            log(f"Не удалось начать диалог с {firm.get('name')}: {e}", "error")


@app.post("/api/agent/run")
async def agent_run():
    st = settings()
    if not st["send_enabled"]:
        return {"started": 0, "reason": "Отправка сообщений выключена в настройках — агент только готовит черновики"}
    if not st["auto_start"]:
        return {"started": 0, "reason": "«Агент сам берёт лучшие грузы» выключено в настройках"}
    day = datetime.combine(date.today(), datetime.min.time()).timestamp()
    if q("select count(*) n from dialogs where created>=? and by_agent=1", day)[0]["n"] >= st["auto_daily"]:
        return {"started": 0, "reason": f"Дневной лимит новых диалогов ({st['auto_daily']}) исчерпан"}
    before = q("select count(*) n from dialogs")[0]["n"]
    await auto_start()
    n = q("select count(*) n from dialogs")[0]["n"] - before
    return {"started": n, "reason": None if n else f"Нет свежих грузов с оценкой от {st['auto_score']} и открытым заказчиком"}


@app.get("/api/dialogs")
async def dialogs():
    out = []
    for d in q("select * from dialogs order by updated desc"):
        l = q("select * from loads where id=?", d["load_id"])
        raw = json.loads(l[0]["raw"]) if l else {}
        out.append({**d, "facts": json.loads(d["facts"] or "{}"), "load": load_row(l[0]) if l else None,
                    "messages": q("select * from messages where dialog_id=? order by ts", d["id"]),
                    "calls": q("select * from calls where dialog_id=? order by created", d["id"]),
                    "phone": dialog_phone(d, raw), "ati_phone": calls.phone_of(raw)})
    return out


class Text(BaseModel):
    text: str


@app.post("/api/dialogs/{did}/send")
async def send_manual(did: int, b: Text):
    d = q("select * from dialogs where id=?", did)
    if not d:
        raise HTTPException(404)
    d = d[0]
    if not d["chat_id"]:
        raise HTTPException(400, "Чата с заказчиком нет — только звонок")
    try:
        msg = await ati.send(d["chat_id"], b.text)
    except httpx.HTTPError as e:
        mark("ati", False, f"отправка сообщения: {ati_err(e)}")
        raise HTTPException(502, ati_err(e)) from e
    DB.execute("insert or ignore into messages(id,dialog_id,mine,text,ts) values(?,?,?,?,?)", (msg["id"], did, 1, b.text, msg["ts"]))
    DB.execute("update dialogs set last_ts=max(last_ts,?), updated=?, draft=null where id=?", (msg["ts"], time.time(), did))
    auth.record(DB, "message_send", did, b.text[:500])
    return {"ok": True}


VOICE_LIVE = set()
VOICE_MAX_LIVE = 2
VOICE_END = {"hangup": "Звонок завершён.", "bye": "Агент попрощался — звонок завершён.", "limit": "Время тестового звонка вышло.",
             "idle": "Звонок завершён: вас не слышно.", "error": "Связь с голосовой моделью прервалась."}


@app.websocket("/api/voice/test/{did}")
async def voice_test(ws: WebSocket, did: int):
    u = auth.user_by_token(DB, ws.cookies.get(auth.COOKIE))
    origin = ws.headers.get("origin")
    if not u or (origin and urlparse(origin).netloc != ws.headers.get("host")):
        await ws.close(code=1008)
        return
    auth.CURRENT.set(u)
    await ws.accept()

    async def end(text, **extra):
        try:
            await ws.send_json({"type": "end", "text": text, **extra})
            await ws.close()
        except Exception:
            pass

    c = voice_cfg()
    d = q("select * from dialogs where id=?", did)
    if not c["ready"]:
        return await end("Голос не настроен: в .env нужны YC_API_KEY и YC_FOLDER_ID.")
    if not d:
        return await end("Диалог не найден.")
    spent = q("select coalesce(sum(cost),0) rub from voice_usage where ts>=?", calls.msk_day_start())[0]["rub"]
    allow = (min(c["call_sec"], int((c["rub_day"] - spent) / c["rub_sec"] / (len(VOICE_LIVE) + 1)))
             if c["rub_sec"] > 0 else c["call_sec"])
    if allow < 30:
        return await end(f"Дневной лимит на тестовые звонки ({c['rub_day']:g} ₽) исчерпан.")
    if did in VOICE_LIVE or len(VOICE_LIVE) >= VOICE_MAX_LIVE:
        return await end("Сейчас уже идёт тестовый звонок — попробуйте через минуту.")
    instructions, hello = instructions_for_call(d[0]), greeting_for_call(d[0])

    async def recv():
        try:
            msg = await ws.receive()
        except Exception:
            return None
        if msg.get("type") == "websocket.disconnect":
            return None
        try:
            return json.loads(msg.get("text") or "")
        except ValueError:
            return {}

    async def send(ev):
        try:
            await ws.send_json(ev)
        except Exception:
            pass

    VOICE_LIVE.add(did)
    reason, turns, why, t0 = "error", [], "", None

    async def send(ev, _send=send):
        nonlocal t0
        t0 = t0 or time.monotonic()
        await _send(ev)
    try:
        reason, turns, _ = await voice.talk(recv, send, instructions, {**c, "call_sec": allow}, greeting=hello)
    except Exception as e:
        why = voice.explain(e)
        log(f"Тестовый звонок по диалогу #{did}: {why}", "error")
    finally:
        VOICE_LIVE.discard(did)
        secs = time.monotonic() - t0 if t0 else 0.0
        rub = round(secs * c["rub_sec"], 2)
        DB.execute("insert into voice_usage(ts,dialog_id,seconds,cost,login,reason,transcript) values(?,?,?,?,?,?,?)",
                   (time.time(), did, secs, rub, u["login"], reason, voice.transcript(turns)))
        auth.record(DB, "voice_test", did, f"{secs:.0f} с, {rub} ₽, {reason}")
    text = f"Голосовой звонок не состоялся: {why}" if why else VOICE_END.get(reason, "Звонок завершён.")
    await end(text, transcript=voice.transcript(turns), seconds=round(secs), rub=rub)


DIALOG_STATUSES = ("writing", "waiting", "ready", "declined", "taken")


@app.post("/api/dialogs/{did}/call")
async def call_now(did: int):
    d = q("select * from dialogs where id=?", did)
    if not d:
        raise HTTPException(404)
    call, why = await start_call(d[0], manual=True)
    if why:
        raise HTTPException(502 if call else 400, f"Не звоним: {why}")
    auth.record(DB, "call_now", did, call["phone"])
    return call


@app.get("/api/calls/{cid}/recording")
async def recording(cid: int):
    f = RECORDINGS / f"{cid}.mp3"
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f, media_type="audio/mpeg")


class Phone(BaseModel):
    phone: str
    reason: str = ""


@app.get("/api/dnc")
async def dnc_list():
    return q("select * from do_not_call order by created desc")


@app.post("/api/dnc")
async def dnc_add(b: Phone):
    p = calls.norm_phone(b.phone)
    if not p:
        raise HTTPException(400, "Не похоже на российский номер")
    who = auth.record(DB, "dnc_add", p, b.reason)
    DB.execute("insert or replace into do_not_call values(?,?,?,?)", (p, b.reason or "вручную", time.time(), who))
    return {"phone": p}


@app.delete("/api/dnc/{phone}")
async def dnc_del(phone: str):
    DB.execute("delete from do_not_call where phone=?", (calls.norm_phone(phone) or phone,))
    auth.record(DB, "dnc_delete", phone)
    return {"ok": True}


@app.post("/api/telephony/webhook/{secret}")
async def telephony_webhook(secret: str, request: Request):
    if not hmac.compare_digest(secret.encode(), webhook_secret().encode()):
        raise HTTPException(403)
    if "json" in request.headers.get("content-type", ""):
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "невалидный JSON")
        if not isinstance(b, dict):
            raise HTTPException(400, "ожидается объект")
        if "call_session_id" in b:
            sent = str(b.get("crm_token") or "")
            if not hmac.compare_digest(sent.encode(), crm_token().encode()):
                raise HTTPException(403)
            if not kv_get("megafon_webhook_seen"):
                kv_set("megafon_webhook_seen", time.time())
            pid, res = telephony.parse_cp(b)
            c = await apply_call_result(pid, res, by_provider=True, background=True) if pid else None
            return {"ok": True, "matched": bool(c)}
        key = b.get("call_id") or b.get("provider_id")
        c = await apply_call_result(key, b, by_provider=not b.get("call_id"), background=True) if key else None
    else:
        form = dict(await request.form())
        sent = str(form.get("crm_token") or "")
        if sent and not hmac.compare_digest(sent.encode(), crm_token().encode()):
            raise HTTPException(403)
        if not kv_get("megafon_webhook_seen"):
            kv_set("megafon_webhook_seen", time.time())
        pid, res = telephony.parse_megafon(form)
        c = await apply_call_result(pid, res, by_provider=True, background=True) if pid else None
    return {"ok": True, "matched": bool(c)}


class PhoneSettings(BaseModel):
    mode: str | None = None
    url: str | None = Field(None, max_length=500)
    key: str | None = Field(None, max_length=8192)
    user: str | None = Field(None, max_length=200)
    number: str | None = Field(None, max_length=30)
    sip_server: str | None = Field(None, max_length=200)
    sip_login: str | None = Field(None, max_length=200)
    sip_password: str | None = Field(None, max_length=200)


def phone_view(request: Request):
    c = phone_cfg()
    key = c["token"]
    base = str(request.base_url).rstrip("/")
    return {"mode": c["mode"], "url": c["url"], "user": c["user"], "key_set": bool(key), "key_hint": f"…{key[-4:]}" if key else "",
            "crm_token": crm_token(), "api": getattr(PHONE, "api", None), "number": c["number"],
            "cp_template": telephony.cp_template(crm_token()),
            "sip_server": line_cfg()["server"], "sip_login": line_cfg()["login"], "sip_set": bool(line_cfg()["password"]),
            "sip_state": LINE.state if LINE else ("не настроена" if not line_cfg()["login"] else "не подключена"), "ready": PHONE.ready, "why": PHONE.why,
            "webhook_url": f"{base}/api/telephony/webhook/{webhook_secret()}",
            "webhook_seen": kv_get("megafon_webhook_seen")}


@app.get("/api/phone", dependencies=[Depends(auth.require_owner)])
async def get_phone(request: Request):
    return phone_view(request)


@app.put("/api/phone", dependencies=[Depends(auth.require_owner)])
async def put_phone(b: PhoneSettings, request: Request):
    if b.mode is not None and b.mode not in ("off", "megafon", "mock"):
        raise HTTPException(400, "Режим телефонии: off, megafon или mock")
    if b.url and not re.match(r"^(https://)?[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/\S*)?$", b.url.strip()):
        raise HTTPException(400, "Адрес кабинета ВАТС — например vats000000.cp.megafon.ru (из строки браузера)")
    if b.url is not None and b.url.strip() != (kv_get("megafon_url") or ""):
        DB.execute("delete from kv where k='megafon_api'")
    if b.number and not re.match(r"^\+?\d{10,15}$", b.number.strip()):
        raise HTTPException(400, "Номер для исходящих — цифрами, например 78123090000")
    for k, v in (("phone_mode", b.mode), ("megafon_url", b.url), ("megafon_user", b.user), ("megafon_number", b.number)):
        if v is not None:
            kv_set(k, v.strip())
    if b.key:
        kv_set("megafon_key", b.key.strip())
    for k, v in (("sip_server", b.sip_server), ("sip_login", b.sip_login)):
        if v is not None:
            kv_set(k, v.strip())
    if b.sip_password:
        kv_set("sip_password", b.sip_password)
    reload_phone()
    auth.record(DB, "phone_settings", None, f"режим {phone_cfg()['mode']}, бот {phone_cfg()['user'] or '—'}")
    return phone_view(request)


class TestCall(BaseModel):
    phone: str


@app.post("/api/phone/test-call", dependencies=[Depends(auth.require_owner)])
async def test_call(b: TestCall):
    phone = calls.norm_phone(b.phone)
    if not phone:
        raise HTTPException(400, "Номер не похож на российский телефон — например +7 921 123-45-67")
    if not PHONE.ready:
        raise HTTPException(400, f"Звонки сейчас не работают: {PHONE.why}")
    if q("select 1 from do_not_call where phone=?", phone):
        raise HTTPException(400, "Этот номер в стоп-листе — на него не звоним")
    if len(q("select 1 from calls where status in (%s)" % ",".join("?" * len(calls.ACTIVE)), *calls.ACTIVE)) >= CALL_LINES:
        raise HTTPException(409, "Линия робота сейчас занята — попробуйте через пару минут")
    by = auth.record(DB, "test_call", None, phone)
    cid = DB.execute("insert into calls(dialog_id,phone,status,created,by_login) values(?,?,?,?,?)",
                     (TEST_CALL, phone, "queued", time.time(), by)).lastrowid
    call = q("select * from calls where id=?", cid)[0]
    instr, greet = test_call_script()
    ctx = {"goal": TEST_GOAL, "route": " — ".join(TEST_ROUTE), "load": {}, "facts": {}, "chat": [],
           "instructions": instr, "greeting": greet}
    try:
        pid = await PHONE.start(call, ctx) or f"unknown-{cid}"
    except Exception as e:
        DB.execute("update calls set status='failed', error=? where id=?", (str(e)[:500], cid))
        raise HTTPException(502, f"МегаФон не принял звонок: {e}") from e
    DB.execute("update calls set provider_id=?, status=case when status='queued' then 'ringing' else status end,"
               " started=? where id=?", (pid, time.time(), cid))
    log(f"{by}: пробный звонок на {phone}", "agent")
    return q("select * from calls where id=?", cid)[0]


@app.get("/api/phone/test-call/{cid}", dependencies=[Depends(auth.require_owner)])
async def test_call_state(cid: int):
    c = q("select * from calls where id=? and dialog_id=?", cid, TEST_CALL)
    if not c:
        raise HTTPException(404)
    return c[0]


@app.post("/api/phone/check", dependencies=[Depends(auth.require_owner)])
async def check_phone():
    if PHONE.mode != "megafon":
        raise HTTPException(400, "Сначала выберите «МегаФон» и сохраните")
    try:
        r = await PHONE.check()
    except RuntimeError as e:
        mark("phone", False, e)
        raise HTTPException(502, str(e)) from e
    kv_set("megafon_api", r["api"])
    mark("phone", True)
    return r


class DStatus(BaseModel):
    status: str | None = None
    auto: bool | None = None
    goal: str | None = Field(None, max_length=1500)
    phone: str | None = Field(None, max_length=40)


@app.patch("/api/dialogs/{did}")
async def patch_dialog(did: int, b: DStatus):
    d = q("select * from dialogs where id=?", did)
    if not d:
        raise HTTPException(404)
    truck = None
    if b.status:
        if b.status not in DIALOG_STATUSES or b.status == "writing":
            raise HTTPException(400, f"Статус должен быть одним из {[s for s in DIALOG_STATUSES if s != 'writing']}")
        DB.execute("update dialogs set status=?, updated=? where id=?", (b.status, time.time(), did))
        lid = d[0]["load_id"]
        DB.execute("update loads set status=? where id=?", ({"taken": "taken", "declined": "declined"}.get(b.status, "dialog"), lid))
        who = auth.record(DB, f"dialog_{b.status}", did)
        if b.status in ("taken", "declined"):
            log(f"{who}: {'взяли груз' if b.status == 'taken' else 'отказались'} (диалог #{did})", "info")
        if b.status == "taken" and d[0]["status"] != "taken":
            truck = await occupy_truck(lid)
        elif d[0]["status"] == "taken" and b.status != "taken":
            log(f"{who}: диалог #{did} больше не «взяли» — проверьте статус и дату машины вручную", "error")
    if b.phone is not None:
        phone = calls.norm_phone(b.phone) if b.phone.strip() else None
        if b.phone.strip() and not phone:
            raise HTTPException(400, "Номер должен быть российским: +7 и 10 цифр")
        DB.execute("update dialogs set phone=?, updated=? where id=?", (phone, time.time(), did))
        auth.record(DB, "dialog_phone", did, phone or "номер из АТИ")
    if b.goal is not None:
        if not b.goal.strip():
            raise HTTPException(400, "Сценарий не может быть пустым")
        goal = b.goal.strip().replace("{min_rate_km}", str(settings()["min_rate_km"]))
        DB.execute("update dialogs set goal=?, updated=? where id=?", (goal, time.time(), did))
        auth.record(DB, "dialog_goal", did, goal[:1000])
    if b.auto is not None:
        DB.execute("update dialogs set auto=? where id=?", (int(b.auto), did))
        auth.record(DB, "dialog_auto_on" if b.auto else "dialog_auto_off", did)
    return {"ok": True, "truck": truck}


async def occupy_truck(lid):
    l = q("select * from loads where id=?", lid)
    if not l or not l[0]["truck_id"]:
        return None
    t = q("select * from trucks where id=?", l[0]["truck_id"])[0]
    u = fleet.busy_until(json.loads(l[0]["raw"]), json.loads(l[0]["metrics"] or "{}"))
    city_name = u["city_name"] or t["city_name"]
    city_id, lat, lon = u["city_id"], u["lat"], u["lon"]
    if city_name != t["city_name"] and not city_id:
        found, why = None, ""
        for name in dict.fromkeys([city_name, re.sub(r"\s+(г|д|п|с|х|ст|рп|пгт|пос|дер)\.?$", "", city_name or "").strip()]):
            try:
                found = await city(name)
                break
            except Exception as e:
                why = getattr(e, "detail", None) or str(e)
        if found:
            city_id, lat, lon = found["CityId"], lat or found["Latitude"], lon or found["Longitude"]
        elif big := fleet.nearest_large_city(json.loads(l[0]["raw"])):
            city_id = big["cityId"]
            log(f"Город выгрузки «{city_name}» не нашёл ({why}) — поиск от ближайшего крупного: {big['city']}, {big['distance']} км", "info")
        else:
            log(f"Не нашёл город выгрузки «{city_name}» в справочнике АТИ: {why}", "error")
    t = q("select * from trucks where id=?", t["id"])[0]
    if not city_id:
        city_name, city_id, lat, lon = t["city_name"], t["city_id"], t["lat"], t["lon"]
    free_from = normalize_free_from("busy", u["free_from"])
    DB.execute("update trucks set status='busy', city_name=?, city_id=?, lat=?, lon=?, free_from=? where id=?",
               (city_name, city_id, lat if lat is not None else t["lat"], lon if lon is not None else t["lon"],
                free_from, t["id"]))
    rescore()
    log(f"{t['name']} занята до {free_from}, освободится в {city_name}", "info")
    return q("select * from trucks where id=?", t["id"])[0]


@app.get("/api/trucks")
async def trucks():
    if fleet.release_due(DB):
        rescore()
    return q("select t.*, (select count(*) from loads l where l.truck_id=t.id and l.verdict='relevant' and l.status='new'"
             " and l.updated>=?) relevant"
             " from trucks t order by id", time.time() - LIST_TTL)


class Truck(BaseModel):
    name: str
    driver: str = ""
    city_name: str
    radius: int = Field(150, ge=10, le=MAX_RADIUS)
    body_mask: int = Field(1, ge=1)
    body_name: str = "тент"
    to_city_name: str = Field("", max_length=150)
    to_radius: int = Field(150, ge=10, le=MAX_RADIUS)
    to_district: str = Field("", pattern="^(|" + "|".join(DISTRICTS) + ")$")
    height: float = Field(2.7, gt=0, le=5)
    capacity: float = Field(20, gt=0, le=60)
    free_from: date
    active: bool = True
    status: str = "free"


async def ati_cities(name):
    try:
        r = await ati.client.get("https://api.ati.su/v1.0/dictionaries/cities", params={"name": name})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Не удалось найти город в справочнике АТИ — {ati_err(e)}") from e
    return r.json() or []


async def city(name):
    found = await ati_cities(split_region(name)[0])
    if not found:
        raise HTTPException(400, f"Город «{name}» не найден в справочнике АТИ")
    return pick_city(name, found)


def low(s):
    return (s or "").strip().lower().replace("ё", "е")


def split_region(name):
    m = re.fullmatch(r"(.+?), ([^,()]+)", name.strip())
    return (m[1].strip(), m[2].strip()) if m else (name.strip(), "")


def pick_city(name, found):
    want, region = (low(x) for x in split_region(name))
    same = [c for c in found if low(c.get("CityName")) == want or low(c.get("CityName")).startswith(want + " ")]
    same = [c for c in same if not region or low(c.get("RegionName")) == region] or same
    return max(same, key=lambda c: c.get("CitySize") or 0) if same else found[0]


@app.get("/api/cities")
async def city_hints(q: str = Query("", max_length=100)):
    if len(q.strip()) < 2:
        return []
    want = low(q)
    found = sorted(await ati_cities(q.strip()), key=lambda c: (not low(c.get("CityName")).startswith(want), -(c.get("CitySize") or 0)))
    return [f"{c['CityName']}, {c['RegionName']}" if c.get("RegionName") else c["CityName"] for c in found[:10]]


GIS_TO_FILTER_TYPE = {1: 2, 2: 1, 4: 0}
GIS_KIND = {2: "город", 1: "область", 0: "страна"}


async def ati_geo_suggest(prefix: str):
    async with httpx.AsyncClient(timeout=8) as c:
        r = await c.post("https://loads.ati.su/gw/gis-dict/public/v1/autocomplete/suggestions",
                         json={"prefix": prefix, "suggestion_types": 7, "limit": 12})
        r.raise_for_status()
        return r.json().get("suggestions") or []


@app.get("/api/geo")
async def geo_hints(q: str = Query("", max_length=100)):
    text = q.strip()
    if len(text) < 2:
        return []
    want = low(text)
    out = []
    for code, (name, _list_id, _stems) in DISTRICTS.items():
        if want in low(code) or want in low(name):
            out.append({"label": f"{code} — {name} ФО", "type": 5, "id": code, "kind": "округ"})
    try:
        for s in await ati_geo_suggest(text):
            ftype = GIS_TO_FILTER_TYPE.get(s.get("type"))
            if ftype is None:
                continue
            item = s.get({2: "city", 1: "region", 0: "country"}[ftype]) or {}
            gid = item.get("id")
            if not gid:
                continue
            if ftype == 2:
                cname = item.get("name") or ""
                rname = (s.get("region") or {}).get("name") or ""
                country = (s.get("country") or {}).get("name") or ""
                if rname and low(rname) != low(cname):
                    label = f"{cname}, {rname}"
                elif country and low(country) != "россия":
                    label = f"{cname}, {country}"
                else:
                    label = cname or s.get("address") or ""
            else:
                label = item.get("name") or s.get("address") or ""
            if label:
                out.append({"label": label, "type": ftype, "id": int(gid), "kind": GIS_KIND[ftype]})
    except httpx.HTTPError:
        for name in await city_hints(text):
            out.append({"label": name, "type": 2, "id": None, "kind": "город"})
    return out[:12]


def _parse_mask(v):
    if v in (None, ""):
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError) as e:
        raise ValueError("Некорректная битовая маска") from e
    if n < 0 or n >= 2**63:
        raise ValueError("Маска вне допустимого диапазона")
    return str(n) if n >= 2**53 else n


class Route(BaseModel):
    from_city: str = Field("Санкт-Петербург", max_length=150)
    from_radius: int = Field(150, ge=10, le=MAX_RADIUS)
    from_geo_type: int | None = Field(None, ge=0, le=5)
    from_geo_id: str | int | None = None
    from_exact: bool = False
    to_city: str = Field("", max_length=150)
    to_radius: int = Field(150, ge=10, le=MAX_RADIUS)
    to_geo_type: int | None = Field(None, ge=0, le=5)
    to_geo_id: str | int | None = None
    to_exact: bool = False

    @model_validator(mode="after")
    def require_any_endpoint(self):
        if not self.from_city.strip() and not self.to_city.strip():
            raise ValueError("Укажите «Откуда» или «Куда»")
        return self


class SearchProfile(BaseModel):
    routes: list[Route] = Field(default_factory=lambda: [Route()], min_length=1, max_length=10)
    body_mask: int | str = 1
    loading_type: int | str = 0
    cargo_types: list[int] = Field(default_factory=list, max_length=50)
    weight_min: float | None = Field(None, ge=0, le=100)
    capacity: float | None = Field(20, gt=0, le=100)
    volume_min: float | None = Field(None, ge=0, le=500)
    volume_max: float | None = Field(None, gt=0, le=500)
    length_min: float | None = Field(None, ge=0, le=50)
    length_max: float | None = Field(None, gt=0, le=50)
    width_min: float | None = Field(None, ge=0, le=10)
    width_max: float | None = Field(None, gt=0, le=10)
    height_min: float | None = Field(None, ge=0, le=10)
    height: float | None = Field(2.7, gt=0, le=10)
    pallets: int | None = Field(None, ge=1, le=200)
    with_dimensions: bool = False
    dogruz: str = Field("any", pattern="^(any|ltl|ftl)$")
    date_option: str = Field("today-plus", pattern="^(today-plus|today|today-tomorrow|today-two-days|tomorrow-plus|tomorrow|tomorrow-one-day|manual)$")
    date_from: str = Field("", max_length=32)
    date_to: str = Field("", max_length=32)
    route_length_min: int | None = Field(None, ge=1, le=20000)
    route_length_max: int | None = Field(None, ge=1, le=20000)
    pay_with_rate: bool = False
    pay_without_rate: bool = False
    pay_nds: bool = False
    pay_no_nds: bool = False
    pay_cash: bool = False
    pay_prepay: bool = False
    rate_total: int | None = Field(None, ge=1, le=100_000_000)
    rate_per_km: int | None = Field(None, ge=1, le=100_000)
    koniki: str = Field("any", pattern="^(any|include|exclude)$")
    round_trip: str = Field("any", pattern="^(any|include|exclude)$")
    hide_permanent: bool = False
    exclude_tenders: bool = False
    hide_team_driving: bool = False
    adr_mode: str = Field("any", pattern="^(any|include|exclude)$")
    adr_classes: list[int] = Field(default_factory=list, max_length=9)
    with_auction: bool = False
    firm_rating: int = Field(0, ge=0, le=5)
    without_claims: bool = False
    firm_ati_id: int | None = Field(None, ge=1, le=999_999_999)
    change_date: int = Field(0, ge=0, le=5)
    sorting_type: int = Field(0, ge=0, le=7)
    default_mode: str = Field("general", pattern="^(general|trucks)$")

    @field_validator("body_mask", "loading_type", mode="before")
    @classmethod
    def check_mask(cls, v):
        return _parse_mask(v)

    @field_validator("adr_classes", mode="before")
    @classmethod
    def check_adr(cls, v):
        if not v:
            return []
        return sorted({int(x) for x in v if 1 <= int(x) <= 9})

    @model_validator(mode="before")
    @classmethod
    def legacy_single_route(cls, v):
        if isinstance(v, dict) and "routes" not in v and {"city_name", "to_city_name", "radius"} & v.keys():
            v = dict(v)
            r = {"from_city": v.pop("city_name", None) or Route().from_city, "to_city": v.pop("to_city_name", "") or "",
                 "from_radius": min(int(v.pop("radius", 150) or 150), MAX_RADIUS)}
            v["routes"] = [r]
        return v


class SearchQuery(SearchProfile):
    page: int = Field(1, ge=1, le=100)
    refresh: bool = False


search_refresh_lock = asyncio.Lock()


@app.get("/api/search/cache")
async def search_cache():
    saved = kv_get("search_last_result")
    if not saved:
        return None
    result = json.loads(saved)
    try:
        result["profile"] = SearchProfile.model_validate(result.get("profile") or {}).model_dump()
    except ValueError:
        return None
    return result


@app.get("/api/search/profile")
async def search_profile():
    saved = kv_get("search_profile")
    return SearchProfile.model_validate_json(saved).model_dump() if saved else SearchProfile().model_dump()


@app.put("/api/search/profile", dependencies=[Depends(auth.require_owner)])
async def save_search_profile(b: SearchProfile):
    kv_set("search_profile", b.model_dump_json())
    auth.record(DB, "search_profile", None, "; ".join(f"{r.from_city} → {r.to_city or 'везде'}" for r in b.routes))
    return b.model_dump()


GENERAL_PAGES = 3
UI_PAGE_SIZE = 30
GLOBAL_SLICES = [(2, "свежие"), (1, "топ ₽/км за 3ч"), (6, "топ ставка за 3ч")]


def _rank_key(load):
    m = load["metrics"]
    return (load["verdict"] != "filtered", load["score"], m.get("per_km") or 0, m.get("gross") or 0)


def _slice_pool(pool: dict, page: int) -> dict:
    all_loads = pool["loads"]
    total_pages = max(1, (len(all_loads) + UI_PAGE_SIZE - 1) // UI_PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * UI_PAGE_SIZE
    end = start + UI_PAGE_SIZE
    return {
        "loads": all_loads[start:end],
        "total": pool["total"],
        "ranked": len(all_loads),
        "page": page,
        "pages": total_pages,
        "more": end < len(all_loads),
        "profile": pool["profile"],
        "public_only": pool["public_only"],
        "updated_at": pool.get("updated_at"),
        "response_bytes": pool.get("response_bytes", 0),
        "duration_seconds": pool.get("duration_seconds", 0),
    }


def _remember_cache(key: str, data: dict, prefix_list_key: str = "search_cache_keys", limit: int = 100):
    kv_set(key, json.dumps(data))
    keys = [k for k in kv_get(prefix_list_key, []) if k != key]
    keys.append(key)
    for expired in keys[:-limit]:
        DB.execute("delete from kv where k=?", (expired,))
    kv_set(prefix_list_key, keys[-limit:])


@app.post("/api/search")
async def general_search(b: SearchQuery, ext: bool = False):
    if ext:
        use_ext()
    if b.sorting_type == 0:
        pool_key = "search_cache:pool:" + b.model_dump_json(exclude={"page", "refresh"})
        saved_pool = kv_get(pool_key)
        if saved_pool and not b.refresh:
            page_res = _slice_pool(json.loads(saved_pool), b.page)
            return page_res
        if search_refresh_lock.locked():
            raise HTTPException(409, "Обновление уже выполняется. Дождитесь завершения.")
        async with search_refresh_lock:
            kv_set("search_last_attempt", time.time())
            started = time.monotonic()
            ati.search_response_bytes.set(0)
            pool = await fetch_general_search(b)
            pool["response_bytes"] = ati.search_response_bytes.get()
            pool["duration_seconds"] = round(time.monotonic() - started, 2)
            pool["updated_at"] = datetime.now(timezone.utc).isoformat()
            _remember_cache(pool_key, pool, "search_cache_keys", 100)
            page_res = _slice_pool(pool, b.page)
            kv_set("search_last_result", json.dumps(page_res))
            return page_res

    cache_key = "search_cache:" + b.model_dump_json(exclude={"refresh"})
    saved = kv_get(cache_key)
    if saved and not b.refresh:
        return json.loads(saved)
    if search_refresh_lock.locked():
        raise HTTPException(409, "Обновление уже выполняется. Дождитесь завершения.")
    async with search_refresh_lock:
        kv_set("search_last_attempt", time.time())
        started = time.monotonic()
        ati.search_response_bytes.set(0)
        result = await fetch_general_search(b)
        result["response_bytes"] = ati.search_response_bytes.get()
        result["duration_seconds"] = round(time.monotonic() - started, 2)
        result["updated_at"] = datetime.now(timezone.utc).isoformat()
        _remember_cache(cache_key, result, "search_cache_keys", 100)
        kv_set("search_last_result", json.dumps(result))
        return result


def _district_code(name: str, geo_type, geo_id):
    if geo_type == 5 and str(geo_id or "") in DISTRICTS:
        return str(geo_id)
    head = name.strip().split()[0].upper() if name.strip() else ""
    if head in DISTRICTS:
        return head
    return None


async def _resolve_endpoint(name: str, geo_type, geo_id):
    text = name.strip()
    if not text:
        return {"city_id": None, "city_name": "", "lat": None, "lon": None, "geo_type": None, "geo_id": None, "district": None}
    if code := _district_code(text, geo_type, geo_id):
        return {"city_id": None, "city_name": text, "lat": None, "lon": None, "geo_type": 5, "geo_id": code, "district": code}
    if geo_type in (0, 1) and geo_id:
        return {"city_id": None, "city_name": text, "lat": None, "lon": None, "geo_type": int(geo_type), "geo_id": int(geo_id), "district": None}
    if geo_type == 2 and geo_id:
        lat = lon = None
        try:
            c = await city(text)
            lat, lon = c["Latitude"], c["Longitude"]
        except HTTPException:
            pass
        return {"city_id": int(geo_id), "city_name": split_region(text)[0], "lat": lat, "lon": lon,
                "geo_type": 2, "geo_id": int(geo_id), "district": None}
    c = await city(text)
    return {"city_id": c["CityId"], "city_name": c.get("CityName", text), "lat": c["Latitude"], "lon": c["Longitude"],
            "geo_type": 2, "geo_id": c["CityId"], "district": None}


async def route_profile(b: SearchProfile, route: Route):
    origin = await _resolve_endpoint(route.from_city, route.from_geo_type, route.from_geo_id)
    target = await _resolve_endpoint(route.to_city, route.to_geo_type, route.to_geo_id)
    base = b.model_dump(exclude={"routes", "default_mode"})
    return {
        **base,
        "height_max": b.height,
        "city_id": origin["city_id"],
        "from_geo_type": origin["geo_type"],
        "from_geo_id": origin["geo_id"],
        "from_district": origin["district"],
        "from_exact": route.from_exact,
        "label": f"{route.from_city or 'откуда угодно'} → {route.to_city or 'везде'}",
        "lat": origin["lat"],
        "lon": origin["lon"],
        "radius": route.from_radius,
        "free_from": date.today().isoformat(),
        "to_city_id": target["city_id"],
        "to_city_name": target["city_name"],
        "to_geo_type": target["geo_type"],
        "to_geo_id": target["geo_id"],
        "to_district": target["district"],
        "to_exact": route.to_exact,
        "to_radius": route.to_radius,
        "to_lat": target["lat"],
        "to_lon": target["lon"],
    }


async def fetch_general_search(b: SearchQuery):
    rules, st = q("select * from rules where active=1"), settings()
    result, seen, total, more = [], set(), 0, False

    def collect(raw_loads, profile, route_idx):
        for raw in raw_loads:
            if raw.get("id") in seen:
                continue
            seen.add(raw.get("id"))
            try:
                value, verdict, reasons, metrics = score(raw, profile, rules, st)
            except (KeyError, TypeError, ValueError) as e:
                log(f"Груз {raw.get('id')} пропущен в общем поиске: {type(e).__name__}", "error")
                continue
            result.append({"id": raw["id"], "truck_id": 0, "raw": raw, "score": value, "route": route_idx,
                           "verdict": verdict, "reasons": reasons, "metrics": metrics, "status": "new"})

    try:
        for i, route in enumerate(b.routes):
            profile = await route_profile(b, route)
            route_total = 0
            if b.sorting_type == 0:
                covered_all = False
                covered_cd: set[int] = set()
                for si, (sort_code, tag) in enumerate(GLOBAL_SLICES):
                    slice_cd = b.change_date or (2 if sort_code in (1, 6) else 0)
                    if covered_all or slice_cd in covered_cd:
                        continue
                    if si > 0:
                        await human_pause()
                    slice_profile = {**profile, "sorting_type": sort_code, "change_date": slice_cd, "label": f"{profile['label']} ({tag})"}
                    slice_got = 0
                    for sp in range(1, 4):
                        if sp > 1:
                            await human_pause()
                        try:
                            raw_loads, slice_total = await ati.search(slice_profile, sp)
                        except ati.ATIWebAuthRequired:
                            raise
                        except ati.ATIWebError as e:
                            if not result:
                                raise
                            log(f"Поиск АТИ ({tag}, стр. {sp}): не открылось ({e})", "error")
                            break
                        route_total = max(route_total, slice_total)
                        collect(raw_loads, profile, i)
                        slice_got += len(raw_loads)
                        if not raw_loads or sp * max(len(raw_loads), 10) >= slice_total:
                            if slice_cd == (b.change_date or 0):
                                covered_all = True
                            else:
                                covered_cd.add(slice_cd)
                            break
                        if len(raw_loads) >= 50 or slice_got >= 100:
                            break
                        if sp == 1 and len(raw_loads) > 18:
                            break
            else:
                first = (b.page - 1) * GENERAL_PAGES + 1
                per_page = 10
                for page in range(first, first + GENERAL_PAGES):
                    if page > first:
                        await human_pause()
                    try:
                        raw_loads, route_total = await ati.search(profile, page)
                    except ati.ATIWebAuthRequired:
                        raise
                    except ati.ATIWebError as e:
                        if not result:
                            raise
                        log(f"Поиск АТИ: страница {page} не открылась, показаны уже найденные грузы ({e})", "error")
                        break
                    collect(raw_loads, profile, i)
                    per_page = max(len(raw_loads), 10)
                    if page * per_page >= route_total or not raw_loads:
                        break
                more = more or b.page * GENERAL_PAGES * per_page < route_total
            total += route_total
    except ati.ATIWebAuthRequired as e:
        mark("ati_search", False, str(e))
        raise HTTPException(409, str(e)) from e
    except ati.ATIWebError as e:
        mark("ati_search", False, str(e))
        raise HTTPException(502, str(e)) from e
    except httpx.HTTPError as e:
        mark("ati_search", False, ati_err(e))
        raise HTTPException(502, ati_err(e)) from e
    result.sort(key=_rank_key, reverse=True)
    mark("ati_search", True)
    return {"loads": result, "total": total, "page": b.page, "more": more and b.page < 100,
            "profile": b.model_dump(exclude={"page", "refresh"}),
            "public_only": any(load["raw"].get("publicOnly") for load in result)}


class RateByHand(BaseModel):
    load: dict
    profile: SearchProfile
    price: int = Field(gt=0, le=100_000_000)
    money: int = 1
    route: int = Field(0, ge=0)


@app.post("/api/search/rate")
async def rate_by_hand(b: RateByHand):
    if b.money not in (1, 2, 3, 23):
        raise HTTPException(400, "Форма оплаты: с НДС, без НДС, наличными или на карту")
    profile = await route_profile(b.profile, b.profile.routes[min(b.route, len(b.profile.routes) - 1)])
    old = b.load.get("rate") if isinstance(b.load.get("rate"), dict) else {}
    raw = {**b.load, "rate": {**{k: old.get(k) for k in ("prepay", "prepayEnabled", "payDays", "payDaysEnabled", "payOnUnload")},
                              "price": b.price, "moneyType": b.money}}
    try:
        value, verdict, reasons, metrics = score(raw, profile, q("select * from rules where active=1"), settings())
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise HTTPException(400, "Не удалось пересчитать этот груз — внесите его вручную") from e
    return {"score": value, "verdict": verdict, "reasons": reasons, "metrics": metrics}


async def destination(b: Truck, old=None):
    name = "" if b.to_district else b.to_city_name.strip()
    if not name:
        return ("", None, None, None, b.to_radius, b.to_district or None)
    if old and old.get("to_city_name") == name and old.get("to_lat") is not None:
        return (name, old["to_city_id"], old["to_lat"], old["to_lon"], b.to_radius, None)
    c = await city(name)
    return (c["CityName"], c["CityId"], c["Latitude"], c["Longitude"], b.to_radius, None)


DEST_COLS = "to_city_name,to_city_id,to_lat,to_lon,to_radius,to_district"


@app.post("/api/trucks")
async def add_truck(b: Truck):
    c = await city(b.city_name)
    check_status(b.status)
    st, ff = form_status(b.status, b.free_from.isoformat())
    to = await destination(b)
    DB.execute("insert into trucks(name,driver,city_name,city_id,lat,lon,radius,body_mask,body_name,height,capacity,free_from,active,status,"
               f"{DEST_COLS}) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (b.name, b.driver, c["CityName"], c["CityId"], c["Latitude"], c["Longitude"], b.radius, b.body_mask,
                b.body_name, b.height, b.capacity, ff, int(b.active), st, *to))
    auth.record(DB, "truck_add", None, b.name)
    return {"ok": True}


@app.put("/api/trucks/{tid}")
async def edit_truck(tid: int, b: Truck):
    t = q("select * from trucks where id=?", tid)
    if not t:
        raise HTTPException(404)
    t = t[0]
    c = {"CityName": t["city_name"], "CityId": t["city_id"], "Latitude": t["lat"], "Longitude": t["lon"]}
    if b.city_name != t["city_name"]:
        c = await city(b.city_name)
    check_status(b.status)
    st, ff = form_status(b.status, b.free_from.isoformat())
    to = await destination(b, t)
    DB.execute("update trucks set name=?,driver=?,city_name=?,city_id=?,lat=?,lon=?,radius=?,body_mask=?,body_name=?,"
               "height=?,capacity=?,free_from=?,active=?,status=?,to_city_name=?,to_city_id=?,to_lat=?,to_lon=?,to_radius=?,"
               "to_district=? where id=?",
               (b.name, b.driver, c["CityName"], c["CityId"], c["Latitude"], c["Longitude"], b.radius, b.body_mask,
                b.body_name, b.height, b.capacity, ff, int(b.active), st, *to, tid))
    auth.record(DB, "truck_edit", tid, b.name)
    rescore()
    return {"ok": True}


def normalize_free_from(status, free_from):
    today = date.today()
    if status == "free" and (free_from or "") > today.isoformat():
        return today.isoformat()
    if status == "busy" and (free_from or "") <= today.isoformat():
        return (today + timedelta(days=1)).isoformat()
    return free_from


def form_status(status, free_from):
    if (free_from or "") > date.today().isoformat():
        return "busy", free_from
    return status, normalize_free_from(status, free_from)


def check_status(s):
    if s not in ("free", "busy"):
        raise HTTPException(400, "Статус машины: free или busy")


class TruckStatus(BaseModel):
    status: str


@app.patch("/api/trucks/{tid}")
async def set_truck_status(tid: int, b: TruckStatus):
    check_status(b.status)
    t = q("select * from trucks where id=?", tid)
    if not t:
        raise HTTPException(404)
    free_from = normalize_free_from(b.status, t[0]["free_from"])
    DB.execute("update trucks set status=?, free_from=? where id=?", (b.status, free_from, tid))
    auth.record(DB, f"truck_{b.status}", tid)
    rescore()
    return q("select * from trucks where id=?", tid)[0]


@app.post("/api/trucks/{tid}/scan")
async def scan_truck_now(tid: int, ext: bool = False, manual: bool = True):
    t = q("select * from trucks where id=?", tid)
    if not t:
        raise HTTPException(404)
    if ext:
        use_ext()
    before = q("select count(*) n from loads where status='new'")[0]["n"]
    try:
        await scan_truck(t[0], manual=manual)
    except ati.ATIWebAuthRequired as e:
        raise HTTPException(409, str(e)) from e
    except ati.ATIWebError as e:
        mark("ati_search", False, f"поиск грузов: {e}")
        raise HTTPException(502, str(e)) from e
    added = q("select count(*) n from loads where status='new'")[0]["n"] - before
    return {"ok": True, "added": max(0, added)}


@app.get("/api/rules")
async def rules():
    return q("select * from rules order by created desc")


@app.post("/api/rules")
async def add_rule(b: Text):
    try:
        r = await add_rule_from_text(b.text)
    except llm.LLMError as e:
        mark("llm", False, e)
        raise HTTPException(503, f"Модель не ответила, правило не добавлено: {e}") from e
    auth.record(DB, "rule_add", r["id"], r["text"])
    return r


class RulePatch(BaseModel):
    active: bool


@app.patch("/api/rules/{rid}")
async def patch_rule(rid: int, b: RulePatch):
    DB.execute("update rules set active=? where id=?", (int(b.active), rid))
    auth.record(DB, "rule_on" if b.active else "rule_off", rid)
    rescore()
    return {"ok": True}


@app.delete("/api/rules/{rid}")
async def del_rule(rid: int):
    DB.execute("delete from rules where id=?", (rid,))
    auth.record(DB, "rule_delete", rid)
    rescore()
    return {"ok": True}


def voice_cfg():
    st = settings()
    return voice.tuned(voice.cfg(), st["call_voice"], st["call_role"])


class VoicePick(BaseModel):
    voice: str
    role: str = ""


@app.post("/api/settings/voice-preview", dependencies=[Depends(auth.require_owner)])
async def voice_preview(b: VoicePick):
    c = voice.cfg()
    if not c["ready"]:
        raise HTTPException(400, "Голос не настроен")
    if b.voice not in voice.VOICES:
        raise HTTPException(400, "Нет такого голоса")
    try:
        wav = await asyncio.wait_for(voice.sample("Здравствуйте! По загрузке звоню, Питер — Мурманск. Груз ещё актуален? "
                                                  "А что везём? С НДС, без? Всё, " + ("понял" if b.voice in voice.MALE else "поняла") + ", спасибо!",
                                                  voice.tuned(c, b.voice, b.role)), 40)
    except Exception as e:
        raise HTTPException(502, f"Яндекс не ответил: {voice.explain(e)}") from e
    return Response(wav, media_type="audio/wav")


@app.get("/api/settings")
async def get_settings():
    u = auth.current()
    if u and u["role"] != "owner":
        s = settings()
        return {**{k: s[k] for k in ("default_goal", "goal_presets", "send_enabled", "auto_start", "call_enabled")},
                "voice_ready": voice.cfg()["ready"], "default_goal_text": goal_text(s)}
    s = settings()
    return {**s, "voice_ready": voice.cfg()["ready"], "default_goal_text": goal_text(s)}


def goal_text(s):
    return str(s["default_goal"]).replace("{min_rate_km}", str(s["min_rate_km"]))


@app.get("/api/costs", dependencies=[Depends(auth.require_owner)])
async def costs():
    return costs_today()


NUM_RANGES = {"vat": (0, 30), "min_rate_km": (1, 1000), "threshold": (0, 100), "scan_minutes": (1, 1440), "pages": (1, 20),
              "auto_score": (0, 100), "auto_per_cycle": (1, 50), "auto_daily": (0, 500),
              "call_after_min": (1, 1440), "call_daily": (0, 1000)}


@app.put("/api/settings", dependencies=[Depends(auth.require_owner)])
async def put_settings(b: dict):
    if "call_hours" in b and not calls.valid_hours(b["call_hours"]):
        raise HTTPException(400, "Окно звонков — в виде 09:00-19:00")
    for k, (lo, hi) in NUM_RANGES.items():
        if k in b:
            v = b[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise HTTPException(400, f"«{k}»: число от {lo} до {hi}")
            if isinstance(DEFAULTS[k], int):
                b[k] = int(v)
    for k in ("send_enabled", "auto_start", "call_enabled"):
        if k in b and not isinstance(b[k], bool):
            raise HTTPException(400, f"«{k}»: да/нет")
    if "goal_presets" in b:
        g = b["goal_presets"]
        if not isinstance(g, list) or not all(isinstance(x, str) for x in g):
            raise HTTPException(400, "Сценарии — список строк")
        g = [x.strip() for x in g if x.strip()]
        if len(g) > 20 or any(len(x) > 1000 for x in g):
            raise HTTPException(400, "Сценариев не больше 20, каждый до 1000 символов")
        b["goal_presets"] = g
    if "company_info" in b and not (isinstance(b["company_info"], str) and len(b["company_info"]) <= 2000):
        raise HTTPException(400, "О компании: до 2000 символов")
    if "call_voice" in b and b["call_voice"] not in voice.VOICES:
        raise HTTPException(400, "Нет такого голоса")
    if "call_role" in b and b["call_role"] and b["call_role"] not in voice.VOICES.get(b.get("call_voice") or settings()["call_voice"], ()):
        raise HTTPException(400, "Эта манера речи недоступна для выбранного голоса")
    if "call_script" in b and not (isinstance(b["call_script"], str) and len(b["call_script"]) <= 6000):
        raise HTTPException(400, "Как говорить с заказчиком: до 6000 символов")
    if "default_goal" in b and not (isinstance(b["default_goal"], str) and 0 < len(b["default_goal"].strip()) <= 1500):
        raise HTTPException(400, "Сценарий по умолчанию: от 1 до 1500 символов")
    for k, v in b.items():
        if k in DEFAULTS:
            DB.execute("insert into kv values(?,?) on conflict(k) do update set v=excluded.v", (k, json.dumps(v)))
    auth.record(DB, "settings", None, json.dumps({k: v for k, v in b.items() if k in DEFAULTS}, ensure_ascii=False)[:1000])
    rescore()
    return settings()


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
async def api_not_found(path: str):
    raise HTTPException(404)


DIST = ROOT.parent / "web" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    async def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404)
        f = (DIST / path).resolve()
        if path and f.is_file() and f.is_relative_to(DIST.resolve()):
            return FileResponse(f)
        return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})
