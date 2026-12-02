const EVENT_PADDING_MS = 5 * 60 * 1000

export function logEventWindow(timestamp: string | null | undefined) {
  const time = Date.parse(timestamp ?? '')
  if (!Number.isFinite(time)) return undefined
  return {
    start: new Date(time - EVENT_PADDING_MS).toISOString(),
    end: new Date(time + EVENT_PADDING_MS).toISOString(),
  }
}
