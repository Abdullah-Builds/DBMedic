// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App.jsx'
import { api } from './api'

vi.mock('./api', () => ({
  api: {
    health: vi.fn(),
    logs: vi.fn().mockResolvedValue({ events: [] }),
    events: vi.fn().mockResolvedValue({ events: [] }),
    incidents: vi.fn().mockResolvedValue({ incidents: [] }),
  },
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

beforeEach(() => {
  Object.defineProperty(Element.prototype, 'scrollIntoView', {
    configurable: true,
    value: vi.fn(),
  })
})

describe('application shell', () => {
  it('renders navigation and retries after an unavailable backend', async () => {
    let available = false
    api.health.mockImplementation(() => available
      ? Promise.resolve({ status: 'healthy' })
      : Promise.reject(new Error('offline')))

    render(<App />)

    expect(screen.getByRole('button', { name: 'Incidents' }).tabIndex).toBe(0)
    expect(screen.getByRole('button', { name: 'Benchmarks' }).tabIndex).toBe(0)
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('Unable to confirm API and Elasticsearch availability')

    available = true
    fireEvent.click(screen.getByRole('button', { name: 'Retry connection' }))

    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
    expect(screen.getByText('API + Elasticsearch healthy')).not.toBeNull()
  })

  it('opens Incidents and Benchmarks from the keyboard reachable navigation', async () => {
    api.health.mockResolvedValue({ status: 'healthy' })

    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: 'Incidents' }))
    expect(screen.getByRole('heading', { level: 1, name: 'Incidents' })).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Benchmarks' }))
    expect(screen.getByRole('heading', { name: 'Benchmarks' })).not.toBeNull()
  })
})
