import type { SessionInfo } from '@/hermes'
import { forkParentId } from '@/lib/session-branch-tree'
import { findLiveSessionByIdentity, localFiledSessionIdsForProject } from '@/store/portal-projects-carried'
import {
  sessionRemovalIntersected,
  type SessionTombstoneGenerationSnapshot,
  tombstoneRowIds
} from '@/store/session-removal'

export interface PortalProjectActivity {
  /** Unix seconds of the freshest non-archived, non-removed, non-provisional session in the project, or null. */
  freshestAt: number | null
  /** Deduped session IDs belonging to the project to check against `$sessionDotStateById`. */
  liveSessionIds: readonly string[]
}

export interface NonPagedTreeEntryShape {
  failed: boolean
  loading: boolean
  previewSessions?: SessionInfo[]
  sessionCount: number
  sessionIds: string[]
  sessions: SessionInfo[] | null
}

function sameStringList(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((item, index) => item === b[index])
}

function samePreviewList(a: readonly SessionInfo[] | undefined, b: readonly SessionInfo[] | undefined): boolean {
  const left = a ?? []
  const right = b ?? []

  return (
    left.length === right.length &&
    left.every(
      (row, index) =>
        row.id === right[index].id &&
        row.last_active === right[index].last_active &&
        row.started_at === right[index].started_at &&
        row.project_id === right[index].project_id &&
        row.archived === right[index].archived
    )
  )
}

function isTombstoned(
  row: SessionInfo,
  removedNow: ReadonlySet<string>,
  removalSnapshot?: SessionTombstoneGenerationSnapshot
): boolean {
  return tombstoneRowIds(row).some(
    id => removedNow.has(id) || (removalSnapshot !== undefined && sessionRemovalIntersected(removalSnapshot, id))
  )
}

function filterPreviewRows(
  rows: readonly SessionInfo[] | null | undefined,
  tag: (row: SessionInfo) => SessionInfo,
  removedNow: ReadonlySet<string>,
  removalSnapshot?: SessionTombstoneGenerationSnapshot
): SessionInfo[] | undefined {
  if (!rows?.length) {
    return undefined
  }

  const seen = new Set<string>()
  const out: SessionInfo[] = []

  for (const raw of rows) {
    if (!raw?.id || seen.has(raw.id)) {
      continue
    }

    const row = tag(raw)

    if (isTombstoned(row, removedNow, removalSnapshot)) {
      continue
    }

    seen.add(row.id)
    out.push(row)
  }

  return out.length > 0 ? out : undefined
}

function pruneRetainedPreviewRows(
  prevRows: readonly SessionInfo[] | undefined,
  sessionIds: readonly string[],
  removedNow: ReadonlySet<string>,
  removalSnapshot?: SessionTombstoneGenerationSnapshot
): SessionInfo[] | undefined {
  if (!prevRows?.length) {
    return undefined
  }

  const allowedIds = new Set(sessionIds)
  const kept = prevRows.filter(
    row =>
      !isTombstoned(row, removedNow, removalSnapshot) &&
      tombstoneRowIds(row).some(id => Boolean(id) && allowedIds.has(id))
  )

  return kept.length > 0 ? kept : undefined
}

/** Merge a non-paged `projects.tree` node into its cached entry, preserving preview rows for unhydrated activity. */
export function mergeNonPagedPortalTreeEntry<T extends NonPagedTreeEntryShape>(params: {
  nodePreviewSessions: readonly SessionInfo[] | null | undefined
  prev: T | undefined
  removalSnapshot?: SessionTombstoneGenerationSnapshot
  removedNow: ReadonlySet<string>
  sessionCount: number
  sessionIds: string[]
  tag: (row: SessionInfo) => SessionInfo
}): { changed: boolean; entry: T; hydratedChanged: boolean } {
  const previewSessions = filterPreviewRows(
    params.nodePreviewSessions,
    params.tag,
    params.removedNow,
    params.removalSnapshot
  )

  if (!params.prev) {
    return {
      changed: true,
      entry: {
        failed: false,
        loading: false,
        ...(previewSessions ? { previewSessions } : {}),
        sessionCount: params.sessionCount,
        sessionIds: params.sessionIds,
        sessions: null
      } as T,
      hydratedChanged: false
    }
  }

  const idsChanged = !sameStringList(params.prev.sessionIds, params.sessionIds)
  const countChanged = params.prev.sessionCount !== params.sessionCount
  const nextPreview =
    params.nodePreviewSessions !== undefined
      ? previewSessions
      : pruneRetainedPreviewRows(
          params.prev.previewSessions,
          params.sessionIds,
          params.removedNow,
          params.removalSnapshot
        )
  const previewChanged = !samePreviewList(params.prev.previewSessions, nextPreview)

  if (!idsChanged && !countChanged && !previewChanged) {
    return { changed: false, entry: params.prev, hydratedChanged: false }
  }

  const { previewSessions: _droppedPreview, ...prevWithoutPreview } = params.prev

  return {
    changed: true,
    entry: {
      ...prevWithoutPreview,
      ...(nextPreview ? { previewSessions: nextPreview } : {}),
      sessionCount: params.sessionCount,
      sessionIds: params.sessionIds
    } as T,
    hydratedChanged: params.prev.sessions !== null && (idsChanged || countChanged)
  }
}

