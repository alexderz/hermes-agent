import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { I18nProvider } from '@/i18n'
import { $findInPage } from '@/store/find-in-page'
import { $outlineSessionId } from '@/store/outline-sheet'

import { ChatHeaderActions } from './chat-header-actions'

describe('ChatHeaderActions', () => {
  afterEach(() => {
    cleanup()
    $findInPage.set({ active: false, query: '', matchOrdinal: 0, matchCount: 0, focusRequest: 0 })
    $outlineSessionId.set(null)
  })

  it('opens search and outline from touch-sized header buttons', () => {
    const view = render(
      <I18nProvider configClient={null} initialLocale="en">
        <div style={{ width: 344 }}>
          <ChatHeaderActions sessionId="sess-1" />
        </div>
      </I18nProvider>
    )
    const search = view.getByRole('button', { name: 'Search' })
    const outline = view.getByRole('button', { name: 'Outline' })
    expect(search.className).toContain('min-h-11')
    expect(outline.className).toContain('min-w-11')
    fireEvent.click(search)
    expect($findInPage.get().active).toBe(true)
    fireEvent.click(outline)
    expect($outlineSessionId.get()).toBe('sess-1')
  })
})
