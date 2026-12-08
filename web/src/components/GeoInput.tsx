import { useEffect, useRef, useState } from "react"
import { X } from "lucide-react"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api"
import { cn } from "@/lib/utils"

export type GeoOption = { label: string; type: number; id: string | number | null; kind: string }

export function GeoInput({
  id,
  value,
  geoType,
  placeholder,
  required,
  onChange,
}: {
  id: string
  value: string
  geoType?: number | null
  placeholder?: string
  required?: boolean
  onChange: (label: string, geoType: number | null, geoId: string | number | null) => void
}) {
  const [hints, setHints] = useState<GeoOption[]>([])
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(-1)
  const wrapRef = useRef<HTMLDivElement>(null)
  const pickedRef = useRef("")

  useEffect(() => {
    const q = value.trim()
    if (q.length < 2 || q === pickedRef.current) {
      setHints([])
      return
    }
    const t = setTimeout(() => {
      api<GeoOption[]>(`/geo?q=${encodeURIComponent(q)}`)
        .then((res) => {
          setHints(res)
          setActive(-1)
        })
        .catch(() => {})
    }, 250)
    return () => clearTimeout(t)
  }, [value])

  useEffect(() => {
    const onDoc = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener("mousedown", onDoc)
    return () => document.removeEventListener("mousedown", onDoc)
  }, [])

  const pick = (opt: GeoOption) => {
    pickedRef.current = opt.label
    onChange(opt.label, opt.type, opt.id)
    setOpen(false)
    setHints([])
  }

  const kindTag = geoType === 1 ? "область" : geoType === 0 ? "страна" : geoType === 5 ? "округ" : null

  return (
    <div ref={wrapRef} className="relative">
      <div className="relative flex items-center">
        <Input
          id={id}
          autoComplete="off"
          required={required}
          placeholder={placeholder}
          value={value}
          className={cn(value ? "pr-7" : "")}
          onFocus={() => setOpen(true)}
          onChange={(e) => {
            pickedRef.current = ""
            onChange(e.target.value, null, null)
            setOpen(true)
          }}
          onKeyDown={(e) => {
            if (!open || !hints.length) return
            if (e.key === "ArrowDown") {
              e.preventDefault()
              setActive((i) => (i + 1) % hints.length)
            } else if (e.key === "ArrowUp") {
              e.preventDefault()
              setActive((i) => (i <= 0 ? hints.length - 1 : i - 1))
            } else if (e.key === "Enter" && active >= 0) {
              e.preventDefault()
              pick(hints[active])
            } else if (e.key === "Escape") {
              setOpen(false)
            }
          }}
        />
        {value && (
          <button
            type="button"
            tabIndex={-1}
            aria-label="Очистить"
            onClick={() => {
              pickedRef.current = ""
              onChange("", null, null)
              setHints([])
            }}
            className="absolute right-2 rounded p-0.5 text-muted-foreground hover:text-foreground"
          >
            <X className="size-3.5" />
          </button>
        )}
      </div>
      {kindTag && (
        <span className="pointer-events-none mt-0.5 block text-[11px] text-muted-foreground">
          Тип: {kindTag}
        </span>
      )}
      {open && hints.length > 0 && (
        <div
          role="listbox"
          className="absolute left-0 right-0 top-full z-50 mt-1 max-h-64 overflow-y-auto rounded-lg border bg-popover p-1 text-sm shadow-md"
        >
          {hints.map((h, i) => (
            <button
              key={`${h.type}-${h.id ?? h.label}-${i}`}
              type="button"
              role="option"
              aria-selected={i === active}
              onMouseDown={(e) => {
                e.preventDefault()
                pick(h)
              }}
              className={cn(
                "flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-left transition-colors",
                i === active ? "bg-accent text-accent-foreground" : "hover:bg-muted"
              )}
            >
              <span className="min-w-0 truncate">{h.label}</span>
              <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                {h.kind}
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
