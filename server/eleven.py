"""Голос ElevenLabs для звонков: Яндекс слышит и думает (текстом), ElevenLabs говорит."""
import asyncio
import audioop
import logging
import os
import re

import httpx

log = logging.getLogger("eleven")
IVAN = "DhwIuljOm695yhWY4OpF"
SRC_RATE = 16000
URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream?output_format=pcm_16000"
SAY_AS = [  # как прочитать вслух то, что модель пишет буквами
    (re.compile(r"(?i)\bс\s+НДС\b"), "с эндээсом"),
    (re.compile(r"(?i)\bбез\s+НДС\b"), "без эндээса"),
    (re.compile(r"\bНДС\b"), "эндээс"),
    (re.compile(r"\bАТИ\b"), "ати"),
    (re.compile(r"\bИП\b"), "ипэ"),
    (re.compile(r"\bООО\b"), "о-о-о"),
]
QUESTION = re.compile(
    r"(?i)(?:^|[.!?,]\s*)(?:а\s+)?(?:сколько|како[йея]|какую|какие|где|когда|куда|откуда|почему|зачем|что\s|кто\s|"
    r"готов[ыа]?|есть\s+ли|можно\s+ли)\b|\b(?:устраивает|актуален|актуально|актуальна|подходит)\b|или\s+без\s*$"
)
SENTENCE = re.compile(r"(.+?[.!?…]+)(\s+|$)", re.S)


def cfg():
    return {"key": os.environ.get("ELEVENLABS_API_KEY", ""), "voice": os.environ.get("ELEVENLABS_VOICE_ID") or IVAN,
            "model": os.environ.get("ELEVENLABS_MODEL") or "eleven_multilingual_v2", "proxy": os.environ.get("ELEVENLABS_PROXY") or None,
            "stability": float(os.environ.get("ELEVENLABS_STABILITY", 0.32)), "style": float(os.environ.get("ELEVENLABS_STYLE", 0.45)),
            "speed": float(os.environ.get("ELEVENLABS_SPEED", 1.02))}


def ready():
    return bool(cfg()["key"])


def speakable(text):
    for rx, sub in SAY_AS:
        text = rx.sub(sub, text)
    text = text.strip()
    if text and text[-1] not in ".!?…" and QUESTION.search(text):
        text += "?"
    return text


def split(buf):
    """Готовые к озвучке предложения и остаток, который ещё дописывается."""
    out, end = [], 0
    for m in SENTENCE.finditer(buf):
        if not m.group(2) and m.end() == len(buf):
            break  # точка в самом конце — может быть «...» или число, ждём следующий кусок
        out.append(m.group(1).strip())
        end = m.end()
    return out, buf[end:]


class Speaker:
    """Одно keep-alive соединение на звонок: второй и следующие ответы начинают звучать быстрее."""

    def __init__(self, rate, c=None, client=None):
        self.c, self.rate = c or cfg(), rate
        self.http = client or httpx.AsyncClient(proxy=self.c["proxy"], timeout=httpx.Timeout(15, connect=10))
        self.rs = None

    async def close(self):
        await self.http.aclose()

    async def stream(self, text):
        text = speakable(text)
        if not text:
            return
        body = {"text": text, "model_id": self.c["model"],
                "voice_settings": {"stability": self.c["stability"], "similarity_boost": 0.75, "style": self.c["style"],
                                   "speed": self.c["speed"], "use_speaker_boost": True}}
        for attempt in range(3):
            sent = False
            try:
                async with self.http.stream("POST", URL.format(voice=self.c["voice"]), json=body,
                                            headers={"xi-api-key": self.c["key"]}) as r:
                    if r.status_code != 200:
                        err = (await r.aread())[:200]
                        raise httpx.HTTPStatusError(f"ElevenLabs {r.status_code}: {err!r}", request=r.request, response=r)
                    carry = b""
                    async for chunk in r.aiter_bytes(chunk_size=6400):
                        pcm = carry + chunk
                        cut = len(pcm) & ~1
                        pcm, carry = pcm[:cut], pcm[cut:]
                        if not pcm:
                            continue
                        if self.rate != SRC_RATE:
                            pcm, self.rs = audioop.ratecv(pcm, 2, 1, SRC_RATE, self.rate, self.rs)
                        sent = True
                        yield pcm
                return
            except (httpx.HTTPError, OSError) as e:
                log.warning("ElevenLabs, попытка %s: %s", attempt + 1, e)
                if sent or attempt == 2:  # полфразы уже прозвучало — не повторяем её заново
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))


async def sample(text, rate=SRC_RATE):
    sp = Speaker(rate)
    try:
        return b"".join([pcm async for pcm in sp.stream(text)])
    finally:
        await sp.close()
