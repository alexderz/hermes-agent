/**
 * Mirrors the hovered `[data-suppress-pane-reveal]` / `[data-suppress-pane-reveal-side]`
 * region onto its `[data-pane-shell]` as static attributes so the pane-reveal
 * trigger styling never uses `:has(... :hover)`. Updates only when the pointer
 * crosses into or out of a marked region.
 */
let installed = false
let activeShell: HTMLElement | null = null
let activeAttr: 'both' | 'left' | 'right' | null = null

function clearActive(): void {
  if (!activeShell) {
    return
  }

  activeShell.removeAttribute('data-suppress-reveal')
  activeShell.removeAttribute('data-suppress-reveal-side')
  activeShell = null
  activeAttr = null
}

function updateActive(target: EventTarget | null): void {
  const element = target instanceof Element ? target : null
  const both = element?.closest('[data-suppress-pane-reveal]') ?? null
  const sideMarker = element?.closest('[data-suppress-pane-reveal-side]') ?? null
  const marker = both ?? sideMarker

  if (!marker) {
    clearActive()

    return
  }

  const shell = marker.closest<HTMLElement>('[data-pane-shell]')

  if (!shell) {
    clearActive()

    return
  }

  let nextAttr: 'both' | 'left' | 'right' | null = null

  if (both) {
    nextAttr = 'both'
  } else if (sideMarker) {
    const side = sideMarker.closest('[data-pane-side]')?.getAttribute('data-pane-side')

    if (side === 'left' || side === 'right') {
      nextAttr = side
    }
  }

  if (shell === activeShell && nextAttr === activeAttr) {
    return
  }

  clearActive()
  activeShell = shell
  activeAttr = nextAttr

  if (nextAttr === 'both') {
    shell.setAttribute('data-suppress-reveal', '')
  } else if (nextAttr === 'left' || nextAttr === 'right') {
    shell.setAttribute('data-suppress-reveal-side', nextAttr)
  }
}

export function installPaneRevealHover(): void {
  if (installed || typeof document === 'undefined') {
    return
  }

  installed = true
  document.addEventListener('pointerover', event => updateActive(event.target), true)
  document.addEventListener('pointerout', event => updateActive(event.relatedTarget), true)
}
