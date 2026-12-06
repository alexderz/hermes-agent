import { useStore } from '@nanostores/react'
import { useEffect, useRef } from 'react'

import { useI18n } from '@/i18n'
import { triggerHaptic } from '@/lib/haptics'
import { cn } from '@/lib/utils'
import { openOutlineSheet } from '@/store/outline-sheet'
import { $promptJumpBySession, type PromptJumpEntry, requestPromptJump } from '@/store/prompt-jump'
import { $hideThreadTimeline } from '@/store/thread-timeline'

export interface PromptJumpPillProps {
  held?: boolean
  hud: boolean
  paneVisible: boolean
  sessionId: string | null
  topPillMode: boolean
}

function previewText(entry: PromptJumpEntry, copy: {
  attachmentPrompt: string
  earlierPrompt: string
}): string {
  if (entry.previewKind === 'attachment') {
    return copy.attachmentPrompt
  }

  if (entry.previewKind === 'earlier') {
    return copy.earlierPrompt
  }

  return entry.preview
}

export function PromptJumpPill({ held = false, hud, paneVisible, sessionId, topPillMode }: PromptJumpPillProps) {
  const { t } = useI18n()
  const copy = t.assistant.thread
  const entry = useStore($promptJumpBySession)[sessionId ?? '']
  const railOff = useStore($hideThreadTimeline)
  const visible = Boolean(entry?.visible && topPillMode && paneVisible && !hud)
  const hasShownRef = useRef(false)
  const holdTimer = useRef<number | null>(null)
  const holdOrigin = useRef<{ x: number; y: number } | null>(null)

  if (visible) {
    hasShownRef.current = true
  }

  const state = visible ? 'in' : hasShownRef.current ? 'out' : 'idle'
  const preview = entry ? previewText(entry, copy) : ''
  const loading = entry?.phase === 'loading'
  const blocked = held || loading

  const suppressClick = useRef(false)

  // eslint-disable-next-line no-restricted-syntax -- cancels a pointer timer, not an atom mirror
  useEffect(() => {
    return () => {
      if (holdTimer.current != null) {
        window.clearTimeout(holdTimer.current)
        holdTimer.current = null
      }

      holdOrigin.current = null
    }
  }, [sessionId])

  const cancelHold = () => {
    if (holdTimer.current != null) {
      window.clearTimeout(holdTimer.current)
      holdTimer.current = null
    }
  }

  const onPointerDown = (event: React.PointerEvent) => {
    if (!visible || blocked || !sessionId) {
      return
    }

    const origin = { x: event.clientX, y: event.clientY }
    holdOrigin.current = origin
    holdTimer.current = window.setTimeout(() => {
      holdTimer.current = null
      suppressClick.current = true
      openOutlineSheet(sessionId)
    }, 450)
  }

  const onPointerMove = (event: React.PointerEvent) => {
    const origin = holdOrigin.current

    if (!origin) {
      return
    }

    if (Math.hypot(event.clientX - origin.x, event.clientY - origin.y) > 10) {
      holdOrigin.current = null
      cancelHold()
    }
  }

  const onPointerEnd = () => {
    holdOrigin.current = null
    cancelHold()
  }

  const activate = () => {
    if (suppressClick.current) {
      suppressClick.current = false

      return
    }

    if (!visible || blocked) {
      return
    }

    triggerHaptic('selection')
    requestPromptJump(sessionId)
  }

  return (
    <button
      aria-busy={loading ? true : undefined}
      aria-disabled={held ? true : undefined}
      aria-hidden={visible ? undefined : true}
      aria-label={copy.jumpToPrompt(preview)}
      className={cn(
        'thread-jump-button absolute left-1/2 z-20 flex h-8 items-center gap-1.5 rounded-full border bg-(--composer-fill) px-3 text-xs font-medium backdrop-blur-[0.75rem] [-webkit-backdrop-filter:blur(0.75rem)]',
        'border-border/65 text-muted-foreground hover:text-foreground',
        '[-webkit-app-region:no-drag]',
        !visible && 'pointer-events-none'
      )}
      data-edge="top"
      data-rail={railOff ? 'off' : 'on'}
      data-state={state}
      onClick={activate}
      onKeyDown={event => {
        if (event.key !== 'Enter' && event.key !== ' ') {
          return
        }

        event.preventDefault()
        activate()
      }}
      onPointerCancel={onPointerEnd}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerEnd}
      style={{ top: 'var(--sticky-human-top)' }}
      tabIndex={visible ? 0 : -1}
      type="button"
    >
      <span aria-hidden="true">↑</span>
      {loading ? (
        <span
          aria-hidden="true"
          data-prompt-jump-disc=""
          style={{
            backgroundColor: 'currentColor',
            borderRadius: '999px',
            display: 'inline-block',
            height: '0.5rem',
            width: '0.5rem'
          }}
        />
      ) : null}
      <span className="min-w-0 truncate">{preview}</span>
    </button>
  )
}
