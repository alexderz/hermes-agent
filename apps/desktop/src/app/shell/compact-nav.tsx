import { useStore } from '@nanostores/react'
import { type ReactNode, useLayoutEffect, useRef } from 'react'

import { usePortalTouchDrawer } from '@/app/redesign/portal-touch-drawer'
import { TitlebarIcon } from '@/app/shell/titlebar-icon'
import { useI18n } from '@/i18n'

import { $openSheet, toggleShellSheet } from './shell-sheet'

export interface CompactNavButtonProps {
  /** Accessible name override (e.g. chat's combined navigation + chats drawer). */
  label?: string
  /** Toggle callback override; defaults to the global navigation sheet. */
  onToggle?: () => void
  /** Expanded state override; defaults to `$openSheet === 'nav'`. */
  open?: boolean
}

/** The compact (<640px) window's one navigation control (HADESK-999).
 *
 *  Every surface that needs a way back into navigation renders this same button: a workspace page's
 *  header row, a page overlay's titlebar, and the chat's combined navigation + chats drawer. It is a
 *  44×44 hit target with a 20px glyph, whichever pointer the window has. */
export function CompactNavButton({ label, onToggle, open }: CompactNavButtonProps = {}) {
  const { t } = useI18n()
  const navOpen = useStore($openSheet) === 'nav'
  const expanded = open ?? navOpen
  const ariaLabel = label ?? (expanded ? t.titlebar.hideSidebar : t.titlebar.showSidebar)

  return (
    <button
      aria-expanded={expanded}
      aria-label={ariaLabel}
      className="portal-compact-nav-button [-webkit-app-region:no-drag]"
      data-slot="compact-nav-toggle"
      onClick={onToggle ?? (() => toggleShellSheet('nav'))}
      onPointerDown={event => event.stopPropagation()}
      type="button"
    >
      <TitlebarIcon name="menu" size="1em" />
    </button>
  )
}

/** The 48px row a page header opens with on the phone drawer (compact windows and unfolded
 *  coarse-pointer hosts, portal-touch-drawer.ts): the menu button before the title. Children
 *  follow the button in the same row (a detail page's Back, for instance). The row is CSS-gated
 *  to the same predicate; callers may pass it unconditionally. */
export function CompactNavRow({ children }: { children?: ReactNode }) {
  const touchDrawer = usePortalTouchDrawer()
  const rowRef = useRef<HTMLDivElement>(null)

  // Stamp the enclosing panel header rather than matching it with a CSS relational selector
  // (which forces global invalidation on every row change). A plugin page that draws its own panel
  // header shares the row: mark that too, and keep it current if the header's children change.
  useLayoutEffect(() => {
    const row = rowRef.current
    const header = row?.closest<HTMLElement>('[data-panel-header]')

    if (!row || !header) {
      return
    }

    header.setAttribute('data-has-compact-nav-row', '')

    const sync = () => {
      if (header.querySelector('[data-panel-page-header]')) {
        header.setAttribute('data-has-panel-page-header', '')
      } else {
        header.removeAttribute('data-has-panel-page-header')
      }
    }

    sync()
    const observer = typeof MutationObserver === 'undefined' ? null : new MutationObserver(sync)
    observer?.observe(header, { childList: true })

    return () => {
      observer?.disconnect()
      header.removeAttribute('data-has-compact-nav-row')
      header.removeAttribute('data-has-panel-page-header')
    }
  }, [touchDrawer])

  if (!touchDrawer) {
    return null
  }

  return (
    <div className="portal-compact-nav-row" data-slot="compact-nav-row" ref={rowRef}>
      <CompactNavButton />
      {children}
    </div>
  )
}
