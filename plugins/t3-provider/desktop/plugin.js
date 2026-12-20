// Desktop half of the bundled t3-provider plugin: adds project/session menu actions that
// sync Hermes projects and open chats in T3 Code through the plugin's own REST namespace.
import {
  PROJECT_MENU_ACTIONS_AREA,
  SESSION_MENU_ACTIONS_AREA,
  host,
  openExternalLink,
  writeClipboardText
} from '@hermes/plugin-sdk'

function normalizeProfile(profile) {
  return typeof profile === 'string' && profile.trim() ? profile.trim() : 'default'
}

function normalizeConnection(connectionId) {
  return typeof connectionId === 'string' && connectionId.trim() ? connectionId.trim() : 'default'
}

function profileScopeKey(target) {
  const connection = normalizeConnection(target && target.connectionId)
  const profile = normalizeProfile(target && target.profile)
  return `${connection}::${profile}`
}

function nonEmptyString(value) {
  return typeof value === 'string' && value.trim() ? value.trim() : ''
}

function countOf(value) {
  if (Array.isArray(value)) return value.length
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) return Math.floor(value)
  return 0
}

function errorText(error) {
  if (!error) return ''
  if (typeof error === 'string') return error
  if (typeof error !== 'object') return String(error)
  const parts = []
  if (typeof error.message === 'string') parts.push(error.message)
  for (const key of ['detail', 'body', 'data', 'error']) {
    const value = error[key]
    if (typeof value === 'string') {
      parts.push(value)
    } else if (value && typeof value === 'object') {
      try {
        parts.push(JSON.stringify(value))
      } catch {
        // Ignore an unserialisable error payload.
      }
    }
  }
  return parts.join(' ')
}

function errorStatus(error) {
  if (!error || typeof error !== 'object') return 0
  for (const key of ['statusCode', 'status']) {
    const value = error[key]
    if (Number.isInteger(value) && value >= 100 && value < 600) return value
  }
  const match = /^\s*(403|404)\b/.exec(errorText(error))
  return match ? Number(match[1]) : 0
}

function isPluginDisabledError(error) {
  const status = errorStatus(error)
  if (status !== 403 && status !== 404) return false
  return /plugin_disabled/i.test(errorText(error))
}

function openUrl(url) {
  const target = nonEmptyString(url)
  if (!target) return
  try {
    const result = openExternalLink(target)
    if (result && typeof result.catch === 'function') {
      result.catch(() => undefined)
    }
  } catch {
    // Opening the external link is best-effort.
  }
}

function openAction(url) {
  const target = nonEmptyString(url)
  if (!target) return undefined
  return { label: 'Open T3', onClick: () => openUrl(target) }
}

async function copyHandoff(text) {
  try {
    await writeClipboardText(text)
    host.notify({ durationMs: 2_000, kind: 'success', message: 'Copied handoff prompt.' })
  } catch (error) {
    host.notifyError(error, 'Could not copy handoff prompt.')
  }
}

function copyAction(prompt) {
  if (typeof prompt !== 'string' || !prompt.trim()) return undefined
  return { label: 'Copy handoff', onClick: () => void copyHandoff(prompt) }
}

function sessionCounts(sessions) {
  if (Array.isArray(sessions)) {
    let created = 0
    let reused = 0
    for (const entry of sessions) {
      if (entry && typeof entry === 'object' && (entry.reused === true || entry.status === 'reused')) {
        reused += 1
      } else {
        created += 1
      }
    }
    return { created, reused, total: sessions.length }
  }
  if (!sessions || typeof sessions !== 'object') {
    return { created: 0, reused: 0, total: 0 }
  }
  const created = countOf(sessions.created)
  const reused = countOf(sessions.reused)
  const total = countOf(sessions.total) || created + reused
  return { created, reused, total }
}

function syncMessage(target, result, withSessions) {
  const title = nonEmptyString(result.title) || nonEmptyString(target.name) || target.id
  const hostAlias = nonEmptyString(result.host)
  const details = [result.created ? 'created' : 'updated']
  const added = countOf(result.tracked_folders_added)
  const skipped = countOf(result.skipped_folders)
  if (added > 0) details.push(`${added} folder${added === 1 ? '' : 's'} added`)
  if (skipped > 0) details.push(`${skipped} skipped`)
  if (withSessions) {
    const counts = sessionCounts(result.sessions)
    if (counts.total > 0) {
      const breakdown = []
      if (counts.created > 0) breakdown.push(`${counts.created} new`)
      if (counts.reused > 0) breakdown.push(`${counts.reused} reused`)
      const suffix = breakdown.length > 0 ? ` (${breakdown.join(', ')})` : ''
      details.push(`${counts.total} chat${counts.total === 1 ? '' : 's'}${suffix}`)
    }
  }
  const where = hostAlias ? ` to ${hostAlias}` : ''
  return `Synced ${title}${where}: ${details.join(', ')}.`
}

