import { useAuiState } from '@assistant-ui/react'
import { useStore } from '@nanostores/react'
import { type FC, useCallback, useRef, useState } from 'react'

import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { DAY, fmtFullDateTime, relativeTime } from '@/lib/time'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'
import { $displayTimestamps } from '@/store/display-timestamps'

import { MessageTimelineTimestamp } from './timeline-timestamp'
import { formatMessageTimestamp } from './timestamp'

const isValidUnixSeconds = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value > 0 && !Number.isNaN(new Date(value * 1000).getTime())

/** When the message landed, in seconds: a reply counts from its completion.
 *  `createdAt` already carries the row's own timestamp (see
 *  `messageCreatedAt`), falling back to now only for a just-sent message. */
const useMessageTime = (): number | undefined =>
  useAuiState(s => {
    const completedAt = (s.message.metadata?.custom as { timelineCompletedAt?: unknown } | undefined)
      ?.timelineCompletedAt

    const at = typeof completedAt === 'number' ? completedAt : (s.message.createdAt?.getTime() ?? NaN) / 1000

    return isValidUnixSeconds(at) ? at : undefined
  })

/** Rendered only while the tip or popover is open, so "5 min ago" is as of
 *  the disclosure. The age is only worth saying within the day (ignoring
 *  negative future clock skew); past that the label already names the day,
 *  and an hour-rounded "2 days ago" would contradict a calendar "Yesterday". */
const HoverTimeDetail: FC<{ ms: number }> = ({ ms }) => {
  const full = fmtFullDateTime.format(new Date(ms))
  const ageMs = Date.now() - ms

  return <span className="tabular-nums">{ageMs >= 0 && ageMs < DAY ? `${relativeTime(ms)} · ${full}` : full}</span>
}

const clockOnly = (time: string) => time

const MessageHoverTimeButton: FC<{ className?: string; date: Date }> = ({ className, date }) => {
  const { t } = useI18n()
  const touch = useStore($touchPointer)
  const [open, setOpen] = useState(false)
  const restoreFocusRef = useRef(false)
  const suppressNextFocusTipRef = useRef(false)

  const closedButtonRef = useCallback((node: HTMLButtonElement | null) => {
    if (node && restoreFocusRef.current) {
      restoreFocusRef.current = false
      suppressNextFocusTipRef.current = true
      node.focus()
      suppressNextFocusTipRef.current = false
    }
  }, [])

  const ms = date.getTime()
  const label = formatMessageTimestamp(date, { today: clockOnly, yesterday: t.assistant.thread.yesterday })

  const triggerClassName = cn(
    'pointer-events-auto inline-flex min-w-0 max-w-full cursor-pointer select-none items-center justify-center rounded-sm bg-transparent p-0 text-[0.6875rem] leading-5 tabular-nums text-(--ui-text-tertiary) transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring',
    className
  )

  const timeElement = (
    <time className="truncate whitespace-nowrap" dateTime={date.toISOString()}>
      {label}
    </time>
  )

  if (open) {
    return (
      <Popover onOpenChange={setOpen} open>
        <PopoverTrigger asChild>
          <button
            aria-expanded
            aria-haspopup="dialog"
            aria-label={label}
            className={triggerClassName}
            data-slot="aui_message-time"
            onClick={event => {
              event.stopPropagation()

              if (event.detail === 0) {
                restoreFocusRef.current = true
              }
            }}
            type="button"
          >
            {timeElement}
          </button>
        </PopoverTrigger>
        <PopoverContent
          align="center"
          className="w-auto max-w-[calc(100vw-2rem)] px-2.5 py-1.5 text-xs"
          onClick={event => event.stopPropagation()}
          onEscapeKeyDown={() => {
            restoreFocusRef.current = true
          }}
          side="top"
        >
          <HoverTimeDetail ms={ms} />
        </PopoverContent>
      </Popover>
    )
  }

  const closedTrigger = (
    <button
      aria-expanded={false}
      aria-haspopup="dialog"
      aria-label={label}
      className={triggerClassName}
      data-slot="aui_message-time"
      onClick={event => {
        event.stopPropagation()
        setOpen(true)
      }}
      onFocus={event => {
        if (suppressNextFocusTipRef.current) {
          suppressNextFocusTipRef.current = false
          event.preventDefault()
        }
      }}
      ref={closedButtonRef}
      type="button"
    >
      {timeElement}
    </button>
  )

  if (touch) {
    return closedTrigger
  }

  return (
    <Tip label={<HoverTimeDetail ms={ms} />} side="top">
      {closedTrigger}
    </Tip>
  )
}

/**
 * The time a message landed ("3:27 PM"; "Yesterday, 3:27 PM"; "Sep 28, 3:27 PM"),
 * with the relative age and full date in its hover tip on desktop and a lazy
 * click/tap/keyboard popover on both desktop and touch. Visibility belongs to
 * the host's layout or hover group: this paints the trigger only, and stands
 * down while `display.timestamps` is on because the transcript already prints
 * every stamp.
 */
const MessageHoverTime: FC<{ className?: string }> = ({ className }) => {
  const timelineStamps = useStore($displayTimestamps)
  const seconds = useMessageTime()

  if (timelineStamps || seconds === undefined) {
    return null
  }

  return <MessageHoverTimeButton className={className} date={new Date(seconds * 1000)} />
}

/**
 * Inline timestamp for folded inter-agent notices: renders `· <time>` using
 * `MessageHoverTime` in default mode and `MessageTimelineTimestamp` when
 * `display.timestamps` is enabled, omitting the separator whenever no valid
 * timestamp is available for the active mode.
 */
const InlineNoticeTimestamp: FC<{ className?: string }> = ({ className }) => {
  const timelineStamps = useStore($displayTimestamps)
  const seconds = useMessageTime()

  const hasTimelineTimestamp = useAuiState(s =>
    isValidUnixSeconds((s.message.metadata?.custom as { timelineTimestamp?: unknown } | undefined)?.timelineTimestamp)
  )

  if (timelineStamps) {
    if (!hasTimelineTimestamp) {
      return null
    }

    return (
      <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap">
        <span aria-hidden className="select-none text-muted-foreground/45">
          ·
        </span>
        <MessageTimelineTimestamp className={className} />
      </span>
    )
  }

  if (seconds === undefined) {
    return null
  }

  return (
    <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap">
      <span aria-hidden className="select-none text-muted-foreground/45">
        ·
      </span>
      <MessageHoverTime className={className} />
    </span>
  )
}

export { InlineNoticeTimestamp, MessageHoverTime }
