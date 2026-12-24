import { useEffect, useRef, useState } from "react"
import { Loader2, Mic, PhoneOff } from "lucide-react"
import { Button } from "@/components/ui/button"

const RATE = 44100
const MIC_SILENT = 300
const IDLE = "Звонок завершён: вас не слышно."
const silentText = (mic: string) =>
  `С микрофона «${mic}» не пришло ни звука. Проверьте, что он включён и выбран: значок микрофона в адресной строке браузера, в Windows — «Параметры → Звук → Ввод».`

type Call = {
  ctx: AudioContext; out: GainNode; ws?: WebSocket; stream?: MediaStream
  srcs: AudioBufferSourceNode[]; playAt: number; item: string | null; itemAt: number; live: boolean
  mic: string; peak: number
}
type Ev = { type: string; delta?: string; item_id?: string; text?: string; transcript?: string; seconds?: number; rub?: number }

const b64 = (buf: ArrayBuffer) => {
  const u = new Uint8Array(buf)
  let s = ""
  for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode(...u.subarray(i, i + 0x8000))
  return btoa(s)
}

const roomNoise = (ctx: AudioContext, db = -44, sec = 12) => {
  const rate = ctx.sampleRate, n = rate * sec, fade = Math.floor(rate / 4)
  const buf = ctx.createBuffer(1, n, rate), out = buf.getChannelData(0)
  let s = 7, y = 0, hum = 0, peak = 0
  const raw = new Float32Array(n)
  for (let i = 0; i < n; i++) {
    s = (s * 1664525 + 1013904223) >>> 0
    const g = (s / 0x100000000) * 2 - 1
    y = 0.88 * y + 0.12 * g
    hum = 0.992 * hum + 0.008 * g
    raw[i] = y + 0.7 * hum
    const a = Math.abs(raw[i])
    if (a > peak) peak = a
  }
  const k = Math.pow(10, db / 20) / (peak || 1)
  for (let i = 0; i < n; i++) out[i] = raw[i] * k
  for (let j = 0; j < fade; j++) {
    const a = j / fade
    out[j] = out[j] * a + raw[n - fade + j] * k * (1 - a)
  }
  const src = ctx.createBufferSource()
  src.buffer = buf
  src.loop = true
  return src
}

