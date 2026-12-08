import { useMemo, useState } from "react"
import { Check, ChevronDown, Search, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { cn } from "@/lib/utils"

export type PickerItem = { key: string; label: string; group?: boolean }

export function MultiPicker({
  id,
  placeholder,
  searchPlaceholder = "Найти…",
  items,
  isSelected,
  onToggle,
  onClear,
  summaryLabels,
}: {
  id?: string
  placeholder: string
  searchPlaceholder?: string
  items: PickerItem[]
  isSelected: (key: string) => boolean
  onToggle: (key: string) => void
  onClear: () => void
  summaryLabels: string[]
}) {
  const [open, setOpen] = useState(false)
  const [q, setQ] = useState("")

  const filtered = useMemo(() => {
    const s = q.trim().toLowerCase()
    if (!s) return items
    return items.filter((x) => x.label.toLowerCase().includes(s))
  }, [items, q])

  const summary =
    summaryLabels.length === 0
      ? placeholder
      : summaryLabels.length <= 2
        ? summaryLabels.join(", ")
        : `${summaryLabels[0]} + ещё ${summaryLabels.length - 1}`

  return (
    <Popover open={open} onOpenChange={(o) => { setOpen(o); if (!o) setQ("") }}>
      <PopoverTrigger asChild>
        <button
          id={id}
          type="button"
          title={summaryLabels.length ? summaryLabels.join(", ") : placeholder}
          className={cn(
            "flex h-9 w-full items-center justify-between gap-2 rounded-md border bg-background px-3 text-left text-sm transition-colors hover:bg-muted/40",
            summaryLabels.length === 0 && "text-muted-foreground"
          )}
        >
          <span className="min-w-0 flex-1 truncate">{summary}</span>
          {summaryLabels.length > 0 ? (
            <span className="shrink-0 rounded-full bg-primary/10 px-1.5 py-0.5 text-[11px] font-medium text-primary">
              {summaryLabels.length}
            </span>
          ) : (
            <ChevronDown className="size-4 shrink-0 text-muted-foreground" />
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-80 p-2">
        <div className="flex items-center gap-1.5">
          <div className="relative flex-1">
            <Search className="pointer-events-none absolute left-2.5 top-2.5 size-3.5 text-muted-foreground" />
            <Input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder={searchPlaceholder}
              className="h-8 pl-8 text-xs"
            />
          </div>
          {summaryLabels.length > 0 && (
            <Button type="button" size="sm" variant="ghost" className="h-8 px-2 text-xs" onClick={onClear}>
              <X className="size-3.5" />
              Сброс
            </Button>
          )}
        </div>
        <div className="mt-1 max-h-64 overflow-y-auto pr-0.5">
          {filtered.length === 0 ? (
            <div className="py-4 text-center text-xs text-muted-foreground">Ничего не найдено</div>
          ) : (
            filtered.map((item) => {
              const checked = isSelected(item.key)
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => onToggle(item.key)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm transition-colors hover:bg-muted",
                    checked && "bg-accent/60",
                    item.group && "font-medium"
                  )}
                >
                  <span
                    className={cn(
                      "grid size-4 shrink-0 place-items-center rounded border",
                      checked ? "border-primary bg-primary text-primary-foreground" : "border-input bg-background"
                    )}
                  >
                    {checked && <Check className="size-3" />}
                  </span>
                  <span className="min-w-0 flex-1 truncate">{item.label}</span>
                  {item.group && (
                    <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] font-normal text-muted-foreground">
                      группа
                    </span>
                  )}
                </button>
              )
            })
          )}
        </div>
      </PopoverContent>
    </Popover>
  )
}
