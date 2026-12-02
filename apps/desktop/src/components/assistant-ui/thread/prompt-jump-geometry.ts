export const PROMPT_JUMP_SLACK_EPSILON_PX = 4

export const PROMPT_JUMP_OVERLAY_GAP_PX = 0

export const PROMPT_JUMP_CLEARANCE_PAD_REM = 0.5

export interface PromptJumpLandingInput {
  clearancePadPx: number
  insetPx: number
  overlayGapPx: number
  pillHeightPx: number
  showEarlierBlockPx: number
}

export interface PromptJumpLanding {
  clearancePad: number
  landingOffset: number
  pillHeight: number
  pillTop: number
  showEarlierBlock: number
  topEdgeSlack: number
}

export function promptJumpLanding(input: PromptJumpLandingInput): PromptJumpLanding {
  const pillTop = input.insetPx + input.overlayGapPx
  const landingOffset = pillTop + input.pillHeightPx + input.showEarlierBlockPx + input.clearancePadPx

  return {
    pillTop,
    pillHeight: input.pillHeightPx,
    showEarlierBlock: input.showEarlierBlockPx,
    clearancePad: input.clearancePadPx,
    landingOffset,
    topEdgeSlack: landingOffset + PROMPT_JUMP_SLACK_EPSILON_PX
  }
}

export function alreadyAtLanding(
  outerBoxTop: number,
  viewportTop: number,
  landing: PromptJumpLanding,
  scrollTop?: number
): boolean {
  if (Math.abs(outerBoxTop - (viewportTop + landing.landingOffset)) <= PROMPT_JUMP_SLACK_EPSILON_PX) {
    return true
  }

  if (scrollTop == null) {
    return false
  }

  // Top clamp: scrollTop cannot go below 0, so a box that still sits on or
  // above the band when the scroller is already at the top can never reach
  // the line. A reader scrolled into the reply is not there yet — the next
  // land writes scrollTop 0 first.
  return scrollTop <= PROMPT_JUMP_SLACK_EPSILON_PX && outerBoxTop <= viewportTop + landing.topEdgeSlack
}

function escapeDataMessageId(value: string): string {
  const manual = value.replace(/[^a-zA-Z0-9_-]/g, character => `\\${character}`)

  if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
    const host = CSS.escape(value)

    // Some hosts install an identity stub. A quoted attribute selector needs
    // the backslash form or querySelector throws on ids that contain quotes.
    if (typeof host === 'string' && host.includes('\\')) {
      return host
    }
  }

  return manual
}

export function queryByMessageId(scope: ParentNode, messageId: string): HTMLElement | null {
  try {
    const node = scope.querySelector<HTMLElement>(`[data-message-id="${escapeDataMessageId(messageId)}"]`)

    if (node?.getAttribute('data-message-id') === messageId) {
      return node
    }
  } catch {
    // Fall through to an exact attribute scan when the selector is invalid.
  }

  for (const candidate of scope.querySelectorAll<HTMLElement>('[data-message-id]')) {
    if (candidate.getAttribute('data-message-id') === messageId) {
      return candidate
    }
  }

  return null
}

function contentVisibilitySkip(element: HTMLElement): boolean {
  const inline = element.style.contentVisibility
  const computed = getComputedStyle(element).contentVisibility
  const value = inline || computed

  return value === 'auto' || value === 'hidden'
}

export function readPromptOuterTop(viewport: HTMLElement, messageId: string): number | null {
  const node = queryByMessageId(viewport, messageId)

  if (!node) {
    return null
  }

  const group = node.closest<HTMLElement>('[data-slot="aui_message-group"]')
  const pair = node.closest<HTMLElement>('[data-slot="aui_turn-pair"]')
  const outer = group ?? pair ?? node

  if (outer === node) {
    let parent = node.parentElement

    while (parent && parent !== viewport) {
      if (contentVisibilitySkip(parent)) {
        return null
      }

      parent = parent.parentElement
    }
  }

  return outer.getBoundingClientRect().top
}

function rootFontSize(): number {
  const parsed = Number.parseFloat(getComputedStyle(document.documentElement).fontSize)

  return Number.isFinite(parsed) && parsed > 0 ? parsed : 16
}

function parseCssLength(value: string, fontSize: number, titlebarPx: number): number | null {
  const trimmed = value.trim()
  const length = /^(-?\d*\.?\d+)(px|rem)$/.exec(trimmed)

  if (length) {
    const amount = Number(length[1])

    return length[2] === 'rem' ? amount * fontSize : amount
  }

  const calc = /^calc\(\s*var\(--titlebar-height\)\s*\+\s*(-?\d*\.?\d+)rem\s*\)$/.exec(trimmed)

  if (calc) {
    return titlebarPx + Number(calc[1]) * fontSize
  }

  return null
}

function titlebarPx(shell: HTMLElement, fontSize: number): number {
  const raw =
    getComputedStyle(shell).getPropertyValue('--titlebar-height') ||
    getComputedStyle(document.documentElement).getPropertyValue('--titlebar-height')

  const parsed = parseCssLength(raw, fontSize, 34)

  return parsed ?? 34
}

function showEarlierButton(viewport: HTMLElement): HTMLElement | null {
  const content = viewport.querySelector<HTMLElement>('[data-slot="aui_thread-content"]')
  const button = content?.querySelector(':scope > button')

  return button instanceof HTMLElement ? button : null
}

export function measurePromptJumpLanding(
  shell: HTMLElement,
  viewport: HTMLElement,
  includeShowEarlier: boolean
): PromptJumpLanding {
  const fontSize = rootFontSize()
  const titlebar = titlebarPx(shell, fontSize)

  const rawInset =
    shell.style.getPropertyValue('--sticky-human-top') || getComputedStyle(shell).getPropertyValue('--sticky-human-top')

  const inset = parseCssLength(rawInset, fontSize, titlebar) ?? 0.23 * fontSize
  const pill = shell.querySelector<HTMLElement>('.thread-jump-button[data-edge="top"]')
  const measuredPill = pill?.getBoundingClientRect().height ?? 0
  const pillHeight = measuredPill > 0 ? measuredPill : 2 * fontSize
  let showEarlierBlock = 0

  if (includeShowEarlier) {
    const button = showEarlierButton(viewport)

    if (button) {
      const height = button.getBoundingClientRect().height

      const margin =
        Number.parseFloat(getComputedStyle(button).marginBottom) || Number.parseFloat(button.style.marginBottom) || 0

      if (height > 0) {
        showEarlierBlock = height + (Number.isFinite(margin) ? margin : 0)
      }
    }
  }

  return promptJumpLanding({
    insetPx: inset,
    overlayGapPx: PROMPT_JUMP_OVERLAY_GAP_PX,
    pillHeightPx: pillHeight,
    showEarlierBlockPx: showEarlierBlock,
    clearancePadPx: PROMPT_JUMP_CLEARANCE_PAD_REM * fontSize
  })
}
