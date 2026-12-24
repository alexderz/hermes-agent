import * as React from 'react'

function searchHoldsFocus(row: HTMLElement): boolean {
  const active = row.ownerDocument.activeElement

  return Boolean(
    active?.closest('[data-slot="dropdown-menu-search"]') && row.closest('[role="menu"]')?.contains(active)
  )
}

type PointerHandlers = Pick<React.HTMLAttributes<HTMLDivElement>, 'onPointerLeave' | 'onPointerMove'>

/** Hover highlights a submenu trigger without opening it. Radix opens a submenu on mouse pointermove;
 *  a move over this row only paints the highlight and prevents that open timer and hover focus, so the
 *  submenu waits for an explicit click or keyboard activation. */
export function useClickOnlySubmenuHover(
  { onPointerLeave, onPointerMove }: PointerHandlers,
  { disabled = false, drills = false, open = false }: { disabled?: boolean; drills?: boolean; open?: boolean } = {}
) {
  const [hovered, setHovered] = React.useState(false)

  // A submenu opening/closing, compact drill-down moving panes, or the trigger becoming disabled
  // must not leave a stale hover highlight behind.
  React.useEffect(() => {
    setHovered(false)
  }, [disabled, drills, open])

  return {
    ...(hovered && !disabled ? { 'data-highlighted': '' } : {}),
    onPointerLeave: (event: React.PointerEvent<HTMLDivElement>) => {
      onPointerLeave?.(event)

      if (event.pointerType !== 'mouse') {
        return
      }

      setHovered(false)

      // Radix's leave handler focuses the menu surface; keep the search caret.
      if (searchHoldsFocus(event.currentTarget)) {
        event.preventDefault()
      }
    },
    onPointerMove: (event: React.PointerEvent<HTMLDivElement>) => {
      onPointerMove?.(event)

      if (event.pointerType !== 'mouse' || disabled) {
        return
      }

      setHovered(true)
      event.preventDefault()

      // Clear a keyboard-highlighted sibling item so only this trigger reads as highlighted.
      const active = event.currentTarget.ownerDocument.activeElement
      const menu = event.currentTarget.closest('[role="menu"]')

      if (
        !searchHoldsFocus(event.currentTarget) &&
        active instanceof HTMLElement &&
        active.matches('[role^="menuitem"]') &&
        !event.currentTarget.contains(active) &&
        menu?.contains(active)
      ) {
        event.currentTarget.focus({ preventScroll: true })
      }
    }
  }
}
