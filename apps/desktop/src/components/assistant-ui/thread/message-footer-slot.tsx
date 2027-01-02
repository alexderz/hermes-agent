import { type FC, type ReactNode } from 'react'

import { type Contribution, useContributions } from '@/contrib'
import { ContribBoundary } from '@/contrib/react/boundary'
import {
  TRANSCRIPT_MESSAGE_FOOTER_AREA,
  type TranscriptMessageFooterContribution,
  type TranscriptMessageFooterProps
} from '@/lib/transcript-message-footer'

const FooterEntry: FC<{ contribution: Contribution; props: TranscriptMessageFooterProps }> = ({
  contribution,
  props
}) => {
  const render = (contribution.data as TranscriptMessageFooterContribution | undefined)?.render

  return <>{render?.(props)}</>
}

/**
 * The `transcript.messageFooter` slot. Renders nothing at all (no wrapper, no
 * gap node) when no plugin contributes or every contributor returns null, so
 * the stock assistant footer DOM stays unchanged.
 */
export function TranscriptMessageFooterSlot(props: TranscriptMessageFooterProps): ReactNode {
  const contributions = useContributions(TRANSCRIPT_MESSAGE_FOOTER_AREA)

  if (contributions.length === 0) {
    return null
  }

  return (
    <>
      {contributions.map(contribution => (
        <ContribBoundary
          id={contribution.id}
          key={`${contribution.source ?? 'core'}:${contribution.id}`}
          variant="chip"
        >
          <FooterEntry contribution={contribution} props={props} />
        </ContribBoundary>
      ))}
    </>
  )
}
