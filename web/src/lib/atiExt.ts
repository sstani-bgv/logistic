import { useEffect, useRef } from "react"
import { toast } from "sonner"
import { api } from "@/lib/api"

/** Стоит расширение «Логистик — поиск на АТИ»: запросы к бирже пойдут из этого браузера, под входом логиста. */
export const hasAtiExt = () => document.documentElement.dataset.atiExt === "1"

let seq = 0
function ext<T>(msg: unknown): Promise<T> {
  const id = ++seq
  return new Promise((resolve) => {
    const on = (e: MessageEvent) => {
      if (e.source !== window || e.data?.from !== "ati-ext" || e.data.id !== id) return
      removeEventListener("message", on)
      resolve(e.data.res)
    }
    addEventListener("message", on)
    postMessage({ to: "ati-ext", id, msg }, location.origin)
  })
}

type Job = { id: number; body: { page: number }; label: string }

/** Пока идёт запрос run (с ?ext=1), забираем у сервера запросы к бирже и выполняем их расширением.
 *  Статус — в одном обновляемом уведомлении: логист видит, что поиск идёт, а не завис. */
async function withAtiExt<T>(run: () => Promise<T>): Promise<T> {
  if (running) throw new Error("Поиск на АТИ уже идёт — дождитесь окончания")
  running = true
  localStorage.setItem(LAST_KEY, String(Date.now()))
  let done = false
  let pages = 0
  const status = (text: string) => toast.loading(text, { id: "ati-ext", duration: Infinity })
  status("Открываем АТИ в фоновой вкладке…")
  const pump = async () => {
    while (!done) {
      try {
        const job = await api<Job | null>("/ext/job")
        if (!job) continue
        status(`АТИ: ${job.label || "поиск"} — страница ${job.body.page}. Просмотрено страниц: ${pages}`)
        const res = await ext({ type: "search", body: job.body })
        pages++
        await api(`/ext/job/${job.id}`, { body: res })
      } catch {
        await new Promise((r) => setTimeout(r, 1000))
      }
    }
  }
  void pump()
  try { return await run() }
  finally { done = true; running = false; toast.dismiss("ati-ext"); void ext({ type: "close" }) }
}
let running = false  // одна вкладка АТИ на браузер: два поиска разом перебивали бы друг друга

/** Запрос к API, который смотрит биржу: с расширением — через браузер логиста (?ext=1), без него сервер вернёт
 *  «установите расширение» или выдачу из кэша. */
export function atiApi<T>(path: string, opts: { method?: string; body?: unknown } = {}): Promise<T> {
  if (!hasAtiExt()) return api<T>(path, opts)
  return withAtiExt(() => api<T>(`${path}${path.includes("?") ? "&" : "?"}ext=1`, opts))
}

const LAST_KEY = "ati:lastRefresh"

/** Автообновление «Грузов»: при открытии, если давно не смотрели биржу, и дальше раз в 10–15 мин, пока вкладка
 *  на виду. Интервал случайный, в свёрнутой вкладке не ищем: так ходит на АТИ живой логист, а не таймер. */
export function useAtiAutoRefresh(refresh: () => void, enabled: boolean) {
  const ref = useRef(refresh)
  ref.current = refresh
  useEffect(() => {
    if (!enabled || !hasAtiExt()) return
    const every = (10 + Math.random() * 5) * 60_000
    const tick = () => {
      if (running || document.visibilityState !== "visible") return
      if (Date.now() - Number(localStorage.getItem(LAST_KEY) || 0) >= every) ref.current()
    }
    tick()
    const timer = setInterval(tick, 30_000)
    document.addEventListener("visibilitychange", tick)
    return () => { clearInterval(timer); document.removeEventListener("visibilitychange", tick) }
  }, [enabled])
}
