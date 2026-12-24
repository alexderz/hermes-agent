import { randomUuid } from '@hermes/shared'
import { ExternalLink, Info } from 'lucide-react'
import { type KeyboardEvent, type PointerEvent, useEffect, useId, useRef, useState } from 'react'

import { handleExternalAnchorAuxClick, handleExternalAnchorClick } from '@/lib/external-open'
import { cn } from '@/lib/utils'

import type { ModelPickerCopy } from './copy'
import { ModelPickerPortal } from './portal-layer'
import { trackModelPickerControlActivated, trackModelPickerHelpShown } from './telemetry'
import type { PickerInputMethod } from './telemetry'

interface BenchmarkHelpPopoverProps {
  copy: ModelPickerCopy
  onOpenChange?: (open: boolean) => void
  pickerOpenId: string
}

/**
 * The `Best for` rankings explainer (Figma 3136:11298). Non-modal: an explicit
 * click (or Enter/Space/touch) toggles it open and closed, Escape closes ONLY
 * this surface, and an outside press dismisses it. The panel is portalled to
 * the body so the parent menu's overflow and Dismissable Layer cannot clip or
 * dismiss it.
 */
export function BenchmarkHelpPopover({ copy, onOpenChange, pickerOpenId }: BenchmarkHelpPopoverProps) {
  const panelId = useId()
  const titleId = useId()
  const triggerRef = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const wrapperRef = useRef<HTMLSpanElement>(null)
  const lastPointerType = useRef<PickerInputMethod>('unknown')
  const helpOpenId = useRef('')
  const [open, setOpen] = useState(false)

  const withinHelp = (target: EventTarget | null) =>
    (target instanceof Node && panelRef.current?.contains(target)) ||
    (target instanceof Node && wrapperRef.current?.contains(target))

  const announce = (trigger: 'click' | 'touch', input: PickerInputMethod) => {
    helpOpenId.current ||= `${pickerOpenId}:help:${randomUuid()}`
    trackModelPickerHelpShown({ helpOpenId: helpOpenId.current, inputMethod: input, pickerOpenId, trigger })
  }

  const closeHelp = () => {
    setOpen(false)
    helpOpenId.current = ''
  }

  const toggleHelp = (input: PickerInputMethod) => {
    if (open) {
      closeHelp()

      return
    }

    setOpen(true)
    announce(input === 'touch' ? 'touch' : 'click', input)
  }

  useEffect(() => {
    onOpenChange?.(open)
  }, [onOpenChange, open])

  useEffect(() => () => onOpenChange?.(false), [onOpenChange])

  // Radix's DismissableLayer binds `document` keydown in the capture phase,
  // before React. Window capture is earlier still, so an open help panel owns
  // its Escape and stops the picker from closing.
  useEffect(() => {
    if (!open) {
      return
    }

    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) {
        return
      }

      event.preventDefault()
      event.stopImmediatePropagation()
      event.stopPropagation()
      closeHelp()
      triggerRef.current?.focus()
    }

    window.addEventListener('keydown', onKeyDown, true)

    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [open])

  useEffect(() => {
    if (!open) {
      return
    }

    const onPointerDown = (event: globalThis.PointerEvent) => {
      if (withinHelp(event.target)) {
        return
      }

      closeHelp()
    }

    document.addEventListener('pointerdown', onPointerDown, true)

    return () => document.removeEventListener('pointerdown', onPointerDown, true)
  }, [open])

  const onTriggerPointerDown = (event: PointerEvent<HTMLButtonElement>) => {
    lastPointerType.current = event.pointerType === 'touch' ? 'touch' : 'pointer'
  }

  const onTriggerClick = () => {
    const input =
      lastPointerType.current === 'touch' ? 'touch' : lastPointerType.current === 'pointer' ? 'pointer' : 'keyboard'

    toggleHelp(input)
  }

  const onTriggerKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== 'Enter' && event.key !== ' ') {
      return
    }

    // The native button would also emit a click; claim the key so one
    // activation toggles help exactly once.
    event.preventDefault()
    lastPointerType.current = 'keyboard'
    toggleHelp('keyboard')
  }

  return (
    <span className="mp-help-anchor" data-slot="benchmark-help" ref={wrapperRef}>
      <button
        aria-controls={panelId}
        aria-expanded={open}
        aria-label={copy.aboutTaskRankings}
        className="mp-help-trigger"
        onClick={onTriggerClick}
        onKeyDown={onTriggerKeyDown}
        onPointerDown={onTriggerPointerDown}
        ref={triggerRef}
        type="button"
      >
        <Info aria-hidden size={16} />
      </button>

      <ModelPickerPortal
        anchorRef={triggerRef}
        aria-labelledby={titleId}
        aria-modal="false"
        className={cn('mp-help-panel', open && 'mp-help-panel--open')}
        data-slot="benchmark-help-popover"
        id={panelId}
        layer="help"
        open={open}
        panelRef={panelRef}
        role="dialog"
        variant="help"
      >
        <p className="mp-help-title" id={titleId}>
          {copy.aboutTaskRankings}
        </p>
        <p className="mp-help-body">{copy.taskRankingsBody}</p>
        <a
          aria-label={`${copy.viewBench}${copy.opensInNewTab}`}
          className="mp-help-link"
          href="https://portal.nousresearch.com/bench"
          onAuxClick={event => handleExternalAnchorAuxClick(event, 'https://portal.nousresearch.com/bench')}
          onClick={event => {
            const input =
              event.detail === 0
                ? 'keyboard'
                : lastPointerType.current === 'touch'
                  ? 'touch'
                  : lastPointerType.current === 'pointer'
                    ? 'pointer'
                    : 'unknown'

            trackModelPickerControlActivated({
              control: 'bench_link',
              helpOpenId: helpOpenId.current,
              inputMethod: input,
              pickerOpenId
            })
            handleExternalAnchorClick(event, 'https://portal.nousresearch.com/bench')
          }}
          onPointerDown={event => {
            lastPointerType.current = event.pointerType === 'touch' ? 'touch' : 'pointer'
          }}
          rel="noopener noreferrer"
          target="_blank"
        >
          <span>{copy.viewBench}</span>
          <ExternalLink aria-hidden size={14} />
        </a>
      </ModelPickerPortal>
    </span>
  )
}
