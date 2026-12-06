import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import { closeFindBar, openFindBar } from '@/store/find-in-page'

import { FindBar } from './find-bar'

const search = vi.fn()
const jump = vi.fn()

vi.mock('@/api/sessions', () => ({
  searchSessionTranscript: (...args: unknown[]) => search(...args)
}))

vi.mock('@/lib/transcript-jump', () => ({
  jumpToTranscriptRow: (...args: unknown[]) => jump(...args),
  registerTranscriptReveal: () => () => undefined
}))

function renderBar() {
  return render(
    <I18nProvider configClient={null} initialLocale="en">
      <MemoryRouter initialEntries={['/sess-1']}>
        <FindBar />
      </MemoryRouter>
    </I18nProvider>
  )
}

describe('FindBar server search', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    search.mockReset()
    jump.mockReset()
    search.mockResolvedValue({
      results: [
        { row_id: 4, role: 'user', snippet: 'first hit', timestamp: 1 },
        { row_id: 9, role: 'assistant', snippet: 'second hit', timestamp: 2 }
      ],
      total: 2,
      has_more: false
    })
    closeFindBar()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  it('debounces a session search, toggles tools, and steps hits by row id', async () => {
    renderBar()
    await act(async () => {
      openFindBar()
    })
    const input = document.querySelector('input')
    expect(input).toBeTruthy()
    fireEvent.change(input!, { target: { value: 'beacon' } })
    await vi.advanceTimersByTimeAsync(250)
    await waitFor(() => expect(search).toHaveBeenCalled())
    expect(search.mock.calls[0][0]).toBe('sess-1')
    expect(search.mock.calls[0][1]).toBe('beacon')
    expect(search.mock.calls[0][2].includeTools).toBe(false)
    expect(jump).toHaveBeenCalledWith(4, expect.any(AbortSignal))
    expect(document.body.textContent).toContain('1 / 2')

    fireEvent.click(document.querySelector('[aria-label="Tools"]')!)
    await vi.advanceTimersByTimeAsync(250)
    await waitFor(() => expect(search.mock.calls.some(call => call[2].includeTools === true)).toBe(true))

    fireEvent.click(document.querySelector('[aria-label="Next match"]')!)
    expect(jump).toHaveBeenCalledWith(9, expect.any(AbortSignal))
    expect(document.body.textContent).toContain('2 / 2')
  })

  it('aborts an in-flight search when the bar closes and never jumps the late result', async () => {
    let signal: AbortSignal | undefined
    let resolveSearch: (value: unknown) => void = () => undefined
    search.mockImplementation((_id: string, _query: string, options: { signal?: AbortSignal }) => {
      signal = options.signal

      return new Promise(resolve => {
        resolveSearch = resolve
      })
    })
    renderBar()
    await act(async () => {
      openFindBar()
    })
    fireEvent.change(document.querySelector('input')!, { target: { value: 'beacon' } })
    await vi.advanceTimersByTimeAsync(250)
    await waitFor(() => expect(search).toHaveBeenCalled())
    await act(async () => {
      closeFindBar()
    })
    expect(signal?.aborted).toBe(true)
    await act(async () => {
      resolveSearch({
        results: [{ row_id: 4, role: 'user', snippet: 'late', timestamp: 1 }],
        total: 1,
        has_more: false
      })
    })
    expect(jump).not.toHaveBeenCalled()
  })

  it('shows the full total when the page is shorter and stays inside a 344px screen', async () => {
    search.mockResolvedValue({
      results: [{ row_id: 4, role: 'user', snippet: 'a very long snippet that must not push the bar off a narrow screen', timestamp: 1 }],
      total: 80,
      has_more: true
    })
    renderBar()
    await act(async () => {
      openFindBar()
    })
    fireEvent.change(document.querySelector('input')!, { target: { value: 'beacon' } })
    await vi.advanceTimersByTimeAsync(250)
    await waitFor(() => expect(document.body.textContent).toContain('1 / 80'))
    const bar = document.querySelector('[role="search"]')
    expect(bar?.className).toContain('max-w-[calc(100vw-1.5rem)]')
    expect(document.querySelector('[aria-label="Tools"]')?.className).toContain('min-h-8')
  })
})
