/**
 * Mirrors `:has(:focus-visible)` onto ancestors as a static `data-focus-visible`
 * attribute so CSS never needs a descendant `:has()` relation for focus
 * styling. The attribute value is the focused element's `data-slot` when it has
 * one, else its lower-case tag name, which lets rules distinguish an editor
 * focus from a toolbar button focus.
 *
 * Runs only on focusin/focusout (never on typing or DOM mutations), so it adds
 * no per-keystroke work.
 */
let installed = false
const marked = new Set<Element>()

function clearMarked(): void {
  for (const element of marked) {
    element.removeAttribute('data-focus-visible')
  }

  marked.clear()
}

function focusKey(target: Element): string {
  const explicit = target.getAttribute('data-focus-key')

  if (explicit) {
    return explicit
  }

  if (target.hasAttribute('data-session-actions')) {
    return 'session-actions'
  }

  if (target.hasAttribute('data-pr-link')) {
    return 'pr-link'
  }

  if (target.classList.contains('portal-session-open')) {
    return 'portal-session-open'
  }

  if (target.classList.contains('portal-agent-chat')) {
    return 'portal-agent-chat'
  }

  return target.getAttribute('data-slot') || target.tagName.toLowerCase()
}

function handleFocusIn(event: FocusEvent): void {
  const target = event.target

  if (!(target instanceof Element)) {
    clearMarked()

    return
  }

  let visible = false

  try {
    visible = target.matches(':focus-visible')
  } catch {
    visible = true
  }

  clearMarked()

  if (!visible) {
    return
  }

  const value = focusKey(target)

  for (
    let element: Element | null = target;
    element && element !== document.documentElement;
    element = element.parentElement
  ) {
    element.setAttribute('data-focus-visible', value)
    marked.add(element)
  }
}

function handleFocusOut(): void {
  clearMarked()
}

export function installFocusVisibleAncestors(): void {
  if (installed || typeof document === 'undefined') {
    return
  }

  installed = true
  document.addEventListener('focusin', handleFocusIn, true)
  document.addEventListener('focusout', handleFocusOut, true)
}
