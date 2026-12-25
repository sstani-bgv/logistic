import asyncio
import audioop
import base64
import io
import json
import os
import random
import re
import time
import wave

import httpx
import websockets

import eleven
import speech

RATE = 44100
ALLOWED_IN = ("input_audio_buffer.append", "response.cancel", "conversation.item.truncate")
TO_CLIENT = {"response.created", "response.output_audio.delta", "input_audio_buffer.speech_started",
             "input_audio_buffer.speech_stopped", "response.done"}
SAY = ("response.output_audio_transcript.delta", "response.output_text.delta")
HEARD = "conversation.item.input_audio_transcription.completed"
FATAL = {"upstream_unavailable", "server_error", "internal_error"}

CONNECT = websockets.connect
VOICES = {"vera": ("casual", "support"), "sofia": ("casual", "support"), "irina": ("neutral", "formal", "support", "sales", "narrator"),
          "denis": ("neutral", "casual", "formal", "sales"), "sergey": ("support", "sales"), "vasily": ("support", "sales"),
          "ivan": ()}  # ivan — голос ElevenLabs, работает при ELEVENLABS_API_KEY
SPEAK = ("Манера речи: ты живой диспетчер-логист в середине рабочего дня, это твой двадцатый звонок. Говоришь естественно, по-деловому, "
         "слегка устало, без канцелярита и восторга — не как колл-центр и не как робот. "
         "Запрещены сухие штампы вроде «подтверждаю ставку», «форма оплаты», «уточните, пожалуйста», «какую сумму планируете» — "
         "говори проще: «по деньгам сколько?», «с эндээсом или без?», «когда встаём на погрузку?». "
         "Интонация через пунктуацию: ставь «?» в конце каждого вопроса, «—» и «…» для живых пауз и переходов "
         "(«Ага, понял… А по деньгам сколько?», «Сто семьдесят три — это с эндээсом или без?»), «!» в приветствии. "
         "Темп живой, фразы короткие, до 10 слов. Цифры — как говорят логисты: «сто семьдесят три», «двадцать тонн», без «рублей» и «тысяч», если и так понятно. "
         "НДС пиши и произноси одним словом, «эндээс»: «с эндээсом, без?».")
MALE = {"denis", "sergey", "vasily", "ivan"}
FILLERS = ("ага", "угу", "так", "ясно", "понятно", "хорошо", "ну смотрите", "а, вот как", "ну да", "слушайте", "секунду", "ага, ясно")


def fillers(rnd=random):
    pick = rnd.sample(FILLERS, 4)
    return (f"Связки в начале реплики — редко: в большинстве реплик сразу вопрос, без связки. Если связка нужна — бери из этих: "
            f"{', '.join(f'«{x}»' for x in pick)}. Одна и та же связка — не чаще раза за звонок, две реплики подряд со связкой — нельзя.")


def cfg():
    folder = os.environ.get("YC_FOLDER_ID", "")
    model = os.environ.get("YC_RT_MODEL", "speech-realtime-max-tts-live/latest")
    return {
        "key": os.environ.get("YC_RT_API_KEY") or os.environ.get("YC_API_KEY", ""),
        "folder": folder,
        "url": os.environ.get("YC_RT_URL") or f"wss://ai.api.cloud.yandex.net/v1/realtime/openai?model=gpt://{folder}/{model}",
        "ready": bool((os.environ.get("YC_RT_API_KEY") or os.environ.get("YC_API_KEY")) and (folder or os.environ.get("YC_RT_URL"))),
        "voice": os.environ.get("YC_RT_VOICE") or ("vera" if "tts-live" in model else "kirill"),
        "silence_ms": int(os.environ.get("VOICE_SILENCE_MS", 800)),
        "call_sec": int(os.environ.get("VOICE_CALL_SEC", 240)),
        "idle_sec": int(os.environ.get("VOICE_IDLE_SEC", 25)),
        "rub_sec": float(os.environ.get("VOICE_RUB_SEC", 0.1)),
        "rub_day": float(os.environ.get("VOICE_RUB_DAY", 50)),
    }


def session(instructions, c):
    pcm = {"type": "audio/pcm", "rate": c.get("rate", RATE)}
    audio = {"input": {"format": pcm, "turn_detection": {"type": "server_vad", "threshold": 0.65,
                                                         "silence_duration_ms": c["silence_ms"]}}}
    if c.get("tts") == "eleven":  # Яндекс только слышит и пишет ответ текстом, говорит ElevenLabs
        instructions += "\nПиши текст с правильной пунктуацией: в конце каждого вопроса обязательно ставь вопросительный знак «?»."
        return {"type": "realtime", "output_modalities": ["text"], "instructions": instructions, "audio": audio}
    audio["output"] = {"format": pcm, "voice": c["voice"], **({"role": c["role"]} if c.get("role") else {})}
    return {"type": "realtime", "output_modalities": ["audio"], "instructions": instructions, "audio": audio}


