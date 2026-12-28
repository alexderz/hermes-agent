import { cleanup, render } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, describe, expect, it } from 'vitest'

import { useChatLandingTreeAttribute } from './use-chat-landing-tree-attribute'

function Surface({ centered }: { centered: boolean }) {
  const surfaceRef = useRef<HTMLDivElement>(null)

  useChatLandingTreeAttribute(surfaceRef, centered)

  return <div data-chat-surface="" ref={surfaceRef} />
}

describe('useChatLandingTreeAttribute', () => {
  afterEach(cleanup)

  it('sets data-has-chat-landing on the enclosing tree group and clears it on unmount', () => {
    const { container, rerender, unmount } = render(
      <div data-tree-group="zone-1">
        <Surface centered />
      </div>
    )
    const tree = container.querySelector<HTMLElement>('[data-tree-group="zone-1"]')!

    expect(tree.hasAttribute('data-has-chat-landing')).toBe(true)

    rerender(
      <div data-tree-group="zone-1">
        <Surface centered={false} />
      </div>
    )
    expect(tree.hasAttribute('data-has-chat-landing')).toBe(false)

    rerender(
      <div data-tree-group="zone-1">
        <Surface centered />
      </div>
    )
    expect(tree.hasAttribute('data-has-chat-landing')).toBe(true)

    unmount()
    expect(tree.hasAttribute('data-has-chat-landing')).toBe(false)
  })
})
