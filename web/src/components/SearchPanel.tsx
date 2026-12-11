import { useEffect, useMemo, useRef, useState } from "react"
import { createPortal } from "react-dom"
import { toast } from "sonner"
import {
  ArrowLeftRight,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Loader2,
  Plus,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  X,
} from "lucide-react"
import { api, errText, type Load } from "@/lib/api"
import {
  ATI_ADR_CLASSES,
  ATI_CAR_GROUP_MASKS,
  ATI_CAR_TYPES,
  ATI_CARGO_TYPES,
  ATI_CHANGE_DATE_OPTIONS,
  ATI_DATE_OPTIONS,
  ATI_DOGRUZ_OPTIONS,
  ATI_FIRM_RATINGS,
  ATI_LOADING_TYPES,
  ATI_SORTING_OPTIONS,
  maskHas,
  maskLabels,
  maskToggle,
  toMaskBigInt,
} from "@/lib/atiDicts"
import { atiApi, useAtiAutoRefresh } from "@/lib/atiExt"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { GeoInput } from "@/components/GeoInput"
import { MultiPicker, type PickerItem } from "@/components/MultiPicker"
import { cn } from "@/lib/utils"

export type Route = {
  from_city: string
  from_radius: number
  from_geo_type?: number | null
  from_geo_id?: string | number | null
  from_exact?: boolean
  to_city: string
  to_radius: number
  to_geo_type?: number | null
  to_geo_id?: string | number | null
  to_exact?: boolean
}

const NEW_ROUTE: Route = {
  from_city: "",
  from_radius: 150,
  from_geo_type: null,
  from_geo_id: null,
  from_exact: false,
  to_city: "",
  to_radius: 150,
  to_geo_type: null,
  to_geo_id: null,
  to_exact: false,
}

export type TriMode = "any" | "include" | "exclude"

export type Profile = {
  routes: Route[]
  body_mask: number | string
  loading_type: number | string
  cargo_types: number[]
  weight_min: number | null
  capacity: number | null
  volume_min: number | null
  volume_max: number | null
  length_min: number | null
  length_max: number | null
  width_min: number | null
  width_max: number | null
  height_min: number | null
  height: number | null
  pallets: number | null
  with_dimensions: boolean
  dogruz: "any" | "ltl" | "ftl"
  date_option: string
  date_from: string
  date_to: string
  route_length_min: number | null
  route_length_max: number | null
  pay_with_rate: boolean
  pay_without_rate: boolean
  pay_nds: boolean
  pay_no_nds: boolean
  pay_cash: boolean
  pay_prepay: boolean
  rate_total: number | null
  rate_per_km: number | null
  koniki: TriMode
  round_trip: TriMode
  hide_permanent: boolean
  exclude_tenders: boolean
  hide_team_driving: boolean
  adr_mode: TriMode
  adr_classes: number[]
  with_auction: boolean
  firm_rating: number
  without_claims: boolean
  firm_ati_id: number | null
  change_date: number
  sorting_type: number
  default_mode: "general" | "trucks"
}

export type SearchResult = {
  loads: Load[]
  total: number
  ranked?: number
  page: number
  pages?: number
  more?: boolean
  public_only: boolean
  profile: Profile
  updated_at?: string
}

const DEFAULT_PROFILE: Profile = {
  routes: [{ ...NEW_ROUTE, from_city: "Санкт-Петербург" }],
  body_mask: 1,
  loading_type: 0,
  cargo_types: [],
  weight_min: null,
  capacity: 20,
  volume_min: null,
  volume_max: null,
  length_min: null,
  length_max: null,
  width_min: null,
  width_max: null,
  height_min: null,
  height: 2.7,
  pallets: null,
  with_dimensions: false,
  dogruz: "any",
  date_option: "today-plus",
  date_from: "",
  date_to: "",
  route_length_min: null,
  route_length_max: null,
  pay_with_rate: false,
  pay_without_rate: false,
  pay_nds: false,
  pay_no_nds: false,
  pay_cash: false,
  pay_prepay: false,
  rate_total: null,
  rate_per_km: null,
  koniki: "any",
  round_trip: "any",
  hide_permanent: false,
  exclude_tenders: false,
  hide_team_driving: false,
  adr_mode: "any",
  adr_classes: [],
  with_auction: false,
  firm_rating: 0,
  without_claims: false,
  firm_ati_id: null,
  change_date: 0,
  sorting_type: 0,
  default_mode: "general",
}

function hydrateProfile(raw: Partial<Profile>): Profile {
  return {
    ...DEFAULT_PROFILE,
    ...raw,
    routes: (raw.routes?.length ? raw.routes : DEFAULT_PROFILE.routes).map((r) => ({ ...NEW_ROUTE, ...r })),
    cargo_types: raw.cargo_types ?? [],
    adr_classes: raw.adr_classes ?? [],
  }
}

const CAR_ITEMS: PickerItem[] = ATI_CAR_TYPES.map(([label, key]) => ({
  key,
  label,
  group: ATI_CAR_GROUP_MASKS.has(key),
}))
const LOADING_ITEMS: PickerItem[] = ATI_LOADING_TYPES.map(([label, key]) => ({ key, label }))
const CARGO_ITEMS: PickerItem[] = ATI_CARGO_TYPES.map(([id, label]) => ({ key: String(id), label }))
const CARGO_MAP = new Map(ATI_CARGO_TYPES)
const DATE_MAP = new Map(ATI_DATE_OPTIONS)
const CHANGE_MAP = new Map(ATI_CHANGE_DATE_OPTIONS)
const SELECT_CLS = "h-9 w-full rounded-md border bg-background px-2.5 text-sm"

