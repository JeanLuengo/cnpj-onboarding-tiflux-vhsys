import { Line, LineChart, ResponsiveContainer } from 'recharts'
import { cn } from '@/lib/cn'

type Props = {
  data: { v: number }[]
  className?: string
  color?: string
}

export function Sparkline({ data, className, color = 'var(--primary)' }: Props) {
  return (
    <div className={cn('h-10 w-full', className)}>
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data}>
          <Line type="monotone" dataKey="v" stroke={color} strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}
