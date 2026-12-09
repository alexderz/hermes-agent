import { useStore } from '@nanostores/react'
import { useRef } from 'react'

import { useI18n } from '@/i18n'
import { triggerHaptic } from '@/lib/haptics'
import { cn } from '@/lib/utils'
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

  if (visible) {
    hasShownRef.current = true
  }

  const state = visible ? 'in' : hasShownRef.current ? 'out' : 'idle'
  const preview = entry ? previewText(entry, copy) : ''
  const loading = entry?.phase === 'loading'
  const blocked = held || loading

  const activate = () => {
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
      aria-label={loading ? copy.loadingEarlierPrompt : copy.jumpToPrompt(preview)}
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
