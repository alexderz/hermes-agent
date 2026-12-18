import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { createRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { installImeEscapeGuard } from '@/lib/ime'

import { Dialog, DialogContent, DialogFooter, DialogTitle } from './dialog'

afterEach(cleanup)

function PageDialog({
  banner,
  preventReturn = false,
  autoFocus = false
}: {
  banner?: string
  preventReturn?: boolean
  autoFocus?: boolean
}) {
  const [open, setOpen] = useState(false)
  return (
    <div data-page-surface>
      <button onClick={() => setOpen(true)}>Edit settings</button>
      <button onClick={() => setOpen(true)}>Edit another setting</button>
      <Dialog onOpenChange={setOpen} open={open}>
        <DialogContent banner={banner} onCloseAutoFocus={preventReturn ? event => event.preventDefault() : undefined}>
          <DialogTitle>Edit settings</DialogTitle>
          <input aria-label="Name" autoFocus={autoFocus} />
        </DialogContent>
      </Dialog>
    </div>
  )
}

it.each([
  [undefined, false],
  ['Save failed', false],
  [undefined, true],
  ['Save failed', true]
] as const)('restores a programmatic page dialog opener with banner %s and autofocus %s', async (banner, autoFocus) => {
  render(<PageDialog autoFocus={autoFocus} banner={banner} />)
  for (const name of ['Edit settings', 'Edit another setting']) {
    const opener = screen.getByRole('button', { name })
    opener.focus()
    fireEvent.click(opener)
    expect(document.activeElement).toBe(screen.getByRole('textbox'))
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    await vi.waitFor(() => expect(document.activeElement).toBe(opener))
  }
})

it('respects a dialog caller that owns close focus', async () => {
  render(<PageDialog preventReturn />)
  const opener = screen.getByRole('button', { name: 'Edit settings' })
  opener.focus()
  fireEvent.click(opener)
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(document.activeElement).not.toBe(opener)
})

describe('DialogFooter ref cleanup', () => {
  it('invokes a React 19 callback ref cleanup on unmount', () => {
    const cleanupRef = vi.fn()
    const view = render(<DialogFooter ref={node => (node ? cleanupRef : undefined)} />)

    view.unmount()
    expect(cleanupRef).toHaveBeenCalledTimes(1)
  })

  it('calls a callback ref with null when it returns no cleanup', () => {
    const calls: (HTMLDivElement | null)[] = []
    const view = render(
      <DialogFooter
        ref={node => {
          calls.push(node)
        }}
      />
    )

    view.unmount()
    expect(calls.at(-1)).toBeNull()
  })

  it('clears a ref object on unmount', () => {
    const ref = createRef<HTMLDivElement>()
    const view = render(<DialogFooter ref={ref} />)

    expect(ref.current).not.toBeNull()
    view.unmount()
    expect(ref.current).toBeNull()
  })
})

describe('DialogContent close button', () => {
  it('closes the dialog when clicked', () => {
    const onOpenChange = vi.fn()
    render(
      <Dialog onOpenChange={onOpenChange} open>
        <DialogContent>
          <DialogTitle>Test dialog</DialogTitle>
        </DialogContent>
      </Dialog>
    )

    fireEvent.click(screen.getByRole('button', { name: /close/i }))
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})

// Japanese/Chinese/Korean input: Escape cancels the candidate conversion. That
// keystroke must leave the dialog (and the text typed into it) open; a plain
// Escape afterwards still closes it.
it('keeps a dialog open when Escape cancels an IME composition', () => {
  const uninstall = installImeEscapeGuard()
  const onOpenChange = vi.fn()

  try {
    render(
      <Dialog onOpenChange={onOpenChange} open>
        <DialogContent>
          <DialogTitle>Rename</DialogTitle>
          <input aria-label="Name" autoFocus />
        </DialogContent>
      </Dialog>
    )
    const input = screen.getByRole('textbox')

    fireEvent.keyDown(input, { isComposing: true, key: 'Escape', keyCode: 229 })
    fireEvent.keyDown(input, { key: 'Escape', keyCode: 229 })
    expect(onOpenChange).not.toHaveBeenCalled()

    fireEvent.keyDown(input, { key: 'Escape', keyCode: 27 })
    expect(onOpenChange).toHaveBeenCalledWith(false)
  } finally {
    uninstall()
  }
})
