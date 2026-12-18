import { cleanup, render } from '@testing-library/react'
import type { RefObject } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { useNodeRef } from './ancestor-flags'

afterEach(cleanup)

function NodeProbe({
  onNode,
  target
}: {
  onNode: (node: HTMLDivElement | null) => (() => void) | void
  target: RefObject<HTMLDivElement | null>
}) {
  const ref = useNodeRef(target, onNode)

  return <div ref={ref} />
}

it('runs inner cleanup and clears the stored node when the callback ref detaches', () => {
  const target: RefObject<HTMLDivElement | null> = { current: null }
  const innerCleanup = vi.fn()
  const onNode = vi.fn(() => innerCleanup)
  const view = render(<NodeProbe onNode={onNode} target={target} />)

  expect(target.current).toBe(view.container.firstElementChild)
  view.unmount()

  expect(innerCleanup).toHaveBeenCalledTimes(1)
  expect(target.current).toBeNull()
})
