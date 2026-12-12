import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { Tip, TipKeybindLabel } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { hostHas } from '@/lib/host-capabilities'
import { AudioLines, iconSize, Layers3, Square } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { recordAction } from '@/store/desktop-metrics'

import { GHOST_ICON_BTN, PRIMARY_ICON_BTN } from '../control-classes'
import { useVoiceLivePrewarm } from '../hooks/use-voice-live-prewarm'
import { sendButtonDisabled } from '../paused-reply'

import { PORTAL_TIP_DELAY } from './tip'

/** Browser-hosted Desktop keeps the editor focused through a press (an iOS tap would drop the
 *  on-screen keyboard); native keeps the press's blur, which closes an open completion list. */
function keepEditorFocus(event: { preventDefault: () => void }) {
  if (hostHas('keepFocusOnPress')) {
    event.preventDefault()
  }
}

interface PortalPrimaryActionsProps {
  busy: boolean
  canSteer: boolean
  canSubmit: boolean
  cardWaiting: boolean
  disabled: boolean
  hasComposerPayload: boolean
  onQueue: () => void
  onStartConversation: () => void
  onSteer?: () => void
  onStop: () => void
}

/**
 * The right edge: one 36px primary circle, plus the flat icon buttons a live turn earns.
 * Idle: brand-blue Send ↑ while there is a payload, otherwise the high-contrast Talk circle.
 * Running and steerable: Steer takes that brand-blue circle; Stop drops to a small ghost on the
 * far left (farthest from the thumb) and Queue stays between them.
 * Running but not steerable: Stop keeps the high-contrast circle, with Queue before it when
 * there is text to park.
 */
export function PortalPrimaryActions({
  busy,
  canSteer,
  canSubmit,
  cardWaiting,
  disabled,
  hasComposerPayload,
  onQueue,
  onStartConversation,
  onSteer,
  onStop
}: PortalPrimaryActionsProps) {
  const { t } = useI18n()
  const c = t.composer
  const steerNow = busy && canSteer ? onSteer : undefined
  // Mint the live engine's session grant while the user reaches for Talk.
  const prewarmVoice = useVoiceLivePrewarm(!disabled && !busy)

  return (
    <>
      {steerNow && (
        <Tip delayDuration={PORTAL_TIP_DELAY} hoverable label={c.stop} placement="control">
          <Button
            aria-label={c.stop}
            className={cn(GHOST_ICON_BTN, 'portal-composer-stop-ghost')}
            disabled={disabled}
            onClick={() => {
              recordAction('composer.cancel', 'click')
              onStop()
            }}
            size="icon"
            type="button"
            variant="ghost"
          >
            <Square className={cn('fill-current', iconSize.xs)} />
          </Button>
        </Tip>
      )}
      {busy && hasComposerPayload && !cardWaiting && (
        <Tip
          delayDuration={PORTAL_TIP_DELAY}
          hoverable
          label={<TipKeybindLabel actionId="composer.queue" text={c.queueMessage} />}
          placement="control"
        >
          <Button
            aria-label={c.queueMessage}
            className={cn(GHOST_ICON_BTN, 'portal-composer-queue')}
            disabled={disabled}
            onClick={onQueue}
            size="icon"
            type="button"
            variant="ghost"
          >
            <Layers3 className={iconSize.sm} />
          </Button>
        </Tip>
      )}
      {steerNow ? (
        <Tip delayDuration={PORTAL_TIP_DELAY} hoverable label={c.steer} placement="control">
          <Button
            aria-label={c.steer}
            className={cn(PRIMARY_ICON_BTN, 'portal-composer-send', 'portal-composer-steer')}
            disabled={disabled}
            onClick={steerNow}
            onMouseDown={keepEditorFocus}
            type="button"
          >
            <Codicon name="debug-step-over" size="1rem" />
          </Button>
        </Tip>
      ) : busy ? (
        <Tip delayDuration={PORTAL_TIP_DELAY} hoverable label={c.stop} placement="control">
          <Button
            aria-label={c.stop}
            className={cn(PRIMARY_ICON_BTN, 'portal-composer-stop')}
            disabled={disabled}
            onClick={() => {
              recordAction('composer.cancel', 'click')
              onStop()
            }}
            type="button"
          >
            <Square className={cn('fill-current', iconSize.sm)} />
          </Button>
        </Tip>
      ) : hasComposerPayload ? (
        <Tip
          delayDuration={PORTAL_TIP_DELAY}
          hoverable
          label={<TipKeybindLabel actionId="composer.send" text={c.send} />}
          placement="control"
        >
          <Button
            aria-label={c.send}
            className={cn(PRIMARY_ICON_BTN, 'portal-composer-send')}
            disabled={sendButtonDisabled(disabled, canSubmit)}
            onClick={() => recordAction('composer.send', 'click')}
            onMouseDown={keepEditorFocus}
            type="submit"
          >
            <Codicon name="arrow-up" size="1rem" />
          </Button>
        </Tip>
      ) : (
        <Tip
          delayDuration={PORTAL_TIP_DELAY}
          hoverable
          label={<TipKeybindLabel actionId="composer.voice" text={c.talkToHermes} />}
          placement="control"
        >
          <Button
            aria-label={c.talkToHermes}
            className={cn(PRIMARY_ICON_BTN, 'portal-composer-talk')}
            disabled={disabled}
            onClick={() => {
              recordAction('composer.voice', 'click')
              onStartConversation()
            }}
            onFocus={prewarmVoice}
            onPointerEnter={prewarmVoice}
            type="button"
          >
            <AudioLines className={iconSize.sm} />
          </Button>
        </Tip>
      )}
    </>
  )
}