def effective(voice):
    """Голос, который реально прозвучит: Иван без ключа ElevenLabs недоступен — тогда Вера."""
    return "vera" if voice == "ivan" and not eleven.ready() else voice


def tuned(c, voice, role):
    voice = effective(voice)
    if voice == "ivan":
        return {**c, "voice": "ivan", "role": None, "tts": "eleven"}
    if "tts-live" not in c["url"] or voice not in VOICES:
        return c
    return {**c, "voice": voice, "role": role if role in VOICES[voice] else None}


def wav(pcm, rate):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


async def sample(text, c):
    if c.get("tts") == "eleven":
        return wav(await eleven.sample(text), eleven.SRC_RATE)
    out = {"format": {"type": "audio/pcm", "rate": RATE}, "voice": c["voice"], **({"role": c["role"]} if c.get("role") else {})}
    pcm = b""
    async with CONNECT(c["url"], additional_headers={"Authorization": f"Api-Key {c['key']}"}, open_timeout=15) as up:
        await up.send(json.dumps({"type": "session.update", "session": {
            "type": "realtime", "output_modalities": ["audio"], "audio": {"output": out},
            "instructions": f"Произнеси дословно текст пользователя, ничего не добавляя. {SPEAK}"}}))
        await up.send(json.dumps({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}))
        await up.send(json.dumps({"type": "response.create"}))
        async for m in up:
            ev = json.loads(m)
            if ev.get("type") == "response.output_audio.delta":
                pcm += base64.b64decode(ev.get("delta") or "")
            elif ev.get("type") == "error":
                raise RuntimeError(str(ev.get("error") or ev)[:200])
            elif ev.get("type") == "response.done":
                break
    return wav(pcm, RATE)


def from_client(ev):
    if not isinstance(ev, dict):
        return None
    t = ev.get("type")
    if t == "input_audio_buffer.append" and isinstance(ev.get("audio"), str) and len(ev["audio"]) <= 200_000:
        return {"type": t, "audio": ev["audio"]}
    if t == "response.cancel":
        return {"type": t}
    if (t == "conversation.item.truncate" and isinstance(ev.get("item_id"), str) and len(ev["item_id"]) <= 100
            and isinstance(ev.get("audio_end_ms"), int) and 0 <= ev["audio_end_ms"] < 10**7):
        return {"type": t, "item_id": ev["item_id"], "content_index": 0, "audio_end_ms": ev["audio_end_ms"]}
    return None


def collect(ev, turns, buf):
    t, said = ev.get("type"), str(ev.get("transcript") or "").strip()
    if t == HEARD and said:
        words, prev = said.split(), buf.get("_heard", [])
        norm = [re.sub(r"[^\w]+", "", w.lower()) for w in words]
        new = " ".join(words[len(prev):]) if prev and norm[:len(prev)] == prev else said
        buf["_heard"] = norm
        if new:
            if turns and turns[-1]["who"] == "Заказчик":
                turns[-1]["text"] += " " + new
            else:
                turns.append({"who": "Заказчик", "text": new})
    elif t in SAY:
        buf.setdefault(t, []).append(str(ev.get("delta") or ""))
    elif t in ("response.created", "response.done"):
        text = "".join(buf.get(SAY[0]) or buf.get(SAY[1]) or []).strip()
        for k in SAY:
            buf.pop(k, None)
        cut = (ev.get("response") or {}).get("status") in ("cancelled", "incomplete")
        if len(text) > 2:
            turns.append({"who": "Агент", "text": text + (" …" if cut else "")})


def explain(e):
    status = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "status_code", None)
    if status in (401, 403):
        return f"Yandex отклонил ключ ({status}) — проверьте YC_API_KEY и роль сервисного аккаунта"
    if status == 429:
        return "Yandex: превышен лимит запросов, попробуйте через минуту"
    if status == 402:
        return "Yandex: закончились деньги на балансе"
    if isinstance(e, (OSError, asyncio.TimeoutError)):
        return f"нет связи с Yandex ({type(e).__name__})"
    return f"{type(e).__name__}: {str(e)[:200]}"


def transcript(turns):
    return "\n".join(f"{x['who']}: {x['text']}" for x in turns)


def fatal(err, heard):
    code, kind = str(err.get("code") or ""), str(err.get("type") or "")
    if code in FATAL or kind in FATAL:
        return True
    if "cancel" in f"{code} {err.get('message') or ''}".lower() or "truncat" in f"{code} {err.get('message') or ''}".lower():
        return False
    return not heard