const optNum = (s: string): number | null => {
  const t = s.trim().replace(",", ".")
  if (!t) return null
  const n = Number(t)
  return Number.isFinite(n) && n > 0 ? n : null
}

const optInt = (s: string): number | null => {
  const t = s.replace(/\D/g, "")
  if (!t) return null
  const n = Number(t)
  return Number.isFinite(n) && n > 0 ? n : null
}

function isCityGeo(t?: number | null) {
  return t === null || t === undefined || t === 2
}

function summarizeFilters(p: Profile): string[] {
  const out: string[] = []
  const bodies = maskLabels(p.body_mask, ATI_CAR_TYPES, ATI_CAR_GROUP_MASKS)
  if (bodies.length) out.push(bodies.length <= 2 ? bodies.join(", ") : `Кузов: ${bodies.length}`)
  const loads = maskLabels(p.loading_type, ATI_LOADING_TYPES)
  if (loads.length) out.push(`Загрузка: ${loads.length <= 2 ? loads.join(", ") : loads.length}`)
  if (p.cargo_types.length) out.push(`Груз: ${p.cargo_types.length}`)
  if (p.weight_min || p.capacity) {
    out.push(`Вес ${p.weight_min ? `от ${p.weight_min}` : ""}${p.weight_min && p.capacity ? " " : ""}${p.capacity ? `до ${p.capacity}` : ""} т`.trim())
  }
  if (p.volume_min || p.volume_max) {
    out.push(`Объём ${p.volume_min ? `от ${p.volume_min}` : ""}${p.volume_min && p.volume_max ? " " : ""}${p.volume_max ? `до ${p.volume_max}` : ""} м³`.trim())
  }
  if (p.date_option !== "today-plus") {
    out.push(p.date_option === "manual" && (p.date_from || p.date_to) ? `Даты: ${p.date_from || "…"} — ${p.date_to || "…"}` : (DATE_MAP.get(p.date_option) ?? p.date_option))
  }
  if (p.length_min || p.length_max || p.width_min || p.width_max || p.height_min || p.height || p.pallets || p.with_dimensions) {
    const parts: string[] = []
    if (p.length_min || p.length_max) parts.push(`Д ${p.length_min ?? ""}–${p.length_max ?? ""}`)
    if (p.width_min || p.width_max) parts.push(`Ш ${p.width_min ?? ""}–${p.width_max ?? ""}`)
    if (p.height_min || p.height) parts.push(`В ${p.height_min ? `${p.height_min}–` : "до "}${p.height ?? ""}`)
    if (p.pallets) parts.push(`пал. ≤${p.pallets}`)
    if (p.with_dimensions) parts.push("с габаритами")
    if (parts.length) out.push(parts.join(", "))
  }
  if (p.dogruz === "ftl") out.push("отд. машина")
  if (p.dogruz === "ltl") out.push("только догруз")
  if (p.route_length_min || p.route_length_max) out.push(`Маршрут ${p.route_length_min ?? 0}–${p.route_length_max ?? "∞"} км`)
  const pays: string[] = []
  if (p.pay_nds) pays.push("с НДС")
  if (p.pay_no_nds) pays.push("без НДС")
  if (p.pay_cash) pays.push("нал")
  if (p.pay_prepay) pays.push("предоплата")
  if (p.pay_without_rate) pays.push("без ставки")
  else if (p.pay_with_rate && !pays.length) pays.push("со ставкой")
  if (p.rate_total) pays.push(`от ${p.rate_total.toLocaleString("ru-RU")} ₽`)
  if (p.rate_per_km) pays.push(`от ${p.rate_per_km} ₽/км`)
  if (pays.length) out.push(pays.join(", "))
  if (p.koniki === "include") out.push("с кониками")
  if (p.koniki === "exclude") out.push("без коников")
  if (p.round_trip === "include") out.push("кругорейс")
  if (p.round_trip === "exclude") out.push("без кругорейсов")
  if (p.hide_permanent) out.push("без постоянных")
  if (p.exclude_tenders) out.push("без тендеров")
  if (p.hide_team_driving) out.push("без экипажа")
  if (p.adr_mode === "include") out.push(p.adr_classes.length ? `ADR ${p.adr_classes.join(",")}` : "ADR")
  if (p.adr_mode === "exclude") out.push("без ADR")
  if (p.with_auction) out.push("с Торгами")
  if (p.firm_rating > 0) out.push(`от ${p.firm_rating}★`)
  if (p.without_claims) out.push("без претензий")
  if (p.firm_ati_id) out.push(`АТИ #${p.firm_ati_id}`)
  if (p.change_date > 0) out.push(CHANGE_MAP.get(p.change_date) ?? "")
  return out.filter(Boolean)
}

function countActiveExtra(p: Profile): number {
  let n = 0
  if (toMaskBigInt(p.body_mask) > 0n) n++
  if (toMaskBigInt(p.loading_type) > 0n) n++
  if (p.cargo_types.length) n++
  if (p.weight_min || p.capacity) n++
  if (p.volume_min || p.volume_max) n++
  if (p.length_min || p.length_max || p.width_min || p.width_max || p.height_min || p.height || p.pallets || p.with_dimensions) n++
  if (p.dogruz !== "any") n++
  if (p.date_option !== "today-plus") n++
  if (p.route_length_min || p.route_length_max) n++
  if (p.pay_with_rate || p.pay_without_rate || p.pay_nds || p.pay_no_nds || p.pay_cash || p.pay_prepay || p.rate_total || p.rate_per_km) n++
  if (p.koniki !== "any" || p.round_trip !== "any" || p.hide_permanent || p.exclude_tenders || p.hide_team_driving || p.adr_mode !== "any" || p.with_auction) n++
  if (p.firm_rating > 0 || p.without_claims || p.firm_ati_id) n++
  if (p.change_date > 0 || p.sorting_type !== 0) n++
  return n
}

