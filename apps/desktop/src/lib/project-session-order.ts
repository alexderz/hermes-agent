import { useEffect, useMemo, useRef, useState } from 'react'

import { useContributions } from '@/contrib'
import type { Contribution } from '@/contrib/types'
import type { SessionInfo } from '@/hermes'
import type { SidebarSessionEntry } from '@/lib/session-branch-tree'

/** Contribution area for promoting sessions within a project list (never Pinned or flat lists). */
export const PROJECT_SESSION_ORDER_AREA = 'projectSession.order'

/** Minimal session identity fields a project-order contribution may inspect. */
export type ProjectSessionPriorityTarget = Pick<
  SessionInfo,
  '_lineage_ids' | '_lineage_root_id' | 'connection_id' | 'id' | 'profile'
>

/** Numeric sort priority for a session within a project (higher sorts first; 0 = normal). */
export type ProjectSessionPriority = (session: SessionInfo) => number

/** Payload (`data`) of a `projectSession.order` contribution. */
export interface ProjectSessionOrderContribution {
  /** Optional snapshot token compared between render and effect to close mount torn-read races. */
  getSnapshot?: () => unknown
  /** Return a finite priority for a session within a project (higher sorts first; 0 = normal). */
  priority: (session: ProjectSessionPriorityTarget) => number
  /** Optional external subscription so project lists re-sort when plugin metadata loads or changes. */
  subscribe?: (listener: () => void) => () => void
}

function safeSnapshot(getSnapshot?: () => unknown): unknown {
  if (!getSnapshot) {
    return undefined
  }

  try {
    return getSnapshot()
  } catch {
    return undefined
  }
}

function safePriority(priority: ProjectSessionPriority, session: SessionInfo): number {
  try {
    const score = priority(session)

    return typeof score === 'number' && Number.isFinite(score) ? score : 0
  } catch {
    return 0
  }
}

function extractOrderContributions(contributions: readonly Contribution[]): ProjectSessionOrderContribution[] {
  const valid: ProjectSessionOrderContribution[] = []

  for (const contribution of contributions) {
    const data = contribution.data as Partial<ProjectSessionOrderContribution> | undefined

    if (typeof data?.priority === 'function') {
      valid.push({
        ...(typeof data.getSnapshot === 'function' ? { getSnapshot: data.getSnapshot } : {}),
        priority: data.priority,
        ...(typeof data.subscribe === 'function' ? { subscribe: data.subscribe } : {})
      })
    }
  }

  return valid
}

/** Combine active `projectSession.order` contributions into one fail-open priority function. */
export function resolveProjectSessionPriority(
  contributions: readonly Contribution[]
): ProjectSessionPriority | undefined {
  const active = extractOrderContributions(contributions)

  if (active.length === 0) {
    return undefined
  }

  return (session: SessionInfo): number => {
    let best = 0
    let hasValue = false

    for (const entry of active) {
      const score = safePriority(entry.priority, session)

      best = hasValue ? Math.max(best, score) : score
      hasValue = true
    }

    return hasValue ? best : 0
  }
}

/** Reactive project-session priority resolver backed by `projectSession.order` plugin contributions. */
export function useProjectSessionPriority(): ProjectSessionPriority | undefined {
  const contributions = useContributions(PROJECT_SESSION_ORDER_AREA)
  const active = useMemo(() => extractOrderContributions(contributions), [contributions])
  const [version, setVersion] = useState(0)
  const renderSnapshotsRef = useRef<unknown[]>([])
  renderSnapshotsRef.current = active.map(entry => safeSnapshot(entry.getSnapshot))

  useEffect(() => {
    if (active.length === 0) {
      return
    }

    let mounted = true
    const bump = () => {
      if (mounted) {
        setVersion(current => current + 1)
      }
    }

    const disposers: (() => void)[] = []

    for (const entry of active) {
      if (!entry.subscribe) {
        continue
      }

      try {
        const dispose = entry.subscribe(bump)

        if (typeof dispose === 'function') {
          disposers.push(dispose)
        }
      } catch {
        // A failing plugin subscription must never break sidebar rendering.
      }
    }

    // Reconcile any snapshot change that landed between render and effect subscription.
    const rendered = renderSnapshotsRef.current

    if (
      active.some((entry, index) => entry.getSnapshot && !Object.is(safeSnapshot(entry.getSnapshot), rendered[index]))
    ) {
      bump()
    }

    return () => {
      mounted = false

      for (const dispose of disposers) {
        try {
          dispose()
        } catch {
          // Ignore plugin teardown failures.
        }
      }
    }
  }, [active])

  return useMemo(() => {
    void version

    return resolveProjectSessionPriority(contributions)
  }, [contributions, version])
}

/** Stable promotion after the existing ordering, never a replacement for it. */
export function prioritizeProjectSessions<T extends SessionInfo>(
  rows: readonly T[],
  priority?: ProjectSessionPriority
): T[] {
  if (!priority || rows.length < 2) {
    return rows as T[]
  }

  const scores = rows.map(row => safePriority(priority, row))
  let ordered = true

  for (let i = 1; i < scores.length; i += 1) {
    if (scores[i - 1] < scores[i]) {
      ordered = false
      break
    }
  }

  if (ordered) {
    return rows as T[]
  }

  return rows
    .map((_, index) => index)
    .sort((a, b) => scores[b] - scores[a] || a - b)
    .map(index => rows[index])
}

/** Split leading promoted root clusters (and their nested branches) from regular date-grouped entries. */
export function partitionPrioritizedEntries(
  entries: readonly SidebarSessionEntry[],
  priority?: ProjectSessionPriority
): { promoted: SidebarSessionEntry[]; regular: SidebarSessionEntry[] } {
  if (!priority || entries.length === 0) {
    return { promoted: [], regular: entries as SidebarSessionEntry[] }
  }

  let splitAt = 0
  let inPromotedCluster = false

  for (let i = 0; i < entries.length; i += 1) {
    const entry = entries[i]

    if (entry.branchStem) {
      if (!inPromotedCluster) {
        break
      }

      splitAt = i + 1
      continue
    }

    if (safePriority(priority, entry.session) > 0) {
      inPromotedCluster = true
      splitAt = i + 1
    } else {
      break
    }
  }

  if (splitAt === 0) {
    return { promoted: [], regular: entries as SidebarSessionEntry[] }
  }

  return {
    promoted: entries.slice(0, splitAt),
    regular: entries.slice(splitAt)
  }
}
