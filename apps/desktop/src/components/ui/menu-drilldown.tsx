import * as React from 'react'

import { useI18n } from '@/i18n'

/** `'side'` keeps the desktop sideways submenu even on a compact viewport. */
export type SubmenuBehavior = 'auto' | 'side'

export interface DrillFrame {
  id: string
  label: string
}

export interface MenuDrillApi {
  enabled: boolean
  stack: DrillFrame[]
  slot: HTMLElement | null
  setSlot: (node: HTMLElement | null) => void
  register: (id: string, close: (open: boolean) => void) => () => void
  setLabel: (id: string, label: string) => void
  setTrigger: (id: string, node: HTMLElement | null) => void
  push: (id: string, parentId: string | null) => void
  closeFrom: (id: string) => void
  /** Drop a frame without closing its submenu (leaving compact, or a side opt-out). */
  dismiss: (id: string) => void
  pop: () => void
}

export const MenuCloseSessionContext = React.createContext(0)
export const DrillContext = React.createContext<MenuDrillApi | null>(null)

export function useMenuCloseSession(): [number, (open: boolean) => void] {
  const [session, setSession] = React.useState(0)
  const onOpenChange = React.useCallback((open: boolean) => {
    if (!open) {
      setSession(current => current + 1)
    }
  }, [])

  return [session, onOpenChange]
}

/** False while this pane is covered by a drilled child, so its rows leave the roving tabindex. */
export const DrillPaneActiveContext = React.createContext(true)

/** Id of the submenu whose content is rendering, or null for the root pane. */
export const DrillParentIdContext = React.createContext<string | null>(null)

export const DrillSubContext = React.createContext<{ drills: boolean; id: string } | null>(null)

export function useDrillItemDisabled(disabled?: boolean): boolean {
  const paneActive = React.useContext(DrillPaneActiveContext)

  return Boolean(disabled) || !paneActive
}

function sameFrames(left: DrillFrame[], right: DrillFrame[]): boolean {
  return (
    left.length === right.length &&
    left.every((frame, index) => frame.id === right[index]?.id && frame.label === right[index]?.label)
  )
}

function triggerLabel(node: HTMLElement | null): string {
  return (node?.textContent ?? '').replace(/\s+/g, ' ').trim()
}

export function useMenuDrill(enabled: boolean) {
  const closeSession = React.useContext(MenuCloseSessionContext)
  const [stack, setStack] = React.useState<DrillFrame[]>([])
  const [slot, setSlot] = React.useState<HTMLElement | null>(null)
  const stackRef = React.useRef(stack)
  const labelsRef = React.useRef(new Map<string, string>())
  const closersRef = React.useRef(new Map<string, (open: boolean) => void>())
  const triggersRef = React.useRef(new Map<string, HTMLElement>())
  const syncingRef = React.useRef(false)
  const pendingRootFocus = React.useRef<HTMLElement | null>(null)
  const seenCloseSession = React.useRef(closeSession)

  stackRef.current = stack

  const commit = React.useCallback((next: DrillFrame[], removed: DrillFrame[]) => {
    if (!sameFrames(stackRef.current, next)) {
      stackRef.current = next
      setStack(next)
    }

    if (removed.length === 0 || syncingRef.current) {
      return
    }

    syncingRef.current = true

    try {
      for (const frame of removed) {
        closersRef.current.get(frame.id)?.(false)
      }
    } finally {
      syncingRef.current = false
    }
  }, [])

  const dismiss = React.useCallback((id: string) => {
    const prev = stackRef.current
    const index = prev.findIndex(frame => frame.id === id)

    if (index < 0) {
      return
    }

    const next = prev.slice(0, index)
    stackRef.current = next
    setStack(next)
  }, [])

  const closeFrom = React.useCallback(
    (id: string) => {
      const prev = stackRef.current
      const index = prev.findIndex(frame => frame.id === id)

      if (index < 0) {
        return
      }

      const removed = prev.slice(index)
      const next = prev.slice(0, index)

      if (next.length === 0) {
        pendingRootFocus.current = triggersRef.current.get(id) ?? null
      }

      commit(next, removed)
    },
    [commit]
  )

  const push = React.useCallback(
    (id: string, parentId: string | null) => {
      const frame = { id, label: labelsRef.current.get(id) ?? '' }
      const prev = stackRef.current
      let next: DrillFrame[]

      if (parentId === null) {
        next = [frame]
      } else {
        const parentIndex = prev.findIndex(item => item.id === parentId)
        const base = parentIndex >= 0 ? prev.slice(0, parentIndex + 1) : []
        next = [...base.filter(item => item.id !== id), frame]
      }

      const removed = prev.filter(item => !next.some(frame => frame.id === item.id))
      commit(next, removed)
    },
    [commit]
  )

  const pop = React.useCallback(() => {
    const top = stackRef.current.at(-1)

    if (!top) {
      return
    }

    closersRef.current.get(top.id)?.(false)
  }, [])

  const api = React.useMemo<MenuDrillApi>(
    () => ({
      closeFrom,
      dismiss,
      enabled,
      pop,
      push,
      register: (id, close) => {
        closersRef.current.set(id, close)

        return () => {
          if (closersRef.current.get(id) === close) {
            closersRef.current.delete(id)
          }
        }
      },
      setLabel: (id, label) => {
        labelsRef.current.set(id, label)
        const prev = stackRef.current
        const index = prev.findIndex(frame => frame.id === id)

        if (index < 0 || prev[index]?.label === label) {
          return
        }

        const next = prev.slice()
        next[index] = { id, label }
        stackRef.current = next
        setStack(next)
      },
      setSlot,
      setTrigger: (id, node) => {
        if (node) {
          triggersRef.current.set(id, node)
          const label = triggerLabel(node)

          if (label) {
            labelsRef.current.set(id, label)
          }
        } else {
          triggersRef.current.delete(id)
        }
      },
      slot,
      stack
    }),
    [closeFrom, dismiss, enabled, pop, push, slot, stack]
  )

  React.useLayoutEffect(() => {
    if (seenCloseSession.current === closeSession) {
      return
    }

    seenCloseSession.current = closeSession
    const removed = stackRef.current

    if (removed.length === 0) {
      return
    }

    stackRef.current = []
    setStack([])
    syncingRef.current = true

    try {
      for (const frame of removed) {
        closersRef.current.get(frame.id)?.(false)
      }
    } finally {
      syncingRef.current = false
    }
  }, [closeSession])

  React.useLayoutEffect(() => {
    if (enabled || stackRef.current.length === 0) {
      return
    }

    stackRef.current = []
    setStack([])
  }, [enabled])

  React.useLayoutEffect(() => {
    if (stack.length > 0) {
      if (!enabled) {
        return
      }

      const active = document.activeElement

      if (active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement) {
        return
      }

      slot?.closest('[data-drill-pane]')?.querySelector<HTMLElement>('[data-menu-drill-back]')?.focus()

      return
    }

    const trigger = pendingRootFocus.current
    pendingRootFocus.current = null
    trigger?.focus()
  }, [enabled, slot, stack])

  const onArrowLeft = React.useCallback(
    (event: React.KeyboardEvent) => {
      if (!enabled || stackRef.current.length === 0 || event.defaultPrevented || event.key !== 'ArrowLeft') {
        return
      }

      const target = event.target

      if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
        return
      }

      event.preventDefault()
      event.stopPropagation()
      pop()
    },
    [enabled, pop]
  )

  return {
    api,
    drilled: enabled && stack.length > 0,
    onArrowLeft
  }
}