export interface ComputePortalProjectActivityParams {
  allAgentSessionsById: ReadonlyMap<string, SessionInfo>
  archivedIds: ReadonlySet<string>
  backendEntry:
    | {
        previewSessions?: SessionInfo[]
        sessionIds: string[]
        sessions: SessionInfo[] | null
        shelfSessions?: SessionInfo[]
      }
    | undefined
  excludedFromProject: (
    id: string,
    row?: Pick<SessionInfo, 'archived' | 'connection_id' | 'cwd' | 'git_repo_root' | 'id' | 'profile' | 'project_id'>
  ) => boolean
  filtering?: boolean
  filterSession?: (row: SessionInfo) => boolean
  optimisticFor: (id: string) => string | null | undefined
  project: { backend?: boolean; id: string }
  removedIds: ReadonlySet<string>
  resolveProjectForSession: (row: SessionInfo) => string | null
  searching: boolean
  sessionProject: Readonly<Record<string, string>>
  viewSessions: readonly SessionInfo[]
}

function validActivitySeconds(row: Pick<SessionInfo, 'last_active' | 'started_at'>): number | null {
  const raw = Number(row.last_active || row.started_at || 0)

  return Number.isFinite(raw) && raw > 0 ? raw : null
}

function isRemovedOrArchived(
  id: string,
  row: Pick<SessionInfo, '_lineage_ids' | '_lineage_root_id' | 'archived' | 'hidden' | 'id'> | undefined,
  removedIds: ReadonlySet<string>,
  archivedIds: ReadonlySet<string>
): boolean {
  if (removedIds.has(id) || archivedIds.has(id) || row?.archived || row?.hidden) {
    return true
  }

  if (!row) {
    return false
  }

  return tombstoneRowIds(row).some(alias => Boolean(alias) && (removedIds.has(alias) || archivedIds.has(alias)))
}

function recordRowIdentities(target: Set<string>, row: SessionInfo): void {
  for (const id of tombstoneRowIds(row)) {
    if (id) {
      target.add(id)
    }
  }
}

function upsertFresherRow(rowsById: Map<string, SessionInfo>, row: SessionInfo): void {
  const existing = rowsById.get(row.id)

  if (!existing) {
    rowsById.set(row.id, row)

    return
  }

  const nextTs = validActivitySeconds(row) ?? -1
  const prevTs = validActivitySeconds(existing) ?? -1

  if (nextTs > prevTs) {
    rowsById.set(row.id, row)
  }
}

function collectIdentitySet(rows: Iterable<SessionInfo>): Set<string> {
  const ids = new Set<string>()

  for (const row of rows) {
    for (const id of tombstoneRowIds(row)) {
      if (id) {
        ids.add(id)
      }
    }
  }

  return ids
}

function maxTimestampOf(rows: Iterable<SessionInfo>): number | null {
  let freshestAt: number | null = null

  for (const row of rows) {
    const seconds = validActivitySeconds(row)

    if (seconds !== null && (freshestAt === null || seconds > freshestAt)) {
      freshestAt = seconds
    }
  }

  return freshestAt
}

