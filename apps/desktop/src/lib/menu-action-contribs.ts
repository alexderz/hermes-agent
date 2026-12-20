import { useMemo } from 'react'

import { useContributions } from '@/contrib'
import type { Contribution } from '@/contrib/types'

/** Contribution area for extra actions in a project's menus (dropdown + right-click). */
export const PROJECT_MENU_ACTIONS_AREA = 'projectMenu.actions'

/** Contribution area for extra actions in a session's menus. */
export const SESSION_MENU_ACTIONS_AREA = 'sessionMenu.actions'

/** One contributed menu row. */
export interface MenuActionItem {
  disabled?: boolean
  icon?: string
  id: string
  label: string
  onSelect: () => void | Promise<void>
}

/** The project a `projectMenu.actions` contribution may act on. */
export interface ProjectMenuTarget {
  connectionId?: string
  id: string
  name: string
  path?: null | string
  profile?: string
  slug?: string
}

/** The session a `sessionMenu.actions` contribution may act on. */
export interface SessionMenuTarget {
  connectionId?: string
  cwd?: null | string
  id: string
  profile?: string
  projectId?: null | string
  title: string
}

/** Payload (`data`) of a `projectMenu.actions` contribution. */
export interface ProjectMenuActionsContribution {
  getItems: (target: ProjectMenuTarget) => readonly MenuActionItem[]
}

/** Payload (`data`) of a `sessionMenu.actions` contribution. */
export interface SessionMenuActionsContribution {
  getItems: (target: SessionMenuTarget) => readonly MenuActionItem[]
}

function normalizeId(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function normalizeLabel(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function normalizeIcon(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined
}

function wrapOnSelect(onSelect: () => void | Promise<void>): () => void {
  return () => {
    try {
      const result = onSelect()

      if (result && typeof (result as Promise<void>).then === 'function') {
        void (result as Promise<void>).catch(() => undefined)
      }
    } catch {
      // A failing plugin action must never take its menu down.
    }
  }
}

function normalizeItems(raw: unknown): MenuActionItem[] {
  if (!Array.isArray(raw)) {
    return []
  }

  const items: MenuActionItem[] = []
  const seen = new Set<string>()

  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') {
      continue
    }

    const candidate = entry as Partial<MenuActionItem>
    const id = normalizeId(candidate.id)
    const label = normalizeLabel(candidate.label)

    if (!id || !label || typeof candidate.onSelect !== 'function' || seen.has(id)) {
      continue
    }

    seen.add(id)
    const icon = normalizeIcon(candidate.icon)

    items.push({
      ...(candidate.disabled === true ? { disabled: true } : {}),
      ...(icon ? { icon } : {}),
      id,
      label,
      onSelect: wrapOnSelect(candidate.onSelect)
    })
  }

  return items
}

function extractGetItems<T>(contributions: readonly Contribution[]): Array<(target: T) => unknown> {
  const handlers: Array<(target: T) => unknown> = []

  for (const contribution of contributions) {
    const data = contribution.data as { getItems?: unknown } | undefined

    if (typeof data?.getItems === 'function') {
      handlers.push(data.getItems as (target: T) => unknown)
    }
  }

  return handlers
}

function resolveContributions<T>(contributions: readonly Contribution[], target: T): MenuActionItem[] {
  const handlers = extractGetItems<T>(contributions)

  if (handlers.length === 0) {
    return []
  }

  const items: MenuActionItem[] = []
  const seen = new Set<string>()

  for (const handler of handlers) {
    let raw: unknown

    try {
      raw = handler(target)
    } catch {
      // A broken contribution is skipped; the rest of the menu stays usable.
      continue
    }

    for (const item of normalizeItems(raw)) {
      if (seen.has(item.id)) {
        continue
      }

      seen.add(item.id)
      items.push(item)
    }
  }

  return items
}

/** Combine active `projectMenu.actions` contributions into one fail-open list. */
export function resolveProjectMenuActions(
  contributions: readonly Contribution[],
  target: ProjectMenuTarget
): MenuActionItem[] {
  return resolveContributions(contributions, target)
}

/** Combine active `sessionMenu.actions` contributions into one fail-open list. */
export function resolveSessionMenuActions(
  contributions: readonly Contribution[],
  target: SessionMenuTarget
): MenuActionItem[] {
  return resolveContributions(contributions, target)
}

/** Reactive project menu actions contributed by plugins; empty when none contribute. */
export function useProjectMenuActions(target: ProjectMenuTarget): MenuActionItem[] {
  const contributions = useContributions(PROJECT_MENU_ACTIONS_AREA)
  const { connectionId, id, name, path, profile, slug } = target

  return useMemo(
    () => resolveProjectMenuActions(contributions, { connectionId, id, name, path, profile, slug }),
    [connectionId, contributions, id, name, path, profile, slug]
  )
}

/** Reactive session menu actions contributed by plugins; empty when none contribute. */
export function useSessionMenuActions(target: SessionMenuTarget): MenuActionItem[] {
  const contributions = useContributions(SESSION_MENU_ACTIONS_AREA)
  const { connectionId, cwd, id, profile, projectId, title } = target

  return useMemo(
    () => resolveSessionMenuActions(contributions, { connectionId, cwd, id, profile, projectId, title }),
    [connectionId, contributions, cwd, id, profile, projectId, title]
  )
}
