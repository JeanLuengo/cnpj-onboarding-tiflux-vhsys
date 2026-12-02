import { motion, useSpring, useTransform } from 'framer-motion'
import { useEffect } from 'react'
import type { LucideIcon } from 'lucide-react'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Sparkline } from '@/components/data/Sparkline'
import { cn } from '@/lib/cn'

type Props = {
  title: string
  value: number
  suffix?: string
  icon: LucideIcon
  trend?: { v: number }[]
  className?: string
}

function AnimatedNumber({ value }: { value: number }) {
  const spring = useSpring(0, { stiffness: 100, damping: 20 })
  const display = useTransform(spring, (v) => Math.round(v).toLocaleString('pt-BR'))

  useEffect(() => {
    spring.set(value)
  }, [spring, value])

  return <motion.span>{display}</motion.span>
}

export function KpiCard({ title, value, suffix, icon: Icon, trend, className }: Props) {
  const sparkData = trend || Array.from({ length: 7 }, (_, i) => ({ v: Math.max(0, value - 3 + i) }))

  return (
    <Card className={cn('overflow-hidden', className)}>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm font-medium text-muted-foreground">{title}</CardTitle>
        <div className="rounded-lg bg-primary/10 p-2">
          <Icon className="h-4 w-4 text-primary" />
        </div>
      </CardHeader>
      <CardContent>
        <div className="text-2xl font-bold tabular-nums">
          <AnimatedNumber value={value} />
          {suffix && <span className="ml-1 text-sm font-normal text-muted-foreground">{suffix}</span>}
        </div>
        <Sparkline data={sparkData} className="mt-3" />
      </CardContent>
    </Card>
  )
}
