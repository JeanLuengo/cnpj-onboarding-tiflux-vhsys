import type { LucideIcon } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'

type StatTileProps = {
  label: string
  value?: number | null
  icon: LucideIcon
  loading?: boolean
  pending?: boolean
}

export function StatTile({ label, value, icon: Icon, loading, pending }: StatTileProps) {
  const display = value == null ? '—' : value.toLocaleString('pt-BR')

  return (
    <div className="rounded-xl border border-border bg-card p-4 shadow-sm">
      <div className="flex items-center gap-2 text-muted-foreground">
        <Icon className="h-4 w-4" />
        <span className="text-xs font-medium">{label}</span>
      </div>
      <div className="mt-2 text-2xl font-semibold tabular-nums">
        {loading ? <Skeleton className="h-8 w-16" /> : display}
        {pending && !loading && value == null && (
          <span className="ml-1 text-sm font-normal text-muted-foreground">…</span>
        )}
      </div>
    </div>
  )
}
