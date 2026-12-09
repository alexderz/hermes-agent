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

const CSS_LENGTH = /^(-?\d*\.?\d+)(px|rem)$/
const CSS_VAR = /^var\(\s*(--[A-Za-z0-9_-]+)\s*\)$/

/** Custom properties inherit. A real browser returns that on `el`; jsdom often
 *  only exposes an inline style, so walk until one is found. */
function readCustomProperty(el: HTMLElement, name: string): string {
  const computed = getComputedStyle(el).getPropertyValue(name).trim()

  if (computed) {
    return computed
  }

  const inline = el.style.getPropertyValue(name).trim()

  if (inline) {
    return inline
  }

  let parent = el.parentElement

  while (parent) {
    const inherited =
      getComputedStyle(parent).getPropertyValue(name).trim() || parent.style.getPropertyValue(name).trim()

    if (inherited) {
      return inherited
    }

    parent = parent.parentElement
  }

  return (
    getComputedStyle(document.documentElement).getPropertyValue(name).trim() ||
    document.documentElement.style.getPropertyValue(name).trim()
  )
}

function splitSignedTerms(body: string): { sign: 1 | -1; expr: string }[] | null {
  const terms: { sign: 1 | -1; expr: string }[] = []
  let depth = 0
  let sign: 1 | -1 = 1
  let start = 0

  const push = (end: number): boolean => {
    const expr = body.slice(start, end).trim()

    if (!expr) {
      return false
    }

    terms.push({ sign, expr })

    return true
  }

  for (let index = 0; index < body.length; index += 1) {
    const character = body[index]

    if (character === '(') {
      depth += 1
    } else if (character === ')') {
      depth -= 1

      if (depth < 0) {
        return null
      }
    } else if (depth === 0 && (character === '+' || character === '-')) {
      const previous = index > 0 ? body[index - 1] : ''
      const next = body[index + 1] ?? ''

      // CSS calc() requires whitespace around +/-, which also keeps a leading
      // minus on the first term from looking like an operator.
      if (/\s/.test(previous) && /\s/.test(next)) {
        if (!push(index)) {
          return null
        }

        sign = character === '+' ? 1 : -1
        start = index + 1
      }
    }
  }

  if (depth !== 0 || !push(body.length)) {
    return null
  }

  return terms
}

function resolveCustomLength(el: HTMLElement, name: string, fontSize: number, seen: Set<string>): number | null {
  if (seen.has(name)) {
    return name === '--titlebar-height' ? 34 : null
  }

  const raw = readCustomProperty(el, name)

  if (!raw) {
    // Secondary windows write calc(var(--titlebar-height) + 0.75rem). The
    // titlebar token defaults to 34px when the host has not published it.
    return name === '--titlebar-height' ? 34 : null
  }

  seen.add(name)
  const parsed = parseCssLength(raw, el, fontSize, seen)
  seen.delete(name)

  if (parsed == null && name === '--titlebar-height') {
    return 34
  }

  return parsed
}

function sumCalc(body: string, el: HTMLElement, fontSize: number, seen: Set<string>): number | null {
  const terms = splitSignedTerms(body)

  if (!terms) {
    return null
  }

  let total = 0

  for (const term of terms) {
    const parsed = parseCssLength(term.expr, el, fontSize, seen)

    if (parsed == null) {
      return null
    }

    total += term.sign * parsed
  }

  return total
}

/** px, rem, var(--token), and calc() of those. `var()` resolves through
 *  getComputedStyle so a portal clearance like
 *  calc(var(--portal-space-compact) + 2rem + 0.375rem) is a real pixel inset. */
function parseCssLength(value: string, el: HTMLElement, fontSize: number, seen: Set<string> = new Set()): number | null {
  const trimmed = value.trim()

  if (!trimmed) {
    return null
  }

  const length = CSS_LENGTH.exec(trimmed)

  if (length) {
    const amount = Number(length[1])

    return length[2] === 'rem' ? amount * fontSize : amount
  }

  const variable = CSS_VAR.exec(trimmed)

  if (variable) {
    return resolveCustomLength(el, variable[1], fontSize, seen)
  }

  if (trimmed.startsWith('calc(') && trimmed.endsWith(')')) {
    return sumCalc(trimmed.slice(5, -1), el, fontSize, seen)
  }

  return null
}

function showEarlierButton(viewport: HTMLElement): HTMLElement | null {
  const content = viewport.querySelector<HTMLElement>('[data-slot="aui_thread-content"]')
  const button = content?.querySelector(':scope > button')

  return button instanceof HTMLElement ? button : null
}

function pillLaidOut(rect: DOMRect | undefined): rect is DOMRect {
  return Boolean(rect && rect.height > 0 && (rect.width > 0 || rect.bottom !== rect.top))
}

export function measurePromptJumpLanding(
  shell: HTMLElement,
  viewport: HTMLElement,
  includeShowEarlier: boolean
): PromptJumpLanding {
  const fontSize = rootFontSize()
  const rawInset =
    shell.style.getPropertyValue('--sticky-human-top') || getComputedStyle(shell).getPropertyValue('--sticky-human-top')
  const parsedInset = parseCssLength(rawInset, shell, fontSize) ?? 0.23 * fontSize
  const pill = shell.querySelector<HTMLElement>('.thread-jump-button[data-edge="top"]')
  const pillRect = pill?.getBoundingClientRect()
  const shellRect = shell.getBoundingClientRect()
  const measuredPill = pillRect?.height ?? 0
  const fallbackPillHeight = measuredPill > 0 ? measuredPill : 2 * fontSize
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

  const clearancePadPx = PROMPT_JUMP_CLEARANCE_PAD_REM * fontSize

  // A mounted pill's box is the layout. Parsing --sticky-human-top is only the
  // fallback for jsdom and a pill that has not been laid out yet — an unresolved
  // calc must not park the prompt behind the painted pill.
  if (pillLaidOut(pillRect)) {
    return promptJumpLanding({
      insetPx: pillRect.top - shellRect.top,
      overlayGapPx: 0,
      pillHeightPx: pillRect.height,
      showEarlierBlockPx: showEarlierBlock,
      clearancePadPx
    })
  }

  return promptJumpLanding({
    insetPx: parsedInset,
    overlayGapPx: PROMPT_JUMP_OVERLAY_GAP_PX,
    pillHeightPx: fallbackPillHeight,
    showEarlierBlockPx: showEarlierBlock,
    clearancePadPx
  })
}
