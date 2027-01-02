import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { registry } from '@/contrib/registry'
import { TRANSCRIPT_MESSAGE_FOOTER_AREA } from '@/lib/transcript-message-footer'

import { TranscriptMessageFooterSlot } from './message-footer-slot'

const disposers: Array<() => void> = []

afterEach(() => {
  cleanup()
  disposers.splice(0).forEach(dispose => dispose())
})

describe('transcript.messageFooter slot', () => {
  it('renders nothing at all when no plugin contributes', () => {
    const { container } = render(<TranscriptMessageFooterSlot messageId="m1" rowId={7} sessionId="s1" />)

    expect(container.innerHTML).toBe('')
  })

  it('renders no DOM node when a contributor returns null', () => {
    disposers.push(
      registry.register({
        area: TRANSCRIPT_MESSAGE_FOOTER_AREA,
        data: { render: () => null },
        id: 'probe'
      })
    )

    const { container } = render(<TranscriptMessageFooterSlot messageId="m1" rowId={7} sessionId="s1" />)

    expect(container.innerHTML).toBe('')
  })

  it('hands the contributor the stable message identifiers', () => {
    const seen: Array<unknown> = []

    disposers.push(
      registry.register({
        area: TRANSCRIPT_MESSAGE_FOOTER_AREA,
        data: {
          render: (props: unknown) => {
            seen.push(props)

            return <button type="button">3 messages</button>
          }
        },
        id: 'probe'
      })
    )

    render(<TranscriptMessageFooterSlot messageId="m1" rowId={7} sessionId="s1" />)

    expect(screen.getByRole('button', { name: '3 messages' })).toBeTruthy()
    expect(seen).toEqual([{ messageId: 'm1', rowId: 7, sessionId: 's1' }])
  })
})
