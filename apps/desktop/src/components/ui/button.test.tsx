import { cleanup, render, screen } from '@testing-library/react'
import { createRef } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { Button } from './button'

afterEach(cleanup)

it('invokes a React 19 callback ref cleanup on unmount', () => {
  const cleanupRef = vi.fn()
  const view = render(<Button ref={node => (node ? cleanupRef : undefined)}>Save</Button>)

  expect(screen.getByRole('button', { name: 'Save' })).toBeTruthy()
  view.unmount()
  expect(cleanupRef).toHaveBeenCalledTimes(1)
})

it('calls a callback ref with null when it returns no cleanup', () => {
  const calls: (HTMLButtonElement | null)[] = []
  const view = render(
    <Button
      ref={node => {
        calls.push(node)
      }}
    >
      Save
    </Button>
  )

  view.unmount()
  expect(calls.at(-1)).toBeNull()
})

it('clears a ref object on unmount', () => {
  const ref = createRef<HTMLButtonElement>()
  const view = render(<Button ref={ref}>Save</Button>)

  expect(ref.current).not.toBeNull()
  view.unmount()
  expect(ref.current).toBeNull()
})
