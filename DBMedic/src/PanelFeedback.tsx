import type { ReactNode } from 'react'

export type PanelStatus = 'loading' | 'ready' | 'failed'

export function PanelFeedback({ status, empty, children, unavailable = "Unable to load this source." }: {
  status: PanelStatus
  empty: boolean
  unavailable?: string
  children: ReactNode
}) {
  if (status === 'failed') return <p className="empty-state" role="status">{unavailable}</p>
  if (status === 'ready' && empty) return <p className="empty-state">{children}</p>
  return null
}
