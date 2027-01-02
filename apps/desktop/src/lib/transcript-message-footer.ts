import type { ReactNode } from 'react'

/**
 * TRANSCRIPT MESSAGE FOOTER — the assistant footer as a contribution area.
 *
 * A plugin registers a `data` contribution (`data: { render }`) to add a compact
 * control to an assistant message's footer (reply counts, thread locks, …). The
 * host hands each contribution the stable identifiers of the message it is drawn
 * under and adds no wrapper node: a contribution that returns null leaves the
 * stock footer DOM byte-identical.
 */

export const TRANSCRIPT_MESSAGE_FOOTER_AREA = 'transcript.messageFooter'

/** Props handed to a `transcript.messageFooter` contribution's `render`. */
export interface TranscriptMessageFooterProps {
  /** The message's assistant-ui id. */
  messageId: null | string
  /** Stored transcript row id when the message came from the authority. */
  rowId?: null | number | string
  /** Stored session id when known, else the live runtime id, else null. */
  sessionId: null | string
}

/** Payload of a `transcript.messageFooter` contribution's `data`. */
export interface TranscriptMessageFooterContribution {
  /** Renders the footer addition, or null for nothing. Mounted inside the
   *  contribution error boundary, so a throw degrades to an inline error. */
  render: (props: TranscriptMessageFooterProps) => ReactNode
}
