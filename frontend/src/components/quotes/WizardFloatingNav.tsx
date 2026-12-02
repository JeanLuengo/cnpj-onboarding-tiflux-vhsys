import { useLayoutEffect, useRef, useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'

type Props = {
  step: number
  labels: readonly string[]
  onPrev: () => void
  onNext: () => void
}

type Edges = { left: number; right: number; width: number }

const circle =
  'inline-flex h-12 w-12 items-center justify-center rounded-full shadow-lg backdrop-blur transition-transform group-hover:scale-105'

export function WizardFloatingNav({ step, labels, onPrev, onNext }: Props) {
  const anchorRef = useRef<HTMLDivElement>(null)
  const [edges, setEdges] = useState<Edges | null>(null)
  const prevName = step > 1 ? labels[step - 2] : undefined
  const nextName = step < labels.length ? labels[step] : undefined

  useLayoutEffect(() => {
    const anchor = anchorRef.current
    if (!anchor) return
    const measure = () => {
      const rect = anchor.getBoundingClientRect()
      setEdges({ left: rect.left, right: rect.right, width: window.innerWidth })
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(anchor)
    const column = anchor.parentElement
    const shell = column?.parentElement
    if (column) observer.observe(column)
    if (shell) observer.observe(shell)
    window.addEventListener('resize', measure)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', measure)
    }
  }, [])

  const prevOutside = edges != null && edges.left >= 96
  const nextOutside = edges != null && edges.width - edges.right >= 96

  return (
    <>
      <div ref={anchorRef} className="pointer-events-none absolute inset-x-0 top-0 h-px" aria-hidden />
      {edges != null && prevName != null ? (
        <div
          className="fixed top-1/2 z-40"
          style={{
            left: prevOutside ? edges.left : edges.left + 8,
            transform: prevOutside
              ? 'translate(calc(-100% - 0.75rem), -50%)'
              : 'translate(0, -50%)',
          }}
        >
          <button
            type="button"
            className="group pointer-events-auto flex flex-col items-center gap-1.5"
            title={`Voltar para ${prevName}`}
            aria-label={`Voltar para ${prevName}`}
            onClick={onPrev}
          >
            <span className={`${circle} border border-aurora-border bg-aurora-surface/80 text-aurora-fg`}>
              <ChevronLeft className="h-5 w-5" />
            </span>
            <span className="whitespace-nowrap text-[11px] text-muted-foreground">Voltar etapa</span>
          </button>
        </div>
      ) : null}
      {edges != null && nextName != null ? (
        <div
          className="fixed top-1/2 z-40"
          style={{
            left: nextOutside ? edges.right : edges.right - 8,
            transform: nextOutside ? 'translate(0.75rem, -50%)' : 'translate(-100%, -50%)',
          }}
        >
          <button
            type="button"
            className="group pointer-events-auto flex flex-col items-center gap-1.5"
            title={`Avançar para ${nextName}`}
            aria-label={`Avançar para ${nextName}`}
            onClick={onNext}
          >
            <span className={`${circle} bg-aurora-accent text-white`}>
              <ChevronRight className="h-5 w-5" />
            </span>
            <span className="whitespace-nowrap text-[11px] text-muted-foreground">Avançar etapa</span>
          </button>
        </div>
      ) : null}
    </>
  )
}