function openSessionMessage(target, result) {
  const title =
    nonEmptyString(result.thread_title) ||
    nonEmptyString(result.project_title) ||
    nonEmptyString(target.title) ||
    'session'
  const hostAlias = nonEmptyString(result.host)
  const where = hostAlias ? ` on ${hostAlias}` : ''
  const reused = result.reused === true ? ' (existing thread)' : ''
  return `Opened ${title} in T3${where}${reused}.`
}

function handleFailure(error, state, scopeKey, fallback) {
  if (isPluginDisabledError(error)) {
    state.disabledProfiles.add(scopeKey)
    host.notify({
      detail: 'Enable the T3 Code plugin for this profile to use these actions.',
      kind: 'info',
      message: 'T3 Code is disabled for this profile.'
    })
    return
  }
  host.notifyError(error, fallback)
}

async function runSyncProject(ctx, target, withSessions, state) {
  const scopeKey = profileScopeKey(target)
  const body = withSessions ? { project_id: target.id, with_sessions: true } : { project_id: target.id }
  try {
    const result = await ctx.rest('/sync-project', {
      body,
      connectionId: target.connectionId,
      method: 'POST',
      profile: target.profile
    })
    const action = openAction(result && result.url)
    host.notify({
      kind: 'success',
      message: syncMessage(target, result || {}, withSessions),
      ...(action ? { action } : {})
    })
  } catch (error) {
    const fallback = withSessions ? 'Could not sync project and chats to T3.' : 'Could not sync project to T3.'
    handleFailure(error, state, scopeKey, fallback)
  }
}

async function runOpenSession(ctx, target, state) {
  const scopeKey = profileScopeKey(target)
  try {
    const result = await ctx.rest('/open-session', {
      body: { seed_history: true, session_id: target.id },
      connectionId: target.connectionId,
      method: 'POST',
      profile: target.profile
    })
    const opened = result || {}
    if (nonEmptyString(opened.url)) openUrl(opened.url)
    const action = openAction(opened.url)
    const secondaryAction = copyAction(opened.handoff_prompt)
    host.notify({
      kind: 'success',
      message: openSessionMessage(target, opened),
      ...(action ? { action } : {}),
      ...(secondaryAction ? { secondaryAction } : {})
    })
  } catch (error) {
    handleFailure(error, state, scopeKey, 'Could not open session in T3.')
  }
}

function canContribute(target, disabledProfiles) {
  if (!target || !nonEmptyString(target.id)) return false
  return !disabledProfiles.has(profileScopeKey(target))
}

const plugin = {
  id: 't3-provider',
  name: 'T3 Code',
  description: 'Sync Hermes projects and open sessions in T3 Code.',
  defaultEnabled: true,
  register(ctx) {
    const state = { disabledProfiles: new Set() }

    if (typeof ctx.onDispose === 'function') {
      ctx.onDispose(() => {
        state.disabledProfiles.clear()
      })
    }

    ctx.register({
      id: 't3-provider.project-actions',
      area: PROJECT_MENU_ACTIONS_AREA,
      data: {
        getItems(target) {
          if (!canContribute(target, state.disabledProfiles)) return []
          return [
            {
              id: 't3-provider.sync-project',
              label: 'Sync to T3',
              icon: 'sync',
              onSelect: () => runSyncProject(ctx, target, false, state)
            },
            {
              id: 't3-provider.sync-project-with-sessions',
              label: 'Sync to T3 (+ active chats)',
              icon: 'repo-sync',
              onSelect: () => runSyncProject(ctx, target, true, state)
            }
          ]
        }
      }
    })

    ctx.register({
      id: 't3-provider.session-actions',
      area: SESSION_MENU_ACTIONS_AREA,
      data: {
        getItems(target) {
          if (!canContribute(target, state.disabledProfiles)) return []
          return [
            {
              id: 't3-provider.open-session',
              label: 'Open in T3',
              icon: 'link-external',
              onSelect: () => runOpenSession(ctx, target, state)
            }
          ]
        }
      }
    })
  }
}

export default plugin
