// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import { installFocusVisibleAncestors } from './focus-visible-ancestors'

afterEach(() => {
  document.body.innerHTML = ''
})

it('mirrors an explicit data-focus-key onto the focused element ancestors', () => {
  document.body.innerHTML = `
    <div data-testid="container">
      <div class="ui-prompt-input__container" data-testid="field">
        <div
          contenteditable="true"
          data-focus-key="ui-prompt-input-editor"
          data-slot="composer-rich-input"
          data-testid="editor"
        ></div>
      </div>
    </div>
  `
  installFocusVisibleAncestors()
  const editor = document.querySelector('[data-testid="editor"]')!
  vi.spyOn(editor, 'matches').mockReturnValue(true)
  editor.dispatchEvent(new FocusEvent('focusin', { bubbles: true }))

  expect(document.querySelector('[data-testid="field"]')?.getAttribute('data-focus-visible')).toBe(
    'ui-prompt-input-editor'
  )
  expect(document.querySelector('[data-testid="container"]')?.getAttribute('data-focus-visible')).toBe(
    'ui-prompt-input-editor'
  )

  editor.dispatchEvent(new FocusEvent('focusout', { bubbles: true }))
  expect(document.querySelector('[data-testid="field"]')?.hasAttribute('data-focus-visible')).toBe(false)
})