export default function VoiceTest({ dialogId }: { dialogId: number }) {
  const [state, setState] = useState<"idle" | "connecting" | "listening" | "speaking">("idle")
  const [result, setResult] = useState<{ text: string; transcript?: string; seconds?: number; rub?: number } | null>(null)
  const [mic, setMic] = useState<{ name: string; ok: boolean } | null>(null)
  const call = useRef<Call | null>(null)
  const supported = typeof window !== "undefined" && !!navigator.mediaDevices && "AudioWorkletNode" in window

  const hang = (r?: { text: string; transcript?: string; seconds?: number; rub?: number }) => {
    const c = call.current
    call.current = null
    if (c) {
      c.ws?.close()
      c.stream?.getTracks().forEach((t) => t.stop())
      c.ctx.close().catch(() => {})
    }
    setState("idle")
    setMic(null)
    if (r) setResult(c && r.text === IDLE && c.peak < MIC_SILENT ? { ...r, text: silentText(c.mic) } : r)
  }
  useEffect(() => () => hang(), [])

  const send = (c: Call, ev: object) => { if (c.ws?.readyState === 1) c.ws.send(JSON.stringify(ev)) }

  const play = (c: Call, ev: Ev) => {
    const bin = atob(ev.delta ?? ""), n = bin.length >> 1
    if (!c.live || !n) return
    const buf = c.ctx.createBuffer(1, n, RATE), f = buf.getChannelData(0)
    for (let i = 0; i < n; i++) f[i] = ((bin.charCodeAt(2 * i) | (bin.charCodeAt(2 * i + 1) << 8)) << 16 >> 16) / 32768
    const src = c.ctx.createBufferSource(), now = c.ctx.currentTime, at = c.playAt > now ? c.playAt : now + 0.1
    src.buffer = buf
    src.connect(c.out)
    src.start(at)
    if (ev.item_id !== c.item) { c.item = ev.item_id ?? null; c.itemAt = at }
    c.playAt = at + buf.duration
    c.srcs.push(src)
    src.onended = () => {
      c.srcs.splice(c.srcs.indexOf(src), 1)
      if (call.current === c && !c.srcs.length && !c.live) setState("listening")
    }
    setState("speaking")
  }

  const interrupt = (c: Call) => {
    if (c.live) send(c, { type: "response.cancel" })
    if (c.srcs.length) {
      const ms = Math.max(0, Math.round((c.ctx.currentTime - c.itemAt) * 1000))
      c.srcs.forEach((s) => { s.onended = null; s.stop() })
      c.srcs = []
      c.playAt = 0
      if (c.item) send(c, { type: "conversation.item.truncate", item_id: c.item, audio_end_ms: ms })
    }
    c.live = false
    setState("listening")
  }

  const start = async () => {
    setResult(null)
    const ctx = new AudioContext()
    ctx.resume().catch(() => {})
    const out = ctx.createGain()
    out.connect(ctx.destination)
    const c: Call = { ctx, out, srcs: [], playAt: 0, item: null, itemAt: 0, live: false, mic: "", peak: 0 }
    call.current = c
    setState("connecting")
    try {
      c.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
    } catch (e) {
      const name = e instanceof DOMException ? e.name : ""
      const text = name === "NotAllowedError" ? "Нет доступа к микрофону — разрешите его в браузере."
        : name === "NotFoundError" ? "Микрофон не найден." : name === "NotReadableError" ? "Микрофон занят другой программой."
        : `Микрофон не включился${name ? ` (${name})` : ""}.`
      if (call.current === c) hang({ text })
      return
    }
    if (call.current !== c) { c.stream.getTracks().forEach((t) => t.stop()); return }
    c.mic = c.stream.getAudioTracks()[0]?.label || "микрофон по умолчанию"
    setMic({ name: c.mic, ok: false })
    try {
      await ctx.audioWorklet.addModule("/mic-worklet.js")
    } catch (e) {
      if (call.current === c) hang({ text: `Звук в этом браузере не запустился${e instanceof Error ? ` (${e.message})` : ""}.` })
      return
    }
    if (call.current !== c) return
    const ws = (c.ws = new WebSocket(`${location.origin.replace(/^http/, "ws")}/api/voice/test/${dialogId}`))
    ws.onopen = () => {
      if (call.current !== c) return
      const bg = roomNoise(ctx)
      bg.connect(out)
      bg.start()
    }
    ws.onmessage = (e) => {
      if (call.current !== c) return
      let ev: Ev
      try { ev = JSON.parse(e.data) } catch { return }
      if (ev.type === "response.created") c.live = true
      else if (ev.type === "response.output_audio.delta") play(c, ev)
      else if (ev.type === "input_audio_buffer.speech_started") interrupt(c)
      else if (ev.type === "response.done") { c.live = false; if (!c.srcs.length) setState("listening") }
      else if (ev.type === "end") hang({ text: ev.text ?? "Звонок завершён.", transcript: ev.transcript, seconds: ev.seconds, rub: ev.rub })
    }
    ws.onclose = () => { if (call.current === c) hang({ text: "Связь прервалась." }) }
    const node = new AudioWorkletNode(ctx, "mic", { numberOfOutputs: 0 })
    node.port.onmessage = (e) => {
      if (c.peak < MIC_SILENT) {
        const pcm = new Int16Array(e.data)
        for (let i = 0; i < pcm.length; i++) c.peak = Math.max(c.peak, Math.abs(pcm[i]))
        if (c.peak >= MIC_SILENT) setMic({ name: c.mic, ok: true })
      }
      send(c, { type: "input_audio_buffer.append", audio: b64(e.data) })
    }
    ctx.createMediaStreamSource(c.stream).connect(node)
  }

  if (!supported) return null
  const busy = state !== "idle"
  return (
    <div className="flex flex-col gap-2 rounded-lg border border-dashed p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        {busy
          ? <Button size="sm" variant="destructive" onClick={() => hang({ text: "Звонок завершён." })}><PhoneOff />Положить трубку</Button>
          : <Button size="sm" variant="outline" onClick={start}><Mic />Тестовый звонок: вы — заказчик</Button>}
        <span role="status" aria-live="polite" className="text-xs text-muted-foreground">
          {state === "connecting" ? <span className="inline-flex items-center gap-1"><Loader2 className="size-3 animate-spin" />Подключаюсь…</span>
            : state === "speaking" ? "Говорит агент — можно перебить" : state === "listening" ? "Слушаю вас" : "Агент позвонит вам голосом по сценарию этого диалога. Заказчику ничего не уйдёт."}
        </span>
      </div>
      {mic && (
        <div className={mic.ok ? "text-xs text-muted-foreground" : "text-xs text-amber-700"}>
          Микрофон: {mic.name} · {mic.ok ? "звук идёт" : "звука пока нет — скажите что-нибудь"}
        </div>
      )}
      {result && (
        <div className="text-xs">
          <div className="text-muted-foreground">{result.text}{result.seconds ? ` · ${result.seconds} с · ≈${result.rub} ₽` : ""}</div>
          {result.transcript && <div className="mt-1 whitespace-pre-wrap rounded bg-muted/50 p-2">{result.transcript}</div>}
        </div>
      )}
    </div>
  )
}
