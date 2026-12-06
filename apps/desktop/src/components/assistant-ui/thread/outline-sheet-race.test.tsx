import { act, cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'

import { OutlineSheet } from './outline-sheet'

const api = vi.fn()

vi.mock('@/api/client', () => ({
  capabilityScoped: (scope: object) => scope,
  hermesApi: (...args: unknown[]) => api(...args),
  sessionReadOwnerPin: () => ({})
}))

vi.mock('@/lib/transcript-jump', () => ({
  jumpToTranscriptRow: vi.fn()
}))

function page(preview: string, rowId: number) {
  return {
    entries: [{ preview, row_id: rowId, timestamp: 1_700_000_000 }],
    pagination: { has_more: false, next_cursor: null }
  }
}

describe('OutlineSheet session switch', () => {
  afterEach(() => {
    cleanup()
    api.mockReset()
  })

  it('ignores a slow page from the session that was just left', async () => {
    const pending = new Map<string, (value: unknown) => void>()
    api.mockImplementation((request: { path: string }) => new Promise(resolve => {
      pending.set(request.path.includes('sess-a') ? 'a' : 'b', resolve)
    }))

    const view = render(
      <I18nProvider configClient={null} initialLocale="en">
        <OutlineSheet open scope="default" sessionId="sess-a" />
      </I18nProvider>
    )

    await waitFor(() => expect(pending.has('a')).toBe(true))
    view.rerender(
      <I18nProvider configClient={null} initialLocale="en">
        <OutlineSheet open scope="default" sessionId="sess-b" />
      </I18nProvider>
    )
    await waitFor(() => expect(pending.has('b')).toBe(true))

    await act(async () => {
      pending.get('b')?.(page('beta ask', 9))
    })
    await waitFor(() => expect(document.body.textContent).toContain('beta ask'))

    await act(async () => {
      pending.get('a')?.(page('alpha ask', 3))
    })
    expect(document.body.textContent).toContain('beta ask')
    expect(document.body.textContent).not.toContain('alpha ask')
  })
})
