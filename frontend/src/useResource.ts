import { useEffect, useState } from 'react'

type Loader<T> = (signal: AbortSignal) => Promise<T>

type Resource<T> =
  | { status: 'loading' }
  | { status: 'ready'; data: T }
  | { status: 'failed' }

export function useResource<T>(load: Loader<T>, refresh: number, poll: number): Resource<T> {
  const [result, setResult] = useState<{
    load: Loader<T>
    refresh: number
    resource: Resource<T>
  }>()

  useEffect(() => {
    const controller = new AbortController()

    load(controller.signal).then(
      data => {
        if (!controller.signal.aborted) {
          setResult({ load, refresh, resource: { status: 'ready', data } })
        }
      },
      () => {
        if (!controller.signal.aborted) {
          setResult({ load, refresh, resource: { status: 'failed' } })
        }
      },
    )

    return () => controller.abort()
  }, [load, refresh, poll])

  // A different dataset or an explicit retry must not display an older result.
  if (result?.load !== load || result.refresh !== refresh) return { status: 'loading' }
  return result.resource
}
