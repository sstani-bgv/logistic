"""Голосовой конвейер без Yandex Realtime: SpeechKit STT → LLM → ElevenLabs."""
import audioop
import logging
import os
import re

import httpx

import llm

log = logging.getLogger("speech")
STT_URL = "https://stt.api.cloud.yandex.net/speech/v1/stt:recognize"
STT_RATE = 16000
MAX_UTTERANCE_BYTES = STT_RATE * 2 * 15  # 15 с речи (лимит SpeechKit v1 — 30 с / 1 МБ)
MIN_SPEECH_BYTES = STT_RATE * 2 // 5  # 200 мс — отсекаем короткие щелчки линии
PRE_ROLL_BYTES = STT_RATE * 2 * 3 // 10  # 300 мс до старта речи, чтобы не резать первую букву
PREFIX_RX = re.compile(r"^(?:Агент|Иван|Диспетчер)\s*:\s*", re.I)


class VAD:
    """Адаптивный детектор речи по энергии PCM (16 кГц, 16-бит моно)."""

    def __init__(self, silence_ms=700, floor=300.0):
        self.silence_bytes = int(STT_RATE * 2 * max(300, silence_ms) / 1000)
        self.floor = float(floor)
        self.pre = bytearray()
        self.buf = bytearray()
        self.active = False
        self.quiet = 0
        self.voiced = 0

    def reset(self):
        self.pre.clear()
        self.buf.clear()
        self.active = False
        self.quiet = 0
        self.voiced = 0

    def feed(self, pcm16):
        """Принимает кусок 16 кГц PCM; возвращает готовую фразу (bytes) или None."""
        if not pcm16:
            return None
        rms = audioop.rms(pcm16, 2)
        start_th = max(self.floor * 2.5, 450.0)
        keep_th = max(self.floor * 1.9, 320.0)

        if not self.active:
            if rms >= start_th:
                self.active = True
                self.buf = bytearray(self.pre) + bytearray(pcm16)
                self.pre.clear()
                self.quiet = 0
                self.voiced = len(pcm16)
            else:
                self.floor = max(120.0, min(1200.0, self.floor * 0.92 + rms * 0.08))
                self.pre += pcm16
                if len(self.pre) > PRE_ROLL_BYTES:
                    del self.pre[:-PRE_ROLL_BYTES]
            return None

        self.buf += pcm16
        if rms >= keep_th:
            self.quiet = 0
            self.voiced += len(pcm16)
        else:
            self.quiet += len(pcm16)

        if self.quiet >= self.silence_bytes or len(self.buf) >= MAX_UTTERANCE_BYTES:
            out = bytes(self.buf) if self.voiced >= MIN_SPEECH_BYTES else None
            self.reset()
            return out
        return None


async def recognize(pcm16, key, folder, client):
    """Распознаёт фразу (16 кГц LPCM) через Yandex SpeechKit v1."""
    if not pcm16:
        return ""
    r = await client.post(
        STT_URL,
        params={"folderId": folder, "lang": "ru-RU", "format": "lpcm", "sampleRateHertz": str(STT_RATE)},
        headers={"Authorization": f"Api-Key {key}"},
        content=pcm16,
    )
    if r.status_code != 200:
        raise httpx.HTTPStatusError(f"SpeechKit {r.status_code}: {r.text[:200]}", request=r.request, response=r)
    return str((r.json() or {}).get("result") or "").strip()


def voice_llm_cfg():
    c = llm.cfg()
    model = os.environ.get("VOICE_LLM_MODEL", "").strip() or c["model"]
    return {**c, "model": model, "timeout": float(os.environ.get("VOICE_LLM_TIMEOUT", "15"))}


async def reply(instructions, history, client, c=None):
    """Один короткий голосовой ответ от LLM (Yandex Cloud DeepSeek и др.)."""
    c = c or voice_llm_cfg()
    url = f"{c['base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {c['key']}"} if c["key"] else {}
    body = {
        "model": c["model"],
        "temperature": 0.4,
        "max_tokens": 120,
        "messages": [{"role": "system", "content": instructions}, *history],
    }
    if "deepseek" in c["model"].lower():
        body["thinking"] = {"type": "disabled"}
    r = await client.post(url, json=body, headers=headers, timeout=c["timeout"])
    if r.status_code != 200:
        raise httpx.HTTPStatusError(f"LLM {r.status_code}: {r.text[:200]}", request=r.request, response=r)
    data = r.json()
    text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if isinstance(data.get("usage"), dict) and llm.USAGE_HOOK:
        u = data["usage"]
        pin, pout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        rub = round(pin / 1000 * c["rub_in"] + pout / 1000 * c["rub_out"], 4)
        llm.USAGE_HOOK(c["model"], pin, pout, rub)
    text = PREFIX_RX.sub("", text).strip().strip("«»\"'")
    return " ".join(text.split())