export function MenuDrillBody({
  children,
  chrome,
  enabled
}: {
  children: React.ReactNode
  chrome: React.ReactNode
  enabled: boolean
}) {
  const drill = React.useContext(DrillContext)
  const stack = drill?.stack ?? []
  const drilled = enabled && stack.length > 0

  if (!enabled || !drill) {
    return children
  }

  return (
    <>
      <div data-drill-root="" hidden={drilled ? true : undefined} inert={drilled ? true : undefined}>
        <DrillPaneActiveContext.Provider value={!drilled}>
          <DrillParentIdContext.Provider value={null}>{children}</DrillParentIdContext.Provider>
        </DrillPaneActiveContext.Provider>
      </div>
      <div data-drill-pane="" hidden={drilled ? undefined : true}>
        {drilled ? chrome : null}
        <div data-drill-slot="" ref={drill.setSlot} />
      </div>
    </>
  )
}

export function MenuDrillBack({
  Item,
  Separator,
  rowClassName
}: {
  Item: React.ElementType
  Separator: React.ElementType
  rowClassName?: string
}) {
  const drill = React.useContext(DrillContext)
  const { t } = useI18n()
  const label = drill?.stack.at(-1)?.label
  const back = t.common.back

  if (!drill || drill.stack.length === 0) {
    return null
  }

  return (
    <>
      <Item
        className={rowClassName}
        data-menu-drill-back=""
        onSelect={(event: Event) => {
          event.preventDefault()
          drill.pop()
        }}
      >
        <span className="sr-only">{back}</span>
        <span aria-hidden className="text-(--ui-text-tertiary)">
          ‹
        </span>
        <span>{label || back}</span>
      </Item>
      <Separator />
    </>
  )
}

/** Sync a submenu's open flag into the in-place stack. No-op when drilling is off. */
export function useDrillSubSync(id: string, drills: boolean, open: boolean, setOpen: (open: boolean) => void) {
  const drill = React.useContext(DrillContext)
  const parentId = React.useContext(DrillParentIdContext)
  const drillRef = React.useRef(drill)
  const setOpenRef = React.useRef(setOpen)

  drillRef.current = drill
  setOpenRef.current = setOpen

  React.useLayoutEffect(() => drill?.register(id, setOpen), [drill, id, setOpen])

  React.useLayoutEffect(() => {
    const current = drillRef.current

    if (!current?.enabled) {
      return
    }

    if (!drills) {
      current.dismiss(id)

      return
    }

    if (open) {
      current.push(id, parentId)
    } else {
      current.closeFrom(id)
    }
  }, [drills, id, open, parentId])

  return drill
}

export function useRememberSubTrigger(id: string | undefined, providedRef?: React.RefObject<HTMLDivElement | null>) {
  const drill = React.useContext(DrillContext)
  const ownRef = React.useRef<HTMLDivElement>(null)
  const triggerRef = providedRef ?? ownRef

  React.useLayoutEffect(() => {
    if (!id) {
      return
    }

    drill?.setTrigger(id, triggerRef.current)
    drill?.setLabel(id, triggerLabel(triggerRef.current))
  }, [drill, id, triggerRef])

  return triggerRef
}

export function drilledSubContentProps(props: Record<string, unknown>): Record<string, unknown> {
  const dom: Record<string, unknown> = {}

  for (const [key, value] of Object.entries(props)) {
    if (
      key === 'className' ||
      key === 'children' ||
      key === 'style' ||
      key.startsWith('data-') ||
      key.startsWith('aria-') ||
      key === 'id'
    ) {
      if (key !== 'className' && key !== 'children') {
        dom[key] = value
      }
    }
  }

  return dom
}
