import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type TifluxRequestorHit } from '@/api/client'
import { Input } from '@/components/ui/input'
import { cn } from '@/lib/cn'

export type RecipientEmailValue = {
  email: string
  recipientName: string | null
  recipientTifluxId: number | null
}

type Props = {
  clientId: number | null
  canEdit: boolean
  email: string
  recipientName: string
  recipientTifluxId: number | null
  invalid?: boolean
  onChange: (next: RecipientEmailValue) => void
}

function sameEmail(left: string, right: string): boolean {
  return left.trim().toLowerCase() === right.trim().toLowerCase()
}

function withEmail(hit: TifluxRequestorHit): hit is TifluxRequestorHit & { email: string } {
  return Boolean(hit.email?.trim())
}

export function QuoteRecipientEmailField({
  clientId,
  canEdit,
  email,
  recipientName,
  recipientTifluxId,
  invalid,
  onChange,
}: Props) {
  const rootRef = useRef<HTMLDivElement>(null)
  const [open, setOpen] = useState(false)
  const [debounced, setDebounced] = useState(email)
  const [active, setActive] = useState(0)

  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(email), 300)
    return () => window.clearTimeout(timer)
  }, [email])

  const term = debounced.trim()
  const search = useQuery({
    queryKey: ['tiflux-requestors', 'para', clientId, term],
    queryFn: () => api.searchTifluxRequestors(clientId ?? 0, term),
    enabled: open && canEdit && (clientId ?? 0) > 0 && term.length >= 3,
    retry: false,
  })

  const hits = (search.data?.contacts ?? []).filter(withEmail)
  const showList = open && canEdit && term.length >= 3

  useEffect(() => {
    setActive(0)
  }, [term, hits.length])

  useEffect(() => {
    function onDoc(event: MouseEvent) {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [])

  function editEmail(next: string) {
    const keep = Boolean(recipientName.trim()) && sameEmail(next, email)
    onChange({
      email: next,
      recipientName: keep ? recipientName : null,
      recipientTifluxId: keep ? recipientTifluxId : null,
    })
    setOpen(true)
  }

  function selectHit(hit: TifluxRequestorHit & { email: string }) {
    const id = hit.id != null && hit.id >= 1 ? hit.id : null
    onChange({
      email: hit.email.trim(),
      recipientName: hit.name?.trim() || null,
      recipientTifluxId: id,
    })
    setOpen(false)
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Escape') {
      setOpen(false)
      return
    }
    if (!showList || hits.length === 0) return
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      setActive((current) => (current + 1) % hits.length)
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      setActive((current) => (current - 1 + hits.length) % hits.length)
    } else if (event.key === 'Enter') {
      event.preventDefault()
      const hit = hits[active]
      if (hit) selectHit(hit)
    }
  }

  const registered = recipientName.trim()
  const searchError = search.isError ? 'Não foi possível consultar o TiFlux.' : null

  return (
    <div ref={rootRef} className="relative space-y-1">
      <Input
        id="review-client-email"
        type="email"
        role="combobox"
        aria-expanded={showList}
        aria-controls="review-client-email-list"
        aria-autocomplete="list"
        value={email}
        disabled={!canEdit}
        placeholder="Puxado do contato TiFlux…"
        aria-invalid={invalid ? true : undefined}
        autoComplete="off"
        onFocus={() => setOpen(true)}
        onChange={(event) => editEmail(event.target.value)}
        onKeyDown={onKeyDown}
      />
      {showList ? (
        <ul
          id="review-client-email-list"
          role="listbox"
          className="absolute z-50 mt-1 max-h-64 w-full overflow-y-auto rounded-md border border-aurora-border bg-popover py-1 text-sm shadow-md"
        >
          {search.isFetching ? (
            <li className="px-3 py-2 text-xs text-muted-foreground">Buscando contatos TiFlux…</li>
          ) : searchError ? (
            <li className="px-3 py-2 text-xs text-muted-foreground">{searchError}</li>
          ) : hits.length === 0 ? (
            <li className="px-3 py-2 text-xs text-muted-foreground">
              Nenhum contato encontrado no TiFlux
            </li>
          ) : (
            hits.map((hit, index) => (
              <li key={`${hit.scope}-${hit.id ?? ''}-${hit.email}-${index}`}>
                <button
                  type="button"
                  role="option"
                  aria-selected={index === active}
                  className={cn(
                    'flex w-full flex-col items-start gap-0.5 px-3 py-2 text-left text-sm hover:bg-accent',
                    index === active && 'bg-aurora-accent-muted',
                  )}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => selectHit(hit)}
                >
                  <span className="font-medium">{hit.name || '(sem nome)'}</span>
                  <span className="text-xs text-muted-foreground">{hit.email}</span>
                  <span className="text-[11px] text-muted-foreground">
                    {hit.scope === 'company' ? 'Do cliente' : 'Outro cliente'}
                  </span>
                </button>
              </li>
            ))
          )}
        </ul>
      ) : null}
      {registered ? (
        <p className="text-[11px] text-muted-foreground">Cadastrado no TiFlux: {registered}</p>
      ) : email.trim() ? (
        <p className="text-[11px] text-muted-foreground">
          Não cadastrado no TiFlux; a mensagem usará o e-mail
        </p>
      ) : null}
    </div>
  )
}