BYE = re.compile(r"(?i)(до свидания|всего доброго|всего хорошего|хорошего дня|до связи)")


async def talk(recv, send, instructions, c=None, greeting=None):
    c = c or cfg()
    if c.get("tts") == "eleven" and os.environ.get("VOICE_PIPELINE", "stt") != "realtime":
        return await talk_pipeline(recv, send, instructions, c, greeting=greeting)
    return await talk_realtime(recv, send, instructions, c, greeting=greeting)


async def talk_pipeline(recv, send, instructions, c, greeting=None):
    """SpeechKit STT (РФ) → LLM (Yandex Cloud DeepSeek) → ElevenLabs (голос Ивана)."""
    turns, history = [], []
    t0 = last = time.monotonic()
    bye_at, play_end, busy, spoke_once = None, 0.0, False, False
    rate = c.get("rate", RATE)
    vad = speech.VAD(silence_ms=c["silence_ms"])
    heard_q = asyncio.Queue()
    sp = eleven.Speaker(rate)
    http = httpx.AsyncClient(timeout=httpx.Timeout(15, connect=10))
    sys_prompt = instructions + "\nОтвечай только текстом реплики, без кавычек и пояснений. В конце каждого вопроса обязательно ставь «?»."

    async def say(text, item_id):
        nonlocal last, bye_at, play_end, busy, spoke_once
        busy, bye_at = True, None
        await send({"type": "response.created"})
        try:
            async for pcm in sp.stream(text):
                now = time.monotonic()
                play_end = max(play_end, now) + len(pcm) / 2 / rate
                last, spoke_once = now, True
                await send({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode(),
                            "item_id": item_id})
        except Exception as e:
            print(f"[voice] ElevenLabs не озвучил «{text[:40]}»: {explain(e)}", flush=True)
            if not spoke_once:
                raise
        finally:
            busy = False
            last = max(last, play_end)
            await send({"type": "response.done"})
        turns.append({"who": "Агент", "text": text})
        history.append({"role": "assistant", "content": text})
        if BYE.search(text):
            bye_at = max(play_end, time.monotonic()) + 1.5

    async def brain():
        nonlocal last
        history.append({"role": "user", "content": "(Заказчик взял трубку)"})
        open_line = (greeting or "").strip()
        if not open_line:
            open_line = await speech.reply(sys_prompt, history, http)
        if open_line:
            await say(open_line, "p0")
        idx = 1
        while True:
            pcm16 = await heard_q.get()
            try:
                said = await speech.recognize(pcm16, c["key"], c.get("folder", ""), http)
            except Exception as e:
                print(f"[voice] SpeechKit STT: {explain(e)}", flush=True)
                if not spoke_once:
                    return "error"
                continue
            if not said:
                continue
            last = time.monotonic()
            turns.append({"who": "Заказчик", "text": said})
            history.append({"role": "user", "content": said})
            try:
                ans = await speech.reply(sys_prompt, history, http)
            except Exception as e:
                print(f"[voice] LLM: {explain(e)}", flush=True)
                continue
            if ans:
                await say(ans, f"p{idx}")
                idx += 1

    async def uplink():
        nonlocal last
        rs = None
        while (ev := await recv()) is not None:
            if not isinstance(ev, dict) or ev.get("type") != "input_audio_buffer.append":
                continue
            raw_b64 = ev.get("audio")
            if not isinstance(raw_b64, str) or len(raw_b64) > 200_000:
                continue
            if busy or time.monotonic() < play_end + 0.25:
                vad.reset()
                continue
            try:
                pcm = base64.b64decode(raw_b64)
            except ValueError:
                continue
            pcm = pcm[: len(pcm) & ~1]
            if not pcm:
                continue
            if rate != speech.STT_RATE:
                pcm, rs = audioop.ratecv(pcm, 2, 1, rate, speech.STT_RATE, rs)
            if utt := vad.feed(pcm):
                last = time.monotonic()
                heard_q.put_nowait(utt)
        return "hangup"

    async def clock():
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if bye_at and now >= bye_at:
                return "bye"
            if now - t0 >= c["call_sec"]:
                return "limit"
            if now - max(last, play_end) >= c["idle_sec"]:
                return "idle"

    tasks = [asyncio.create_task(x) for x in (brain(), uplink(), clock())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await sp.close()
        await http.aclose()
    return done.pop().result(), turns, time.monotonic() - t0


async def talk_realtime(recv, send, instructions, c=None, greeting=None):
    c = c or cfg()
    turns, buf = [], {}
    t0 = last = time.monotonic()
    heard = False
    said = 0.0
    bye_at = None
    rate = c.get("rate", RATE)
    sp = eleven.Speaker(rate) if c.get("tts") == "eleven" else None
    lines = asyncio.Queue()  # (поколение, фраза | None = конец ответа, item_id | (bye, rid))
    gen, rid, pend, item_id, play_end, busy = 0, 0, "", None, 0.0, False
    async with CONNECT(c["url"], additional_headers={"Authorization": f"Api-Key {c['key']}"},
                       max_size=4 * 1024 * 1024, open_timeout=15) as up:
        if greeting:
            instructions += f"\nНачни звонок этой фразой, почти дословно: {greeting}"
        await up.send(json.dumps({"type": "session.update", "session": session(instructions, c)}))
        first = {"type": "response.create"}
        await up.send(json.dumps(first))

        async def speak():
            nonlocal last, heard, bye_at, play_end, busy
            while True:
                g, text, item = await lines.get()
                if g != gen:
                    continue
                if text is None:
                    bye, r = item
                    if r == rid:
                        busy = False
                        await send({"type": "response.done"})
                    if bye:
                        bye_at = max(play_end, time.monotonic()) + 1.5
                    continue
                try:
                    async for pcm in sp.stream(text):
                        if g != gen:  # заказчик перебил — дальше не говорим
                            break
                        now = time.monotonic()
                        play_end = max(play_end, now) + len(pcm) / 2 / rate
                        last, heard = now, True
                        await send({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode(),
                                    **({"item_id": item} if item else {})})
                except Exception as e:  # фраза пропала, но звонок продолжается
                    print(f"[voice] ElevenLabs не озвучил «{text[:40]}»: {explain(e)}", flush=True)

        async def down():
            nonlocal last, heard, said, bye_at, gen, rid, pend, item_id, play_end, busy
            async for raw in up:
                ev = json.loads(raw)
                t = ev.get("type")
                if t == "error":
                    if fatal(ev.get("error") or {}, heard):
                        return "error"
                    continue
                n = len(turns)
                collect(ev, turns, buf)
                if t in ("response.created", "input_audio_buffer.speech_started"):
                    if t == "response.created":
                        said, rid = 0.0, rid + 1
                        if sp:
                            busy = True
                    else:
                        gen += 1
                        busy, play_end = False, 0.0
                    pend, item_id = "", None
                    bye_at = None
                elif t == "response.output_audio.delta":
                    said += len(ev.get("delta") or "") * 3 / 4 / (2 * rate)
                elif sp and t == "response.output_text.delta":
                    pend += str(ev.get("delta") or "")
                    item_id = ev.get("item_id") or item_id
                elif t == "response.done":
                    ok = (ev.get("response") or {}).get("status", "completed") == "completed"
                    if sp and ok and pend.strip():
                        lines.put_nowait((gen, pend.strip(), item_id))
                    pend, item_id = "", None
                    bye = ok and len(turns) > n and turns[-1]["who"] == "Агент" and bool(BYE.search(turns[-1]["text"]))
                    if sp:
                        lines.put_nowait((gen, None, (bye, rid)))
                    elif bye:
                        bye_at = time.monotonic() + said + 1.5
                if t in TO_CLIENT and not (sp and t == "response.done"):
                    last, heard = time.monotonic(), heard or t == "response.output_audio.delta"
                    await send({k: ev[k] for k in ("type", "delta", "item_id") if k in ev})
            return "error"

        async def uplink():
            while (ev := await recv()) is not None:
                if out := from_client(ev):
                    if sp and out["type"] == "input_audio_buffer.append" and (busy or time.monotonic() < play_end + 0.25):
                        n = len(base64.b64decode(out["audio"]))
                        out = {"type": out["type"], "audio": base64.b64encode(bytes(n)).decode()}
                    await up.send(json.dumps(out))
            return "hangup"

        async def clock():
            while True:
                await asyncio.sleep(1)
                now = time.monotonic()
                if bye_at and now >= bye_at:
                    return "bye"
                if now - t0 >= c["call_sec"]:
                    return "limit"
                if now - last >= c["idle_sec"]:
                    return "idle"

        tasks = [asyncio.create_task(x) for x in (down(), uplink(), clock())]
        voice_task = asyncio.create_task(speak()) if sp else None
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in [*tasks, *([voice_task] if voice_task else [])]:
                t.cancel()
            await asyncio.gather(*tasks, *([voice_task] if voice_task else []), return_exceptions=True)
            if sp:
                await sp.close()
    collect({"type": "response.done"}, turns, buf)
    return done.pop().result(), turns, time.monotonic() - t0