export default function SearchPanel({
  settings = false,
  active = false,
  onResults,
  onDefaultMode,
  pagerTarget,
}: {
  settings?: boolean
  active?: boolean
  onResults?: (result: SearchResult) => void
  onDefaultMode?: (mode: "general" | "trucks") => void
  pagerTarget?: HTMLElement | null
}) {
  const listTop = useRef<HTMLDivElement>(null)
  const [profile, setProfile] = useState<Profile | null>(null)
  const [busy, setBusy] = useState(false)
  const [page, setPage] = useState(1)
  const [pages, setPages] = useState<number | undefined>()
  const [total, setTotal] = useState<number | null>(null)
  const [ranked, setRanked] = useState<number | undefined>()
  const [more, setMore] = useState(false)
  const [error, setError] = useState("")
  const [expanded, setExpanded] = useState(settings)
  const [updated, setUpdated] = useState<string>()

  const show = (result: SearchResult) => {
    setPage(result.page)
    setPages(result.pages)
    setTotal(result.total)
    setRanked(result.ranked)
    setMore(!!result.more)
    setUpdated(result.updated_at)
    onResults?.(result)
  }

  async function search(value: Profile, nextPage = 1, refresh = false) {
    if (value.routes.some((r) => !r.from_city.trim() && !r.to_city.trim())) {
      setError("Укажите «Откуда» или «Куда» для каждого направления")
      return
    }
    setBusy(true)
    setError("")
    const payload = { ...value, page: nextPage, refresh }
    try {
      if (!refresh && value.sorting_type === 0 && total !== null) {
        try {
          show(await api<SearchResult>("/search", { method: "POST", body: payload }))
          return
        } catch {
          // cache miss — fall through to extension fetch
        }
      }
      show(await atiApi<SearchResult>("/search", { method: "POST", body: payload }))
    } catch (e) {
      setError(errText(e))
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    api<Partial<Profile>>("/search/profile")
      .then((value) => {
        const hydrated = hydrateProfile(value)
        setProfile(hydrated)
        onDefaultMode?.(hydrated.default_mode)
        if (!settings) {
          api<SearchResult | null>("/search/cache")
            .then((cached) => {
              if (cached) {
                const hp = hydrateProfile(cached.profile)
                setProfile(hp)
                show({ ...cached, profile: hp })
              }
            })
            .catch((e) => setError(errText(e)))
        }
      })
      .catch((e) => setError(errText(e)))
  }, [])

  useAtiAutoRefresh(() => {
    if (profile && !busy) void search(profile, 1, true)
  }, active && !settings && !!profile)

  const bodyLabels = useMemo(
    () => (profile ? maskLabels(profile.body_mask, ATI_CAR_TYPES, ATI_CAR_GROUP_MASKS) : []),
    [profile?.body_mask]
  )
  const loadingLabels = useMemo(
    () => (profile ? maskLabels(profile.loading_type, ATI_LOADING_TYPES) : []),
    [profile?.loading_type]
  )
  const cargoLabels = useMemo(
    () => (profile ? profile.cargo_types.map((id) => CARGO_MAP.get(id) ?? `#${id}`) : []),
    [profile?.cargo_types]
  )
  const summaryChips = useMemo(() => (profile ? summarizeFilters(profile) : []), [profile])
  const activeCount = useMemo(() => (profile ? countActiveExtra(profile) : 0), [profile])

  if (!profile) {
    return (
      <>
        <div role="status" className={TOOLBAR}>
          {error || "Загружаем фильтры поиска…"}
        </div>
        <div className={LIST_HEAD} />
      </>
    )
  }

  const patch = (next: Partial<Profile>) => setProfile({ ...profile, ...next })
  const setRoute = (i: number, next: Partial<Route>) =>
    patch({ routes: profile.routes.map((r, j) => (j === i ? { ...r, ...next } : r)) })
  const swapRoute = (i: number) => {
    const r = profile.routes[i]
    setRoute(i, {
      from_city: r.to_city,
      from_radius: r.to_radius,
      from_geo_type: r.to_geo_type,
      from_geo_id: r.to_geo_id,
      from_exact: r.to_exact,
      to_city: r.from_city,
      to_radius: r.from_radius,
      to_geo_type: r.from_geo_type,
      to_geo_id: r.from_geo_id,
      to_exact: r.from_exact,
    })
  }

  const togglePayFlag = (key: "pay_with_rate" | "pay_without_rate" | "pay_nds" | "pay_no_nds" | "pay_cash" | "pay_prepay") => {
    const nextVal = !profile[key]
    if (key === "pay_without_rate" && nextVal) {
      patch({
        pay_without_rate: true,
        pay_with_rate: false,
        pay_nds: false,
        pay_no_nds: false,
        pay_cash: false,
        rate_total: null,
        rate_per_km: null,
      })
      return
    }
    if ((key === "pay_nds" || key === "pay_no_nds" || key === "pay_cash") && nextVal) {
      patch({ [key]: true, pay_with_rate: true, pay_without_rate: false })
      return
    }
    if (key === "pay_with_rate" && !nextVal) {
      patch({ pay_with_rate: false, pay_nds: false, pay_no_nds: false, pay_cash: false, rate_total: null, rate_per_km: null })
      return
    }
    if (key === "pay_with_rate" && nextVal) {
      patch({ pay_with_rate: true, pay_without_rate: false })
      return
    }
    patch({ [key]: nextVal })
  }

  const resetFilters = () => {
    patch({
      ...DEFAULT_PROFILE,
      routes: profile.routes,
      default_mode: profile.default_mode,
      body_mask: 0,
      capacity: null,
      height: null,
    })
  }

  const save = async () => {
    if (profile.routes.some((r) => !r.from_city.trim() && !r.to_city.trim())) {
      setError("Укажите «Откуда» или «Куда» для каждого направления")
      return
    }
    setBusy(true)
    setError("")
    try {
      const saved = await api<Profile>("/search/profile", { method: "PUT", body: profile })
      setProfile(hydrateProfile(saved))
      toast.success("Фильтры общего поиска сохранены")
    } catch (e) {
      setError(errText(e))
    } finally {
      setBusy(false)
    }
  }

  const turnPage = (next: number) => {
    if (!profile) return
    search(profile, next)
    listTop.current?.scrollIntoView({ behavior: "smooth", block: "start" })
  }
  const pager = (
    <span className="ml-auto flex gap-1">
      <Button
        type="button"
        size="icon"
        variant="outline"
        aria-label="Предыдущая страница"
        disabled={busy || page <= 1}
        onClick={() => turnPage(page - 1)}
      >
        <ChevronLeft />
      </Button>
      <Button
        type="button"
        size="icon"
        variant="outline"
        aria-label="Следующая страница"
        disabled={busy || !more}
        onClick={() => turnPage(page + 1)}
      >
        <ChevronRight />
      </Button>
    </span>
  )

  return (
    <>
      <section className={TOOLBAR}>
        {settings && (
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="font-semibold">Общий поиск грузов (критерии АТИ)</h2>
              <p className="text-xs text-muted-foreground">
                Все критерии передаются в поиск АТИ и используются по умолчанию в разделе «Грузы».
              </p>
            </div>
          </div>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault()
            void search(profile, 1, true)
          }}
          className="flex flex-col gap-4"
        >
          {!settings && (
            <div className="flex flex-col gap-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  variant={expanded ? "secondary" : "outline"}
                  aria-expanded={expanded}
                  aria-controls="advanced-search-filters"
                  onClick={() => setExpanded(!expanded)}
                >
                  <SlidersHorizontal className="size-4" />
                  Критерии поиска
                  {activeCount > 0 && (
                    <span className="ml-0.5 rounded-full bg-primary/15 px-1.5 py-0.5 text-xs font-medium text-primary">
                      {activeCount}
                    </span>
                  )}
                  {expanded ? <ChevronUp className="size-4" /> : <ChevronDown className="size-4" />}
                </Button>
                <Button type="submit" disabled={busy}>
                  {busy ? <Loader2 className="animate-spin" /> : <RefreshCw />}
                  {busy ? "Обновляем грузы…" : "Обновить грузы"}
                </Button>
                <div className="ml-auto flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <select
                    aria-label="Сортировка на АТИ"
                    className="h-8 rounded-md border bg-background px-2 text-xs text-foreground"
                    value={profile.sorting_type}
                    onChange={(e) => {
                      const next = { ...profile, sorting_type: Number(e.target.value) }
                      setProfile(next)
                    }}
                  >
                    {ATI_SORTING_OPTIONS.map(([v, l]) => (
                      <option key={v} value={v}>
                        {l}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label="Когда добавлены"
                    className="h-8 rounded-md border bg-background px-2 text-xs text-foreground"
                    value={profile.change_date}
                    onChange={(e) => setProfile({ ...profile, change_date: Number(e.target.value) })}
                  >
                    {ATI_CHANGE_DATE_OPTIONS.map(([v, l]) => (
                      <option key={v} value={v}>
                        {l}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              {!expanded && (
                <div className="flex flex-wrap items-center gap-1.5 text-xs">
                  {profile.routes.map((r, i) => (
                    <span
                      key={i}
                      className="rounded-md bg-muted px-2 py-0.5 font-medium text-foreground"
                    >
                      {r.from_city || "Откуда угодно"}
                      {r.from_city && isCityGeo(r.from_geo_type) ? ` ±${r.from_radius}` : ""}
                      {" → "}
                      {r.to_city || "Любое направление"}
                      {r.to_city && isCityGeo(r.to_geo_type) ? ` ±${r.to_radius}` : ""}
                    </span>
                  ))}
                  {summaryChips.map((chip, i) => (
                    <span key={i} className="rounded-md border bg-background px-2 py-0.5 text-muted-foreground">
                      {chip}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          <div id="advanced-search-filters" hidden={!expanded} className={expanded ? "flex flex-col gap-5" : "hidden"}>
            {/* 1. Направления и длина маршрута */}
            <fieldset className="flex flex-col gap-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <legend className="text-sm font-semibold">Маршрут</legend>
                <span className="text-xs text-muted-foreground">
                  Можно выбрать город, область, страну или федеральный округ (ЦФО, СЗФО…)
                </span>
              </div>
              {profile.routes.map((r, i) => {
                const fromIsCity = isCityGeo(r.from_geo_type)
                const toIsCity = isCityGeo(r.to_geo_type)
                return (
                  <div key={i} className="flex flex-col gap-2 rounded-lg border bg-muted/30 p-3">
                    <div className="flex flex-wrap items-start gap-2">
                      <div className="grid min-w-44 flex-1 gap-1.5">
                        <Label htmlFor={`from-${i}`}>Откуда</Label>
                        <GeoInput
                          id={`from-${i}`}
                          placeholder="Город, область, страна или ФО"
                          value={r.from_city}
                          geoType={r.from_geo_type}
                          onChange={(label, geoType, geoId) =>
                            setRoute(i, { from_city: label, from_geo_type: geoType, from_geo_id: geoId })
                          }
                        />
                        <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
                          <input
                            type="checkbox"
                            checked={!!r.from_exact}
                            onChange={(e) => setRoute(i, { from_exact: e.target.checked })}
                          />
                          точно по загрузке
                        </label>
                      </div>
                      <div className="grid w-24 gap-1.5">
                        <Label htmlFor={`from-r-${i}`}>Радиус, км</Label>
                        <RadiusInput
                          id={`from-r-${i}`}
                          disabled={!fromIsCity || !r.from_city.trim()}
                          title={fromIsCity ? "Радиус поиска вокруг города" : "Радиус доступен только для города"}
                          value={r.from_radius}
                          onChange={(v) => setRoute(i, { from_radius: v })}
                        />
                      </div>

                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        className="mt-5 shrink-0"
                        title="Поменять «Откуда» и «Куда» местами"
                        aria-label="Поменять местами"
                        onClick={() => swapRoute(i)}
                      >
                        <ArrowLeftRight className="size-4" />
                      </Button>

                      <div className="grid min-w-44 flex-1 gap-1.5">
                        <Label htmlFor={`to-${i}`}>Куда</Label>
                        <GeoInput
                          id={`to-${i}`}
                          placeholder="Любое направление"
                          value={r.to_city}
                          geoType={r.to_geo_type}
                          onChange={(label, geoType, geoId) =>
                            setRoute(i, { to_city: label, to_geo_type: geoType, to_geo_id: geoId })
                          }
                        />
                        <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
                          <input
                            type="checkbox"
                            checked={!!r.to_exact}
                            disabled={!r.to_city.trim()}
                            onChange={(e) => setRoute(i, { to_exact: e.target.checked })}
                          />
                          точно по разгрузке
                        </label>
                      </div>
                      <div className="grid w-24 gap-1.5">
                        <Label htmlFor={`to-r-${i}`}>Радиус, км</Label>
                        <RadiusInput
                          id={`to-r-${i}`}
                          disabled={!toIsCity || !r.to_city.trim()}
                          title={toIsCity ? "Радиус вокруг города выгрузки" : "Радиус доступен только для города"}
                          value={r.to_radius}
                          onChange={(v) => setRoute(i, { to_radius: v })}
                        />
                      </div>

                      {profile.routes.length > 1 && (
                        <Button
                          type="button"
                          size="icon"
                          variant="ghost"
                          className="mt-5 shrink-0 text-muted-foreground hover:text-destructive"
                          aria-label={`Убрать направление ${i + 1}`}
                          onClick={() => patch({ routes: profile.routes.filter((_, j) => j !== i) })}
                        >
                          <X className="size-4" />
                        </Button>
                      )}
                    </div>
                  </div>
                )
              })}
              <div className="flex flex-wrap items-end justify-between gap-3">
                {profile.routes.length < 10 ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => patch({ routes: [...profile.routes, { ...NEW_ROUTE }] })}
                  >
                    <Plus className="size-4" />
                    Направление
                  </Button>
                ) : (
                  <span />
                )}
                <RangeField
                  id="rl"
                  label="Длина маршрута, км"
                  minVal={profile.route_length_min}
                  maxVal={profile.route_length_max}
                  placeholderMin="от"
                  placeholderMax="до"
                  onChangeMin={(v) => patch({ route_length_min: v ? Math.round(v) : null })}
                  onChangeMax={(v) => patch({ route_length_max: v ? Math.round(v) : null })}
                />
              </div>
            </fieldset>

            {/* 2. Основные параметры: дата, вес, объём, кузов, загрузка, груз */}
            <div className="grid gap-3 border-t pt-4 sm:grid-cols-2 lg:grid-cols-3">
              <div className="grid gap-1.5">
                <Label htmlFor="s-date-opt">Дата погрузки</Label>
                <select
                  id="s-date-opt"
                  className={SELECT_CLS}
                  value={profile.date_option}
                  onChange={(e) => patch({ date_option: e.target.value })}
                >
                  {ATI_DATE_OPTIONS.map(([v, l]) => (
                    <option key={v} value={v}>
                      {l}
                    </option>
                  ))}
                </select>
                {profile.date_option === "manual" && (
                  <div className="mt-1 grid grid-cols-2 gap-1.5">
                    <Input
                      aria-label="Дата погрузки с"
                      type="date"
                      value={profile.date_from}
                      onChange={(e) => patch({ date_from: e.target.value })}
                    />
                    <Input
                      aria-label="Дата погрузки по"
                      type="date"
                      value={profile.date_to}
                      onChange={(e) => patch({ date_to: e.target.value })}
                    />
                  </div>
                )}
              </div>

              <RangeField
                id="weight"
                label="Вес, т"
                step={0.1}
                minVal={profile.weight_min}
                maxVal={profile.capacity}
                onChangeMin={(v) => patch({ weight_min: v })}
                onChangeMax={(v) => patch({ capacity: v })}
              />

              <RangeField
                id="volume"
                label="Объём, м³"
                step={1}
                minVal={profile.volume_min}
                maxVal={profile.volume_max}
                onChangeMin={(v) => patch({ volume_min: v })}
                onChangeMax={(v) => patch({ volume_max: v })}
              />

              <div className="grid gap-1.5">
                <Label htmlFor="search-body">Тип кузова</Label>
                <MultiPicker
                  id="search-body"
                  placeholder="Любой кузов"
                  searchPlaceholder="Поиск кузова…"
                  items={CAR_ITEMS}
                  isSelected={(k) => maskHas(profile.body_mask, k)}
                  onToggle={(k) => patch({ body_mask: maskToggle(profile.body_mask, k) })}
                  onClear={() => patch({ body_mask: 0 })}
                  summaryLabels={bodyLabels}
                />
              </div>

              <div className="grid gap-1.5">
                <Label htmlFor="search-loading">Тип загрузки</Label>
                <MultiPicker
                  id="search-loading"
                  placeholder="Любая загрузка"
                  searchPlaceholder="Поиск загрузки…"
                  items={LOADING_ITEMS}
                  isSelected={(k) => maskHas(profile.loading_type, k)}
                  onToggle={(k) => patch({ loading_type: maskToggle(profile.loading_type, k) })}
                  onClear={() => patch({ loading_type: 0 })}
                  summaryLabels={loadingLabels}
                />
              </div>

              <div className="grid gap-1.5">
                <Label htmlFor="search-cargo">Наименование груза</Label>
                <MultiPicker
                  id="search-cargo"
                  placeholder="Все наименования"
                  searchPlaceholder="Поиск груза…"
                  items={CARGO_ITEMS}
                  isSelected={(k) => profile.cargo_types.includes(Number(k))}
                  onToggle={(k) => {
                    const id = Number(k)
                    patch({
                      cargo_types: profile.cargo_types.includes(id)
                        ? profile.cargo_types.filter((x) => x !== id)
                        : [...profile.cargo_types, id],
                    })
                  }}
                  onClear={() => patch({ cargo_types: [] })}
                  summaryLabels={cargoLabels}
                />
              </div>
            </div>

            {/* 3. Габариты и догруз */}
            <div className="flex flex-col gap-3 border-t pt-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-semibold">Габариты и догруз</span>
                <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={profile.with_dimensions}
                    onChange={(e) => patch({ with_dimensions: e.target.checked })}
                  />
                  Скрыть без габаритов
                </label>
              </div>
              <p className="text-xs text-muted-foreground">
                Габариты указаны примерно у каждого шестого груза на АТИ. Фильтр отсекает только их, остальные
                проходят. «Скрыть без габаритов» уберёт и грузы без размеров.
              </p>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
                <RangeField
                  id="len"
                  label="Длина, м"
                  step={0.1}
                  minVal={profile.length_min}
                  maxVal={profile.length_max}
                  onChangeMin={(v) => patch({ length_min: v })}
                  onChangeMax={(v) => patch({ length_max: v })}
                />
                <RangeField
                  id="wid"
                  label="Ширина, м"
                  step={0.1}
                  minVal={profile.width_min}
                  maxVal={profile.width_max}
                  onChangeMin={(v) => patch({ width_min: v })}
                  onChangeMax={(v) => patch({ width_max: v })}
                />
                <RangeField
                  id="hgt"
                  label="Высота, м"
                  step={0.1}
                  minVal={profile.height_min}
                  maxVal={profile.height}
                  onChangeMin={(v) => patch({ height_min: v })}
                  onChangeMax={(v) => patch({ height: v })}
                />
                <div className="grid gap-1.5">
                  <Label htmlFor="s-pallets">Палеты, до</Label>
                  <Input
                    id="s-pallets"
                    inputMode="numeric"
                    placeholder="шт"
                    value={profile.pallets ?? ""}
                    onChange={(e) => patch({ pallets: optInt(e.target.value) })}
                  />
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="s-dogruz">Догруз</Label>
                  <select
                    id="s-dogruz"
                    className={SELECT_CLS}
                    value={profile.dogruz}
                    onChange={(e) => patch({ dogruz: e.target.value as Profile["dogruz"] })}
                  >
                    {ATI_DOGRUZ_OPTIONS.map(([v, l]) => (
                      <option key={v} value={v}>
                        {l}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </div>

            {/* 4. Оплата и ставка */}
            <div className="flex flex-col gap-3 border-t pt-4">
              <span className="text-sm font-semibold">Оплата и ставка</span>
              <div className="flex flex-wrap gap-1.5">
                {(
                  [
                    ["pay_with_rate", "Со ставкой"],
                    ["pay_nds", "Б/н с НДС"],
                    ["pay_no_nds", "Б/н без НДС"],
                    ["pay_cash", "Наличными"],
                    ["pay_prepay", "С предоплатой"],
                    ["pay_without_rate", "Без ставки"],
                  ] as const
                ).map(([k, label]) => (
                  <TogglePill key={k} active={profile[k]} onClick={() => togglePayFlag(k)}>
                    {label}
                  </TogglePill>
                ))}
              </div>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div className="grid gap-1.5">
                  <Label htmlFor="s-rate-total">Ставка от, ₽</Label>
                  <Input
                    id="s-rate-total"
                    inputMode="numeric"
                    placeholder="например 80000"
                    disabled={profile.pay_without_rate}
                    value={profile.rate_total ?? ""}
                    onChange={(e) => {
                      const v = optInt(e.target.value)
                      patch({ rate_total: v, ...(v ? { pay_with_rate: true, pay_without_rate: false } : {}) })
                    }}
                  />
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="s-rate-km">Ставка от, ₽/км</Label>
                  <Input
                    id="s-rate-km"
                    inputMode="numeric"
                    placeholder="например 70"
                    disabled={profile.pay_without_rate}
                    value={profile.rate_per_km ?? ""}
                    onChange={(e) => {
                      const v = optInt(e.target.value)
                      patch({ rate_per_km: v, ...(v ? { pay_with_rate: true, pay_without_rate: false } : {}) })
                    }}
                  />
                </div>
              </div>
            </div>

            {/* 5. Доп. параметры, ADR, Торги */}
            <div className="flex flex-col gap-3 border-t pt-4">
              <span className="text-sm font-semibold">Доп. параметры, ADR и Торги</span>
              <div className="grid gap-3 sm:grid-cols-3">
                <div className="grid gap-1.5">
                  <Label htmlFor="s-koniki">С кониками</Label>
                  <select
                    id="s-koniki"
                    className={SELECT_CLS}
                    value={profile.koniki}
                    onChange={(e) => patch({ koniki: e.target.value as TriMode })}
                  >
                    <option value="any">Неважно</option>
                    <option value="include">Только с кониками</option>
                    <option value="exclude">Скрыть с кониками</option>
                  </select>
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="s-round">Кругорейсы</Label>
                  <select
                    id="s-round"
                    className={SELECT_CLS}
                    value={profile.round_trip}
                    onChange={(e) => patch({ round_trip: e.target.value as TriMode })}
                  >
                    <option value="any">Неважно</option>
                    <option value="include">Только кругорейсы</option>
                    <option value="exclude">Скрыть кругорейсы</option>
                  </select>
                </div>
                <div className="grid gap-1.5">
                  <Label htmlFor="s-adr">Опасные грузы (ADR)</Label>
                  <select
                    id="s-adr"
                    className={SELECT_CLS}
                    value={profile.adr_mode}
                    onChange={(e) =>
                      patch({
                        adr_mode: e.target.value as TriMode,
                        adr_classes: e.target.value === "include" ? profile.adr_classes : [],
                      })
                    }
                  >
                    <option value="any">Неважно</option>
                    <option value="include">Только с ADR</option>
                    <option value="exclude">Скрыть ADR</option>
                  </select>
                </div>
              </div>
              {profile.adr_mode === "include" && (
                <div className="flex flex-wrap items-center gap-1.5 rounded-lg bg-muted/40 p-2.5">
                  <span className="mr-1 text-xs font-medium text-muted-foreground">Классы ADR (пусто — любой):</span>
                  {ATI_ADR_CLASSES.map(([cls, label]) => {
                    const on = profile.adr_classes.includes(cls)
                    return (
                      <TogglePill
                        key={cls}
                        active={on}
                        title={label}
                        onClick={() =>
                          patch({
                            adr_classes: on
                              ? profile.adr_classes.filter((x) => x !== cls)
                              : [...profile.adr_classes, cls].sort((a, b) => a - b),
                          })
                        }
                      >
                        ADR {cls}
                      </TogglePill>
                    )
                  })}
                </div>
              )}
              <div className="flex flex-wrap gap-1.5">
                <TogglePill active={profile.hide_permanent} onClick={() => patch({ hide_permanent: !profile.hide_permanent })}>
                  Скрыть «постоянные»
                </TogglePill>
                <TogglePill active={profile.exclude_tenders} onClick={() => patch({ exclude_tenders: !profile.exclude_tenders })}>
                  Скрыть тендеры
                </TogglePill>
                <TogglePill active={profile.hide_team_driving} onClick={() => patch({ hide_team_driving: !profile.hide_team_driving })}>
                  Скрыть с экипажем (2 водителя)
                </TogglePill>
                <TogglePill active={profile.with_auction} onClick={() => patch({ with_auction: !profile.with_auction })}>
                  Только с Торгами (аукцион)
                </TogglePill>
              </div>
            </div>

            {/* 6. Поиск по фирмам, время и сортировка */}
            <div className="grid gap-3 border-t pt-4 sm:grid-cols-2 lg:grid-cols-3">
              <div className="grid gap-1.5">
                <Label htmlFor="s-firm-rating">Балл участника АТИ</Label>
                <select
                  id="s-firm-rating"
                  className={SELECT_CLS}
                  value={profile.firm_rating}
                  onChange={(e) => patch({ firm_rating: Number(e.target.value) })}
                >
                  {ATI_FIRM_RATINGS.map(([v, l]) => (
                    <option key={v} value={v}>
                      {l}
                    </option>
                  ))}
                </select>
              </div>
              <div className="grid gap-1.5">
                <Label htmlFor="s-firm-id">Код АТИ фирмы</Label>
                <Input
                  id="s-firm-id"
                  inputMode="numeric"
                  placeholder="например 1094067"
                  value={profile.firm_ati_id ?? ""}
                  onChange={(e) => patch({ firm_ati_id: optInt(e.target.value) })}
                />
              </div>
              <div className="flex items-end pb-2">
                <label className="inline-flex cursor-pointer items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={profile.without_claims}
                    onChange={(e) => patch({ without_claims: e.target.checked })}
                  />
                  Без активных претензий
                </label>
              </div>
              {settings && (
                <>
                  <div className="grid gap-1.5">
                    <Label htmlFor="s-change-date">Добавлены / обновлены</Label>
                    <select
                      id="s-change-date"
                      className={SELECT_CLS}
                      value={profile.change_date}
                      onChange={(e) => patch({ change_date: Number(e.target.value) })}
                    >
                      {ATI_CHANGE_DATE_OPTIONS.map(([v, l]) => (
                        <option key={v} value={v}>
                          {l}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="grid gap-1.5">
                    <Label htmlFor="s-sorting">Сортировка на АТИ</Label>
                    <select
                      id="s-sorting"
                      className={SELECT_CLS}
                      value={profile.sorting_type}
                      onChange={(e) => patch({ sorting_type: Number(e.target.value) })}
                    >
                      {ATI_SORTING_OPTIONS.map(([v, l]) => (
                        <option key={v} value={v}>
                          {l}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="grid gap-1.5">
                    <Label htmlFor="search-mode">При открытии «Грузов»</Label>
                    <select
                      id="search-mode"
                      className={SELECT_CLS}
                      value={profile.default_mode}
                      onChange={(e) => patch({ default_mode: e.target.value as "general" | "trucks" })}
                    >
                      <option value="general">Общий поиск</option>
                      <option value="trucks">Под мои машины</option>
                    </select>
                  </div>
                </>
              )}
            </div>

            {/* Нижние кнопки */}
            <div className="flex flex-wrap items-center gap-2 border-t pt-3">
              {settings ? (
                <Button type="button" onClick={save} disabled={busy}>
                  Сохранить фильтры
                </Button>
              ) : (
                <Button type="submit" disabled={busy}>
                  {busy ? <Loader2 className="animate-spin" /> : <RefreshCw />}
                  {busy ? "Ищем грузы…" : "Найти грузы"}
                </Button>
              )}
              <Button type="button" variant="outline" onClick={resetFilters} disabled={busy}>
                <RotateCcw className="size-4" />
                Сбросить фильтры
              </Button>
              {!settings && (
                <Button type="button" variant="ghost" className="ml-auto" onClick={() => setExpanded(false)}>
                  Свернуть
                </Button>
              )}
            </div>
          </div>

          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
        </form>
      </section>
      {!settings && pagerTarget && total !== null && createPortal(
        <div className={LIST_HEAD}>
          <span>стр. {page}{pages ? ` из ${pages}` : ""}</span>
          {pager}
        </div>,
        pagerTarget,
      )}
      {!settings && (
        <div ref={listTop} className={LIST_HEAD}>
          {total === null ? (
            <span>Задайте критерии и нажмите «Обновить грузы».</span>
          ) : (
            <>
              <span className="whitespace-nowrap" title={updated && `Обновлено ${new Date(updated).toLocaleString("ru-RU")}`}>
                {ranked !== undefined
                  ? `Топ-${ranked.toLocaleString("ru-RU")} из ${total.toLocaleString("ru-RU")} · стр. ${page}${pages ? ` из ${pages}` : ""}`
                  : `Найдено ${total.toLocaleString("ru-RU")} · стр. ${page}`}
                {updated && ` · ${new Date(updated).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}`}
              </span>
{!pagerTarget && pager}
            </>
          )}
        </div>
      )}
    </>
  )
}

function clampRadius(s: string): number {
  const n = Math.round(Number(s.replace(",", ".")))
  return Number.isFinite(n) && n > 0 ? Math.max(10, Math.min(999, n)) : 150
}

function RadiusInput({
  id,
  value,
  disabled,
  title,
  onChange,
}: {
  id: string
  value: number
  disabled?: boolean
  title?: string
  onChange: (v: number) => void
}) {
  const [text, setText] = useState(String(value))
  useEffect(() => setText(String(value)), [value])
  const commit = () => {
    const v = clampRadius(text)
    setText(String(v))
    if (v !== value) onChange(v)
  }
  return (
    <Input
      id={id}
      type="number"
      min={10}
      max={999}
      disabled={disabled}
      title={title}
      value={text}
      onChange={(e) => {
        setText(e.target.value)
        const n = Number(e.target.value)
        if (Number.isInteger(n) && n >= 10 && n <= 999 && n !== value) onChange(n)
      }}
      onBlur={commit}
      onKeyDown={(e) => e.key === "Enter" && commit()}
    />
  )
}

function NumInput({
  id,
  value,
  step,
  placeholder,
  ariaLabel,
  onChange,
}: {
  id?: string
  value: number | null
  step?: number
  placeholder?: string
  ariaLabel?: string
  onChange: (v: number | null) => void
}) {
  const [text, setText] = useState(value === null ? "" : String(value))
  useEffect(() => {
    const parsed = optNum(text)
    if (parsed !== value) setText(value === null ? "" : String(value))
  }, [value])
  return (
    <Input
      id={id}
      type="number"
      min={0}
      step={step}
      placeholder={placeholder}
      aria-label={ariaLabel}
      value={text}
      onChange={(e) => {
        const s = e.target.value
        setText(s)
        onChange(optNum(s))
      }}
      onBlur={() => setText(value === null ? "" : String(value))}
    />
  )
}

function RangeField({
  id,
  label,
  minVal,
  maxVal,
  step,
  placeholderMin = "от",
  placeholderMax = "до",
  onChangeMin,
  onChangeMax,
}: {
  id: string
  label: string
  minVal: number | null
  maxVal: number | null
  step?: number
  placeholderMin?: string
  placeholderMax?: string
  onChangeMin: (v: number | null) => void
  onChangeMax: (v: number | null) => void
}) {
  return (
    <div className="grid gap-1.5">
      <Label htmlFor={`${id}-min`}>{label}</Label>
      <div className="grid grid-cols-2 gap-1.5">
        <NumInput
          id={`${id}-min`}
          step={step}
          placeholder={placeholderMin}
          ariaLabel={`${label} от`}
          value={minVal}
          onChange={onChangeMin}
        />
        <NumInput
          id={`${id}-max`}
          step={step}
          placeholder={placeholderMax}
          ariaLabel={`${label} до`}
          value={maxVal}
          onChange={onChangeMax}
        />
      </div>
    </div>
  )
}

function TogglePill({
  active,
  onClick,
  title,
  children,
}: {
  active: boolean
  onClick: () => void
  title?: string
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      title={title}
      aria-pressed={active}
      onClick={onClick}
      className={cn(
        "rounded-full border px-3 py-1 text-xs transition-colors",
        active
          ? "border-primary bg-primary text-primary-foreground"
          : "bg-background text-muted-foreground hover:bg-muted hover:text-foreground"
      )}
    >
      {children}
    </button>
  )
}

export const TOOLBAR = "rounded-xl border bg-card p-4"
export const LIST_HEAD = "flex min-h-8 flex-wrap items-center gap-2 text-sm text-muted-foreground"
