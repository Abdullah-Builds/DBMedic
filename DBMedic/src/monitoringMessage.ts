import type { MonitoringEvent } from './api'

export function monitoringMessage(event: MonitoringEvent) {
  return event.message ?? (event.postgresql ? JSON.stringify(event.postgresql) : undefined)
}