function addForkInheritedLiveRows(
  params: ComputePortalProjectActivityParams,
  rowsById: Map<string, SessionInfo>,
  rejectedIdentities: ReadonlySet<string>,
  considerRow: (row: SessionInfo, checkMembership: boolean) => void
): void {
  const knownParents = collectIdentitySet(rowsById.values())

  for (const id of params.backendEntry?.sessionIds ?? []) {
    if (
      id &&
      !rejectedIdentities.has(id) &&
      !isRemovedOrArchived(id, undefined, params.removedIds, params.archivedIds) &&
      !params.excludedFromProject(id)
    ) {
      knownParents.add(id)
    }
  }

  if (knownParents.size === 0) {
    return
  }

  for (const row of params.allAgentSessionsById.values()) {
    if (rowsById.has(row.id) || row.provisional || row.project_id === '') {
      continue
    }

    if (params.optimisticFor(row.id) !== undefined || params.resolveProjectForSession(row) !== null) {
      continue
    }

    const parentId = forkParentId(row)

    if (parentId && knownParents.has(parentId)) {
      considerRow(row, false)
    }
  }
}

function addUnhydratedCandidateIds(
  params: ComputePortalProjectActivityParams,
  rowsById: ReadonlyMap<string, SessionInfo>,
  rejectedIdentities: ReadonlySet<string>,
  liveIds: Set<string>
): void {
  const candidateIds = params.project.backend
    ? (params.backendEntry?.sessionIds ?? [])
    : localFiledSessionIdsForProject(params.sessionProject, params.project.id)

  if (candidateIds.length === 0) {
    return
  }

  const knownIdentities = collectIdentitySet(rowsById.values())

  for (const id of candidateIds) {
    if (!id || liveIds.has(id) || knownIdentities.has(id) || rejectedIdentities.has(id)) {
      continue
    }

    if (isRemovedOrArchived(id, undefined, params.removedIds, params.archivedIds)) {
      continue
    }

    const live = findLiveSessionByIdentity(params.allAgentSessionsById, id)

    if (live || params.excludedFromProject(id)) {
      continue
    }

    liveIds.add(id)
  }
}

/** Collect every active (non-archived, non-removed, non-provisional) session belonging to a project
 *  — including pinned sessions and unhydrated backend preview/shelf rows — to drive the project
 *  row's live working signal and freshest-session timestamp. */
export function computePortalProjectActivity(params: ComputePortalProjectActivityParams): PortalProjectActivity {
  const rowsById = new Map<string, SessionInfo>()
  const liveIds = new Set<string>()
  const rejectedIdentities = new Set<string>()

  const reject = (row: SessionInfo, effective?: SessionInfo): void => {
    recordRowIdentities(rejectedIdentities, row)

    if (effective && effective !== row) {
      recordRowIdentities(rejectedIdentities, effective)
    }
  }

  const considerRow = (row: SessionInfo, checkMembership: boolean): void => {
    if (!row?.id || row.provisional) {
      return
    }

    const live = findLiveSessionByIdentity(params.allAgentSessionsById, row.id)
    const effective = live ?? row

    if (
      effective.provisional ||
      isRemovedOrArchived(row.id, row, params.removedIds, params.archivedIds) ||
      isRemovedOrArchived(effective.id, effective, params.removedIds, params.archivedIds)
    ) {
      reject(row, effective)

      return
    }

    if (
      checkMembership &&
      (params.excludedFromProject(row.id, row) ||
        (effective.id !== row.id && params.excludedFromProject(effective.id, effective)))
    ) {
      reject(row, effective)

      return
    }

    if (params.filterSession && !params.filterSession(effective)) {
      reject(row, effective)

      return
    }

    upsertFresherRow(rowsById, effective)
    liveIds.add(effective.id)
  }

  for (const row of params.viewSessions) {
    considerRow(row, false)
  }

  if (params.searching) {
    return { freshestAt: maxTimestampOf(rowsById.values()), liveSessionIds: [...liveIds] }
  }

  for (const row of params.allAgentSessionsById.values()) {
    if (!rowsById.has(row.id)) {
      considerRow(row, true)
    }
  }

  const backendRows = [
    ...(params.backendEntry?.sessions ?? []),
    ...(params.backendEntry?.previewSessions ?? []),
    ...(params.backendEntry?.shelfSessions ?? [])
  ]

  for (const row of backendRows) {
    considerRow(row, true)
  }

  addForkInheritedLiveRows(params, rowsById, rejectedIdentities, considerRow)

  if (!params.filtering && !params.filterSession) {
    addUnhydratedCandidateIds(params, rowsById, rejectedIdentities, liveIds)
  }

  return { freshestAt: maxTimestampOf(rowsById.values()), liveSessionIds: [...liveIds] }
}
