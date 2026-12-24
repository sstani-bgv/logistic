import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

import main
import voice
from test_fleet import dialog, load_raw, truck


class FakeYandex:
    def __init__(self, script=None):
        self.got, self.out = [], asyncio.Queue()
        self.script = script or []
        self.url = self.headers = None

    def __call__(self, url, additional_headers=None, **kw):
        self.url, self.headers = url, additional_headers
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        ev = json.loads(raw)
        self.got.append(ev)
        if ev["type"] == "response.create":
            for x in [{"type": "response.created"},
                      {"type": "response.output_audio.delta", "delta": "AAAA", "item_id": "i1"},
                      {"type": "response.output_audio_transcript.delta", "delta": "Здравствуйте, "},
                      {"type": "response.output_audio_transcript.delta", "delta": "груз актуален?"},
                      {"type": "response.done"}]:
                await self.out.put(x)
        if ev["type"] == "input_audio_buffer.append":
            for x in self.script:
                await self.out.put(x)
            self.script = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.out.get())


@pytest.fixture(autouse=True)
def clean():
    for t in ("trucks", "loads", "dialogs", "messages", "voice_usage"):
        main.DB.execute(f"delete from {t}")
    main.VOICE_LIVE.clear()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("YC_API_KEY", "test-key")
    monkeypatch.setenv("YC_FOLDER_ID", "b1gtest")
    monkeypatch.setenv("VOICE_IDLE_SEC", "3")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    main.DB.execute("delete from voice_usage")


def test_from_client_filters():
    assert voice.from_client({"type": "input_audio_buffer.append", "audio": "QQ=="}) == {"type": "input_audio_buffer.append", "audio": "QQ=="}
    assert voice.from_client({"type": "session.update", "session": {"instructions": "взлом"}}) is None
    assert voice.from_client({"type": "input_audio_buffer.append", "audio": "x" * 300_000}) is None
    assert voice.from_client({"type": "conversation.item.truncate", "item_id": "i", "audio_end_ms": 5})["content_index"] == 0


def test_talk_collects_transcript_and_uses_instructions(env, monkeypatch):
    fake = FakeYandex([{"type": "conversation.item.input_audio_transcription.completed", "transcript": "Да, грузим завтра с 10"},
                       {"type": "response.created"},
                       {"type": "response.output_audio_transcript.delta", "delta": "Спасибо, логист перезвонит."},
                       {"type": "response.done"}])
    monkeypatch.setattr(voice, "CONNECT", fake)
    inbox = [{"type": "input_audio_buffer.append", "audio": "QQ=="}, {"type": "session.update"}]
    sent = []

    async def recv():
        await asyncio.sleep(0.05)
        return inbox.pop(0) if inbox else None

    async def send(ev):
        sent.append(ev)
    reason, turns, secs = asyncio.run(voice.talk(recv, send, "ИНСТРУКЦИЯ", voice.cfg()))
    assert reason == "hangup"
    assert fake.headers == {"Authorization": "Api-Key test-key"} and "gpt://b1gtest/" in fake.url
    assert fake.got[0]["session"]["instructions"] == "ИНСТРУКЦИЯ"
    assert not any(e["type"] == "session.update" for e in fake.got[1:])
    assert voice.transcript(turns) == "Агент: Здравствуйте, груз актуален?\nЗаказчик: Да, грузим завтра с 10\nАгент: Спасибо, логист перезвонит."
    assert {"type": "response.output_audio.delta", "delta": "AAAA", "item_id": "i1"} in sent
    assert not any("transcript" in e for e in sent)


def test_ws_test_call(env, monkeypatch, make_client):
    did = dialog(truck(), load_raw(), status="waiting")
    fake = FakeYandex()
    monkeypatch.setattr(voice, "CONNECT", fake)
    c = make_client("logist")
    with c.websocket_connect(f"/api/voice/test/{did}") as ws:
        assert ws.receive_json()["type"] == "response.created"
        ws.close()
    instr = fake.got[0]["session"]["instructions"]
    assert "по телефону" in instr and "Цель переговоров: g" in instr and "ничего не покупаешь" in instr
    row = main.q("select * from voice_usage")[0]
    assert row["dialog_id"] == did and row["login"]
    assert main.q("select count(*) n from messages where dialog_id=?", did)[0]["n"] == 0


