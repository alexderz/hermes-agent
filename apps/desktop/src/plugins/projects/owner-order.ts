/**
 * `projectSession.order` contribution absorbed from the retired session-roles
 * plugin: stably promotes `role === 'owner'` sessions to the top of their
 * project's session list. Evaluated per session profile via `rolesState.profiles`
 * so colliding ids in sibling profiles never cross, and refreshed live from
 * `plugin.projects.*` events and profile/connection switches.
 */

import type { ProjectSessionOrderContribution } from '@hermes/plugin-sdk'
import type { ReadableAtom } from 'nanostores'

import { normalizeConnectionName, normalizeProfileName, resolveProjectSessionPriority } from './roles'
import { $projectsRolesState, $projectsScopeKey } from './store'
import type { ProjectsRolesState } from './types'

export interface ProjectOwnerOrderAtoms {
  connectionId?: ReadableAtom<null | string>
  onNeedsState?: (force: boolean) => void
  profile?: ReadableAtom<string>
}

export interface ProjectOwnerOrder {
  contribution: ProjectSessionOrderContribution
  dispose: () => void
}

function readAtom<T>(atomLike: ReadableAtom<T> | undefined, fallback: T): T {
  try {
    return atomLike && typeof atomLike.get === 'function' ? atomLike.get() : fallback
  } catch {
    return fallback
  }
}

function listenAtom<T>(atomLike: ReadableAtom<T> | undefined, listener: (value: T) => void): (() => void) | null {
  if (!atomLike || typeof atomLike.listen !== 'function') {
    return null
  }

  return atomLike.listen(listener)
}

export function createProjectOwnerOrder(atoms: ProjectOwnerOrderAtoms = {}): ProjectOwnerOrder {
  const listeners = new Set<() => void>()
  let upstreamDisposers: Array<() => void> = []
  let lastNotifiedData: null | ProjectsRolesState | undefined
  let snapshotConn: string | undefined
  let snapshotProf: string | undefined
  let snapshotData: null | ProjectsRolesState | undefined
  let snapshotScope: string | undefined
  let snapshotToken = 0

  const activeProfile = () => normalizeProfileName(readAtom(atoms.profile, 'default'))
  const activeConnection = () => normalizeConnectionName(readAtom(atoms.connectionId, null))
  const currentStateData = (): null | ProjectsRolesState => $projectsRolesState.get()

  const getOrderSnapshot = () => {
    const conn = activeConnection()
    const prof = activeProfile()
    const data = currentStateData()
    const scope = $projectsScopeKey.get()

    if (conn !== snapshotConn || prof !== snapshotProf || data !== snapshotData || scope !== snapshotScope) {
      snapshotConn = conn
      snapshotProf = prof
      snapshotData = data
      snapshotScope = scope
      snapshotToken += 1
    }

    return snapshotToken
  }

  const notifyOrder = () => {
    for (const listener of [...listeners]) {
      try {
        listener()
      } catch {
        // Isolate listener errors.
      }
    }
  }

  const notifyIfDataChanged = () => {
    const nextData = currentStateData()

    if (nextData !== lastNotifiedData) {
      lastNotifiedData = nextData
      notifyOrder()
    }
  }

  const notifyScopeChange = () => {
    lastNotifiedData = currentStateData()
    notifyOrder()
    atoms.onNeedsState?.(false)
  }

  const detachUpstream = () => {
    const list = upstreamDisposers
    upstreamDisposers = []

    for (const dispose of list) {
      try {
        if (typeof dispose === 'function') {
          dispose()
        }
      } catch {
        // Ignore teardown errors.
      }
    }
  }

  const attachUpstream = () => {
    lastNotifiedData = currentStateData()
    const list: Array<() => void> = []

    list.push($projectsRolesState.listen(() => notifyIfDataChanged()))
    list.push($projectsScopeKey.listen(() => notifyOrder()))

    for (const dispose of [
      listenAtom(atoms.profile, () => notifyScopeChange()),
      listenAtom(atoms.connectionId, () => notifyScopeChange())
    ]) {
      if (dispose) {
        list.push(dispose)
      }
    }

    upstreamDisposers = list
  }

  const subscribe = (listener: () => void) => {
    if (typeof listener !== 'function') {
      return () => {}
    }

    listeners.add(listener)

    if (listeners.size === 1) {
      attachUpstream()
    }

    atoms.onNeedsState?.(false)

    return () => {
      listeners.delete(listener)

      if (listeners.size === 0) {
        detachUpstream()
      }
    }
  }

  const priority = (session: Parameters<ProjectSessionOrderContribution['priority']>[0]) => {
    const state = currentStateData()

    return resolveProjectSessionPriority(state, session, {
      activeProfile: activeProfile(),
      activeConnection: activeConnection()
    })
  }

  return {
    contribution: {
      getSnapshot: getOrderSnapshot,
      priority,
      subscribe
    },
    dispose: () => {
      listeners.clear()
      detachUpstream()
    }
  }
}