def test_ws_requires_login_and_same_origin(env, make_client):
    did = dialog(truck(), load_raw(), status="waiting")
    with pytest.raises(Exception):
        with TestClient(main.app).websocket_connect(f"/api/voice/test/{did}") as ws:
            ws.receive_json()
    with pytest.raises(Exception):
        with make_client("logist").websocket_connect(f"/api/voice/test/{did}", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()


def test_ws_not_configured_and_daily_cap(env, monkeypatch, make_client):
    did = dialog(truck(), load_raw(), status="waiting")
    c = make_client("logist")
    monkeypatch.delenv("YC_API_KEY")
    with c.websocket_connect(f"/api/voice/test/{did}") as ws:
        assert "не настроен" in ws.receive_json()["text"]
    monkeypatch.setenv("YC_API_KEY", "k")
    main.DB.execute("insert into voice_usage(ts,dialog_id,seconds,cost,login,reason) values(strftime('%s','now'),?,600,60,'x','limit')", (did,))
    with c.websocket_connect(f"/api/voice/test/{did}") as ws:
        assert "лимит" in ws.receive_json()["text"]


def test_collect_cumulative_transcript_and_cut_answers():
    turns, buf = [], {}
    for x in ["да", "да слушаю", "да слушаю груз актуален"]:
        voice.collect({"type": voice.HEARD, "transcript": x}, turns, buf)
    voice.collect({"type": "response.created"}, turns, buf)
    voice.collect({"type": "response.output_audio_transcript.delta", "delta": "Г"}, turns, buf)
    voice.collect({"type": "response.done", "response": {"status": "cancelled"}}, turns, buf)
    voice.collect({"type": "response.output_audio_transcript.delta", "delta": "Понял, а адрес погрузки"}, turns, buf)
    voice.collect({"type": "response.done", "response": {"status": "cancelled"}}, turns, buf)
    voice.collect({"type": voice.HEARD, "transcript": "да слушаю груз актуален Шушары"}, turns, buf)
    voice.collect({"type": voice.HEARD, "transcript": "Колпино"}, turns, buf)
    assert voice.transcript(turns) == ("Заказчик: да слушаю груз актуален\nАгент: Понял, а адрес погрузки …\n"
                                       "Заказчик: Шушары Колпино")


def test_voice_prompt_forbids_agreeing():
    import agent
    v = agent.VOICE.split("\n")[1]
    assert v.startswith("ГЛАВНОЕ ПРАВИЛО") and "«подходит»" in v and "«берём»" in v


def test_greeting_has_route_and_goes_first(env, monkeypatch):
    import agent
    g = agent.greeting(load_raw())
    assert g.startswith("Здравствуйте! По загрузке звоню") and "Санкт-Петербург — Москва" in g and len(g.split()) <= 16
    assert agent.greeting({}).endswith("на АТИ. Груз ещё актуален?")
    fake = FakeYandex()
    monkeypatch.setattr(voice, "CONNECT", fake)

    async def recv():
        return None
    asyncio.run(voice.talk(recv, lambda ev: asyncio.sleep(0), "И", voice.cfg(), greeting=g))
    assert fake.got[0]["session"]["instructions"].endswith(f"Начни звонок этой фразой, почти дословно: {g}")
    assert fake.got[1] == {"type": "response.create"}


def test_call_ends_after_goodbye(env, monkeypatch):
    fake = FakeYandex([{"type": "conversation.item.input_audio_transcription.completed", "transcript": "Всё, жду звонка"},
                       {"type": "response.created"},
                       {"type": "response.output_audio.delta", "delta": "AAAA", "item_id": "i2"},
                       {"type": "response.output_audio_transcript.delta", "delta": "Спасибо, логист перезвонит. До свидания!"},
                       {"type": "response.done"}])
    monkeypatch.setattr(voice, "CONNECT", fake)
    monkeypatch.setenv("VOICE_IDLE_SEC", "30")
    sent = [{"type": "input_audio_buffer.append", "audio": "QQ=="}]

    async def recv():
        if sent:
            return sent.pop()
        await asyncio.sleep(60)

    async def send(ev):
        pass
    t0 = time.monotonic()
    reason, turns, _ = asyncio.run(voice.talk(recv, send, "И", voice.cfg()))
    assert reason == "bye" and time.monotonic() - t0 < 5
    assert turns[-1]["text"].endswith("До свидания!")


def test_interrupted_goodbye_does_not_hang_up(env, monkeypatch):
    fake = FakeYandex([{"type": "conversation.item.input_audio_transcription.completed", "transcript": "Всё"},
                       {"type": "response.created"},
                       {"type": "response.output_audio_transcript.delta", "delta": "Спасибо, всего доброго"},
                       {"type": "response.done", "response": {"status": "cancelled"}},
                       {"type": "input_audio_buffer.speech_started"}])
    monkeypatch.setattr(voice, "CONNECT", fake)
    monkeypatch.setenv("VOICE_IDLE_SEC", "3")
    sent = [{"type": "input_audio_buffer.append", "audio": "QQ=="}]

    async def recv():
        if sent:
            return sent.pop()
        await asyncio.sleep(60)

    async def send(ev):
        pass
    reason, turns, _ = asyncio.run(voice.talk(recv, send, "И", voice.cfg()))
    assert reason == "idle"


def test_collect_punctuation_fix_not_duplicated():
    turns, buf = [], {}
    voice.collect({"type": voice.HEARD, "transcript": "Да слушаю"}, turns, buf)
    voice.collect({"type": voice.HEARD, "transcript": "Да, слушаю вас."}, turns, buf)
    assert voice.transcript(turns) == "Заказчик: Да слушаю вас."


def test_greeting_no_double_dot():
    import agent
    l = {"loading": {"location": {"city": "Санкт-Петербург"}}, "unloading": {"location": {"city": "Чехов г."}}}
    assert agent.greeting(l).endswith("Санкт-Петербург — Чехов г. Груз ещё актуален?")


def test_voice_and_role_from_settings():
    c = {**voice.cfg(), "url": "wss://x?model=gpt://f/speech-realtime-max-tts-live/latest"}
    t = voice.tuned(c, "irina", "neutral")
    assert voice.session("И", t)["audio"]["output"] == {"format": {"type": "audio/pcm", "rate": voice.RATE}, "voice": "irina", "role": "neutral"}
    assert voice.tuned(c, "irina", "casual")["role"] is None
    assert "role" not in voice.session("И", voice.tuned(c, "vera", ""))["audio"]["output"]
    assert voice.tuned({**c, "url": "wss://x?model=gpt://f/other"}, "irina", "neutral") == {**c, "url": "wss://x?model=gpt://f/other"}


def test_voice_preview_lets_owner_in(make_client, monkeypatch):
    async def fake(text, c):
        return b"RIFFwav"
    monkeypatch.setattr(voice, "sample", fake)
    monkeypatch.setattr(voice, "cfg", lambda: {"ready": True, "url": "wss://x?model=gpt://f/speech-realtime-max-tts-live/latest", "voice": "vera"})
    assert make_client("owner").post("/api/settings/voice-preview", json={"voice": "vera"}).content == b"RIFFwav"
    assert make_client("logist").post("/api/settings/voice-preview", json={"voice": "vera"}).status_code == 403


def test_fillers_vary_between_calls():
    import random
    a, b = voice.fillers(random.Random(1)), voice.fillers(random.Random(2))
    assert a != b and "редко" in a and "«так»" not in voice.SPEAK



class FakeSpeaker:
    said, closed = [], False

    def __init__(self, rate, *a, **kw):
        self.rate = rate

    async def stream(self, text):
        FakeSpeaker.said.append(text)
        yield b"\x01\x00" * (self.rate // 10)  # 0,1 с звука

    async def close(self):
        FakeSpeaker.closed = True


def test_eleven_text_split_and_pronunciation():
    import eleven
    done, rest = eleven.split("Ага. А что везём? С НДС, без")
    assert done == ["Ага.", "А что везём?"] and rest == "С НДС, без"
    assert eleven.split("Всё, понял.") == ([], "Всё, понял.")
    assert eleven.speakable("С НДС, без?") == "с эндээсом, без?"
    assert eleven.speakable("Ставка без НДС") == "Ставка без эндээса"
    assert eleven.speakable("с ндс или без") == "с эндээсом или без?"
    assert eleven.speakable("понял. сколько готовы заплатить") == "понял. сколько готовы заплатить?"
    assert eleven.speakable("угу. ставка по грузу вас устраивает") == "угу. ставка по грузу вас устраивает?"


def test_ivan_needs_key_and_switches_yandex_to_text(env, monkeypatch):
    import agent
    assert voice.effective("ivan") == "vera" and voice.tuned(voice.cfg(), "ivan", "").get("tts") is None
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    c = voice.tuned(voice.cfg(), "ivan", "casual")
    assert c["tts"] == "eleven" and c["role"] is None
    s = voice.session("И", c)
    assert s["output_modalities"] == ["text"] and "output" not in s["audio"]
    p = agent.call_instructions(load_raw(), {"dist": 700}, truck_row(), "цель", [], "", "Иван", "ivan")
    assert "Ты — Иван, помощник" in p and "мужском роде" in p


def truck_row():
    return {"name": "тягач", "body_name": "тент", "capacity": 20, "height": 2.7, "city_name": "Москва", "free_from": "2026-12-22"}


def test_eleven_speaks_text_answers_and_says_goodbye(env, monkeypatch):
    import eleven
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    monkeypatch.setenv("VOICE_PIPELINE", "realtime")
    monkeypatch.setattr(eleven, "Speaker", FakeSpeaker)
    FakeSpeaker.said, FakeSpeaker.closed = [], False

    class TextYandex(FakeYandex):
        async def send(self, raw):
            ev = json.loads(raw)
            self.got.append(ev)
            if ev["type"] == "response.create":
                for x in [{"type": "response.created"},
                          {"type": "response.output_text.delta", "delta": "Здравствуйте. Груз ", "item_id": "i1"},
                          {"type": "response.output_text.delta", "delta": "актуален?", "item_id": "i1"},
                          {"type": "response.done"},
                          {"type": "conversation.item.input_audio_transcription.completed", "transcript": "Нет, уехал"},
                          {"type": "response.created"},
                          {"type": "response.output_text.delta", "delta": "Понял, спасибо. До свидания!", "item_id": "i2"},
                          {"type": "response.done"}]:
                    await self.out.put(x)
    fake = TextYandex()
    monkeypatch.setattr(voice, "CONNECT", fake)
    sent = []

    async def recv():
        await asyncio.sleep(5)

    async def send(ev):
        sent.append(ev)
    c = voice.tuned(voice.cfg(), "ivan", "")
    reason, turns, secs = asyncio.run(voice.talk(recv, send, "И", {**c, "rate": 16000}))
    assert reason == "bye" and secs < 4
    assert fake.got[0]["session"]["output_modalities"] == ["text"]
    assert FakeSpeaker.said == ["Здравствуйте. Груз актуален?", "Понял, спасибо. До свидания!"]
    audio = [e for e in sent if e["type"] == "response.output_audio.delta"]
    assert len(audio) == 2 and audio[0]["item_id"] == "i1" and FakeSpeaker.closed
    types = [e["type"] for e in sent]
    assert types.index("response.created") < types.index("response.output_audio.delta")
    assert max(i for i, t in enumerate(types) if t == "response.output_audio.delta") < types.index("response.done")
    assert voice.transcript(turns).startswith("Агент: Здравствуйте. Груз актуален?\nЗаказчик: Нет, уехал")


def test_eleven_stops_when_customer_interrupts(env, monkeypatch):
    import eleven
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    monkeypatch.setenv("VOICE_PIPELINE", "realtime")
    FakeSpeaker.said = []

    class Slow(FakeSpeaker):
        async def stream(self, text):
            FakeSpeaker.said.append(text)
            for _ in range(20):
                await asyncio.sleep(0.05)
                yield b"\x01\x00" * 160
    monkeypatch.setattr(eleven, "Speaker", Slow)

    class Interrupt(FakeYandex):
        async def send(self, raw):
            ev = json.loads(raw)
            self.got.append(ev)
            if ev["type"] == "response.create":
                await self.out.put({"type": "response.created"})
                await self.out.put({"type": "response.output_text.delta", "delta": "Длинная фраза. Вторая фраза."})
                await self.out.put({"type": "response.done"})

                async def later():
                    await asyncio.sleep(0.3)
                    await self.out.put({"type": "input_audio_buffer.speech_started"})
                self.t = asyncio.create_task(later())
    monkeypatch.setattr(voice, "CONNECT", Interrupt())
    sent = []

    async def recv():
        await asyncio.sleep(1.5)

    async def send(ev):
        sent.append(ev)
    asyncio.run(voice.talk(recv, send, "И", {**voice.tuned(voice.cfg(), "ivan", ""), "rate": 16000}))
    audio = [e for e in sent if e["type"] == "response.output_audio.delta"]
    assert FakeSpeaker.said == ["Длинная фраза. Вторая фраза."] and 0 < len(audio) < 20


def test_speech_vad_detects_utterance_and_ignores_clicks():
    import struct
    import speech
    vad = speech.VAD(silence_ms=300)
    quiet = b"\x00\x00" * 1600  # 100ms
    loud = struct.pack("<1600h", *([4000, -4000] * 800))  # 100ms
    # 100ms click should be ignored (< 200ms MIN_SPEECH_BYTES)
    assert vad.feed(loud) is None
    for _ in range(4):
        assert vad.feed(quiet) is None
    # 300ms speech followed by 300ms silence -> emits utterance
    assert vad.feed(quiet) is None
    for _ in range(3):
        assert vad.feed(loud) is None
    out = None
    for _ in range(4):
        out = out or vad.feed(quiet)
    assert out is not None and len(out) >= len(loud) * 3


def test_pipeline_stt_llm_eleven_full_call(env, monkeypatch):
    import base64
    import struct
    import eleven
    import speech
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    monkeypatch.setattr(eleven, "Speaker", FakeSpeaker)
    FakeSpeaker.said, FakeSpeaker.closed = [], False
    seen_history = []

    async def fake_recognize(pcm16, key, folder, client):
        assert len(pcm16) > 0 and key == "test-key"
        return "Да, груз актуален, одиннадцать тысяч с НДС"

    async def fake_reply(instructions, history, client, c=None):
        seen_history.append(list(history))
        return "Понял, спасибо! До свидания."

    monkeypatch.setattr(speech, "recognize", fake_recognize)
    monkeypatch.setattr(speech, "reply", fake_reply)

    quiet_b64 = base64.b64encode(b"\x00\x00" * 1600).decode()
    loud_b64 = base64.b64encode(struct.pack("<1600h", *([4000, -4000] * 800))).decode()
    frames = [quiet_b64] * 7 + [loud_b64] * 4 + [quiet_b64] * 6
    sent = []

    async def recv():
        if frames:
            await asyncio.sleep(0.05)
            return {"type": "input_audio_buffer.append", "audio": frames.pop(0)}
        await asyncio.sleep(5)

    async def send(ev):
        sent.append(ev)

    c = {**voice.tuned(voice.cfg(), "ivan", ""), "rate": 16000, "silence_ms": 300}
    reason, turns, secs = asyncio.run(voice.talk(recv, send, "Ты диспетчер Иван", c, greeting="Здравствуйте! Груз актуален?"))
    assert reason == "bye" and secs < 5
    assert FakeSpeaker.said == ["Здравствуйте! Груз актуален?", "Понял, спасибо! До свидания."] and FakeSpeaker.closed
    assert [t["who"] for t in turns] == ["Агент", "Заказчик", "Агент"]
    assert seen_history[0][-1] == {"role": "user", "content": "Да, груз актуален, одиннадцать тысяч с НДС"}
    types = [e["type"] for e in sent]
    assert types == ["response.created", "response.output_audio.delta", "response.done",
                     "response.created", "response.output_audio.delta", "response.done"]
