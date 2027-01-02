// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'

import { getSessionMessages } from '@/api/sessions'
import { noteListedSubmissions } from '@/store/admitted-submissions'

import {
  adoptPreparedSubmission,
  ENTRY_PREFIX,
  listPreparedImageDrafts,
  type PreparedSubmission,
  preparedSubmissionKey,
  preparedSubmissionSlot,
  readPreparedSubmission,
  removePreparedSubmission,
  writePreparedSubmission
} from './prepared-submissions'
import { storedJournal } from './prepared-submissions-test-utils'
import type { SubmissionDestination } from './submission-destination'

vi.mock('@/api/sessions', async original => ({
  ...(await original<object>()),
  getSessionMessages: vi.fn(async () => ({ messages: [] }))
}))

afterEach(() => {
  vi.unstubAllGlobals()
  localStorage.clear()
})

test('image recovery never offers expanded slash intent as an ordinary draft and leaves its exact journal intact', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const destination = { scopeKey: 'local::default' } as SubmissionDestination
  const attachments: PreparedSubmission['attachments'] = [
    { id: '/cache/a.png', occurrenceId: 'image-occurrence', kind: 'image', label: 'a.png' }
  ]
  const ordinary = preparedSubmissionKey('stored', destination, 'caption', attachments)
  const slash = preparedSubmissionKey('stored', destination, 'expanded skill instructions', attachments, {
    retryText: '/skill task',
    submission_id: 'skill-id'
  })

  for (const [key, text] of [
    [ordinary, 'caption'],
    [slash, 'expanded skill instructions']
  ]) {
    await writePreparedSubmission(key, {
      id: key,
      text,
      attachments,
      params: { submission_id: key },
      owner: { connectionId: 'local', profile: 'default' }
    })
  }

  noteListedSubmissions('stored', [])
  const before = storedJournal()
  expect((await listPreparedImageDrafts('stored', destination.scopeKey)).map(entry => entry.key)).toEqual([ordinary])
  expect(await listPreparedImageDrafts('another', destination.scopeKey)).toEqual([])
  expect(storedJournal()).toEqual(before)
  expect((await readPreparedSubmission(slash))?.text).toBe('expanded skill instructions')
})

test('a send the chat already holds is retired instead of offered as an image draft', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const destination = { scopeKey: 'local::default' } as SubmissionDestination
  const image: PreparedSubmission['attachments'] = [{ id: '/cache/a.png', kind: 'image', label: 'a.png' }]

  // Their windows closed before the gateway's answer: only the chat knows which of them arrived.
  for (const [id, attachments] of [['ran', image], ['waiting', image], ['text-only', []], ['never-arrived', image]] as const) {
    await writePreparedSubmission(preparedSubmissionKey('chat', destination, id, [...attachments]), {
      id, text: id, attachments: [...attachments], params: { submission_id: id }, owner: { connectionId: 'local', profile: 'default' }
    })
  }

  const row = (submission_id: string) => ({ content: submission_id, display_metadata: { submission_id }, role: 'user' })
  vi.mocked(getSessionMessages).mockResolvedValue({ messages: [row('ran'), row('text-only')] } as never)
  noteListedSubmissions('chat', ['waiting'])

  expect((await listPreparedImageDrafts('chat', destination.scopeKey)).map(draft => draft.id)).toEqual(['never-arrived'])
  expect(Object.values(storedJournal()).map(entry => entry.id)).toEqual(['never-arrived'])
})

test('a browser journal read lists the storage keys once, however many stores it reads', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const owner = { connectionId: 'local', profile: 'default' }

  for (const id of ['a', 'b', 'c']) {
    await writePreparedSubmission(id, { id, text: id, attachments: [], params: {}, owner })
  }

  await removePreparedSubmission('c', 'c')
  const key = vi.spyOn(window.localStorage, 'key')
  expect((await readPreparedSubmission('a'))?.text).toBe('a')
  expect(await readPreparedSubmission('c')).toBeUndefined()
  expect(key).toHaveBeenCalledTimes(2 * window.localStorage.length)
})

test('native preparation waits for acknowledgement and never downgrades a write failure to browser storage', async () => {
  let ack!: () => void
  const gate = new Promise<void>(resolve => {
    ack = resolve
  })
  const entry = {
    id: 'a',
    text: 'Ω\n  exact',
    attachments: [],
    params: { session_id: 'live' }
  } as unknown as PreparedSubmission
  const native = { read: vi.fn(async () => JSON.stringify({ key: entry })), update: vi.fn(() => gate) }
  vi.stubGlobal('hermesDesktop', { preparedSubmissions: native })
  let finished = false
  const writing = writePreparedSubmission('key', entry).then(() => {
    finished = true
  })
  await Promise.resolve()
  expect(finished).toBe(false)
  expect(native.update).toHaveBeenCalledWith('key', JSON.stringify(entry))
  ack()
  await writing
  expect(await readPreparedSubmission('key')).toEqual(entry)
  native.update.mockRejectedValueOnce(new Error('disk full'))
  await expect(writePreparedSubmission('key', entry)).rejects.toThrow('disk full')
  expect(localStorage.length).toBe(0)
  await removePreparedSubmission('key', 'a')
  expect(native.update).toHaveBeenLastCalledWith('key', null)
  vi.stubGlobal('hermesDesktop', undefined)
  await writePreparedSubmission('key', entry)
  expect(await readPreparedSubmission('key')).toEqual(entry)
  await removePreparedSubmission('key', 'a')
  expect(await readPreparedSubmission('key')).toBeUndefined()
})

// One browser tab: its own module instance over the origin's shared localStorage.
async function openTab() {
  vi.resetModules()

  return import('./prepared-submissions')
}

test('tabs without Web Locks never share one slash command retry record', async () => {
  // A plain-HTTP origin other than loopback: no Web Locks and no crypto.randomUUID.
  Object.defineProperty(navigator, 'locks', { configurable: true, value: undefined })
  vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
  vi.stubGlobal('hermesDesktop', undefined)
  const destination = { scopeKey: 'webapp::default' } as SubmissionDestination
  // A slash command's intent carries no submission id, so every tab builds the same one.
  const intent = preparedSubmissionKey('stored', destination, '/skill task', [], { retryText: '/skill task' })
  const owner = { connectionId: 'local', profile: 'default' }
  const entry = (id: string): PreparedSubmission => ({
    id,
    text: `expansion ${id}`,
    attachments: [],
    params: { submission_id: id },
    owner
  })

  try {
    const [tabA, tabB, tabC] = [await openTab(), await openTab(), await openTab()]
    // A and B reserve before either writes; C reserves once A's entry is in the journal.
    const [slotA, slotB] = await Promise.all([tabA.preparedSubmissionSlot(intent), tabB.preparedSubmissionSlot(intent)])
    await tabA.writePreparedSubmission(slotA, entry('a'))
    await tabB.writePreparedSubmission(slotB, entry('b'))
    const slotC = await tabC.preparedSubmissionSlot(intent)
    await tabC.writePreparedSubmission(slotC, entry('c'))

    // B and C were acknowledged. A's acknowledgement was lost: its retry still finds its own expansion.
    await tabB.removePreparedSubmission(slotB, 'b')
    await tabC.removePreparedSubmission(slotC, 'c')
    expect((await tabA.adoptPreparedSubmission(intent, 'a'))?.entry.text).toBe('expansion a')
  } finally {
    Reflect.deleteProperty(navigator, 'locks')
  }
})

test('strips multi-MB inline data URLs from screenshot attachments before writing to localStorage', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const hugeDataUrl = `data:image/png;base64,${'A'.repeat(200_000)}`
  const hugeThumbUrl = `data:image/png;base64,${'B'.repeat(40_000)}`
  const smallThumbUrl = `data:image/jpeg;base64,${'C'.repeat(256)}`
  const attachments: PreparedSubmission['attachments'] = [
    {
      id: 'shot-1',
      occurrenceId: 'occ-1',
      kind: 'image',
      label: 'screenshot.png',
      path: '/cache/images/shot-1.png',
      mime: 'image/png',
      previewUrl: hugeDataUrl,
      thumbnailUrl: hugeThumbUrl
    },
    {
      id: 'shot-2',
      occurrenceId: 'occ-2',
      kind: 'image',
      label: 'thumb.jpg',
      path: '/cache/images/shot-2.jpg',
      mime: 'image/jpeg',
      previewUrl: 'blob:https://example.test/abc',
      thumbnailUrl: smallThumbUrl
    }
  ]
  const key = preparedSubmissionKey('sess-1', destination, '', attachments, { submission_id: 'sub-1' })
  await writePreparedSubmission(key, {
    id: 'sub-1',
    owner: { connectionId: 'local', profile: 'default' },
    attachments,
    text: '',
    params: {
      session_id: 'sess-1',
      submission_id: 'sub-1',
      attachments: [{ path: '/cache/images/shot-1.png', mime: 'image/png' }]
    }
  })

  const raw = window.localStorage.getItem(ENTRY_PREFIX + key) ?? ''
  expect(raw.length).toBeLessThan(2_000)
  expect(raw).not.toContain(hugeDataUrl)
  expect(raw).not.toContain(hugeThumbUrl)

  const read = await readPreparedSubmission(key)
  expect(read?.attachments[0]).toMatchObject({
    id: 'shot-1',
    occurrenceId: 'occ-1',
    kind: 'image',
    path: '/cache/images/shot-1.png',
    mime: 'image/png'
  })
  expect(read?.attachments[0]?.previewUrl).toBeUndefined()
  expect(read?.attachments[0]?.thumbnailUrl).toBeUndefined()
  expect(read?.attachments[1]?.previewUrl).toBe('blob:https://example.test/abc')
  expect(read?.attachments[1]?.thumbnailUrl).toBe(smallThumbUrl)
  expect((await listPreparedImageDrafts('sess-1', destination.scopeKey)).map(item => item.id)).toEqual(['sub-1'])
})

function createQuotaStorage(maxChars: number): Storage {
  const backing = new Map<string, string>()
  const totalChars = () => [...backing.entries()].reduce((sum, [k, v]) => sum + k.length + v.length, 0)

  return {
    get length() {
      return backing.size
    },
    key: (index: number) => [...backing.keys()][index] ?? null,
    getItem: (key: string) => backing.get(key) ?? null,
    setItem: (key: string, value: string) => {
      const existing = backing.get(key)
      const delta = key.length + value.length - (existing !== undefined ? key.length + existing.length : 0)

      if (totalChars() + delta > maxChars) {
        throw new DOMException(`Setting the value of '${key}' exceeded the quota.`, 'QuotaExceededError')
      }

      backing.set(key, value)
    },
    removeItem: (key: string) => {
      backing.delete(key)
    },
    clear: () => {
      backing.clear()
    }
  } as unknown as Storage
}

test('evicts older preparedSubmissions.v2 entries on QuotaExceededError and retries cleanly', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const oldKey = preparedSubmissionKey('sess-old', destination, 'old large message', [])
  const newKey = preparedSubmissionKey('sess-new', destination, 'new screenshot', [])
  const oldVal = JSON.stringify({
    id: 'old-1',
    owner,
    attachments: [],
    text: 'x'.repeat(2_000),
    params: { submission_id: 'old-1' }
  })
  const quotaStorage = createQuotaStorage((ENTRY_PREFIX + oldKey).length + oldVal.length + 20)
  Object.defineProperty(window, 'localStorage', { configurable: true, value: quotaStorage })

  try {
    window.localStorage.setItem(ENTRY_PREFIX + oldKey, oldVal)

    await expect(
      writePreparedSubmission(newKey, {
        id: 'new-1',
        owner,
        attachments: [],
        text: 'new screenshot',
        params: { submission_id: 'new-1' }
      })
    ).resolves.toBeUndefined()

    expect(window.localStorage.getItem(ENTRY_PREFIX + oldKey)).toBeNull()
    expect((await readPreparedSubmission(newKey))?.id).toBe('new-1')
  } finally {
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})

test('falls back to in-memory journal without throwing when localStorage stays over quota', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const quotaStorage = createQuotaStorage(10)
  Object.defineProperty(window, 'localStorage', { configurable: true, value: quotaStorage })
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const attachments: PreparedSubmission['attachments'] = [
    {
      id: 'img-1',
      occurrenceId: 'occ-1',
      kind: 'image',
      label: 'phone.png',
      path: '/cache/images/phone.png',
      mime: 'image/png'
    }
  ]
  const key = preparedSubmissionKey('sess-quota', destination, '', attachments, { submission_id: 'sub-quota' })
  const entry: PreparedSubmission = {
    id: 'sub-quota',
    owner,
    attachments,
    text: '',
    params: { session_id: 'sess-quota', submission_id: 'sub-quota' }
  }

  const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

  try {
    await expect(writePreparedSubmission(key, entry)).resolves.toBeUndefined()
    expect(warn).toHaveBeenCalled()
    expect(await readPreparedSubmission(key)).toEqual(entry)
    expect((await adoptPreparedSubmission(key, 'sub-quota'))?.entry).toEqual(entry)
    expect((await listPreparedImageDrafts('sess-quota', destination.scopeKey)).map(item => item.id)).toEqual([
      'sub-quota'
    ])

    await removePreparedSubmission(key, 'sub-quota')
    expect(await readPreparedSubmission(key)).toBeUndefined()
  } finally {
    await removePreparedSubmission(key, 'sub-quota').catch(() => undefined)
    warn.mockRestore()
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})

test('self-heals bloated inline-image entries, orphaned tombstones, and excess stale v2 keys', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination

  // Seed one bloated pre-fix screenshot entry (> 64 KB with data: previewUrl), orphaned markers, and 30 stale entries.
  const bloatedKey = preparedSubmissionKey('sess-bloated', destination, 'old shot', [
    { id: 'old-shot', kind: 'image', label: 'old.png' }
  ])
  window.localStorage.setItem(
    ENTRY_PREFIX + bloatedKey,
    JSON.stringify({
      id: 'bloated-1',
      owner,
      attachments: [
        {
          id: 'old-shot',
          kind: 'image',
          label: 'old.png',
          path: '/cache/old.png',
          previewUrl: `data:image/png;base64,${'Z'.repeat(90_000)}`
        }
      ],
      text: 'old shot',
      params: { submission_id: 'bloated-1' }
    })
  )
  window.localStorage.setItem('hermes.desktop.preparedSubmissions.spent.v2:orphan-spent', 'dead-id')
  window.localStorage.setItem('hermes.desktop.preparedSubmissions.v1.retired:orphan-legacy', 'dead-legacy')

  for (let i = 0; i < 30; i += 1) {
    const k = preparedSubmissionKey(`sess-stale-${i}`, destination, `msg ${i}`, [])
    window.localStorage.setItem(
      ENTRY_PREFIX + k,
      JSON.stringify({
        id: `stale-${i}`,
        owner,
        attachments: [],
        text: `msg ${i}`,
        params: { submission_id: `stale-${i}` }
      })
    )
  }

  const freshKey = preparedSubmissionKey('sess-fresh', destination, 'fresh', [])
  await writePreparedSubmission(freshKey, {
    id: 'fresh-1',
    owner,
    attachments: [],
    text: 'fresh',
    params: { submission_id: 'fresh-1' }
  })

  expect(window.localStorage.getItem('hermes.desktop.preparedSubmissions.spent.v2:orphan-spent')).toBeNull()
  expect(window.localStorage.getItem('hermes.desktop.preparedSubmissions.v1.retired:orphan-legacy')).toBeNull()

  const healedBloated = window.localStorage.getItem(ENTRY_PREFIX + bloatedKey)
  if (healedBloated) {
    expect(healedBloated.length).toBeLessThan(2_000)
    expect(healedBloated).not.toContain('data:image/png;base64,')
  }

  expect(Object.keys(storedJournal()).length).toBeLessThanOrEqual(25)
  expect((await readPreparedSubmission(freshKey))?.id).toBe('fresh-1')
})

test('retiring a legacy v1 entry under quota exhaustion keeps it tombstoned instead of resurrecting it', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const backing = new Map<string, string>()
  let blockRetiredMarker = true
  const legacyKey = 'hermes.desktop.preparedSubmissions.v1'
  const legacyRetiredPrefix = 'hermes.desktop.preparedSubmissions.v1.retired:'
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const key = preparedSubmissionKey('sess-legacy', destination, 'admitted once', [])
  const legacyEntry: PreparedSubmission = {
    id: 'legacy-admitted-1',
    owner,
    attachments: [],
    text: 'admitted once',
    params: { submission_id: 'legacy-admitted-1' }
  }

  const storage = {
    get length() {
      return backing.size
    },
    key: (index: number) => [...backing.keys()][index] ?? null,
    getItem: (k: string) => backing.get(k) ?? null,
    setItem: (k: string, v: string) => {
      if (blockRetiredMarker && k.startsWith(legacyRetiredPrefix)) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError')
      }
      backing.set(k, v)
    },
    removeItem: (k: string) => {
      backing.delete(k)
    },
    clear: () => {
      backing.clear()
    }
  } as unknown as Storage

  Object.defineProperty(window, 'localStorage', { configurable: true, value: storage })
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

  try {
    window.localStorage.setItem(legacyKey, JSON.stringify({ [key]: legacyEntry }))

    // Retirement rejects when LEGACY_RETIRED_PREFIX cannot be written so clearSpent(key) is skipped.
    await expect(removePreparedSubmission(key, 'legacy-admitted-1')).rejects.toThrow('Quota exceeded')

    // The spent tombstone stays active and hides the legacy v1 entry (never resurrected!).
    expect(await readPreparedSubmission(key)).toBeUndefined()
    expect(await adoptPreparedSubmission(key, 'legacy-admitted-1')).toBeUndefined()

    // Once storage recovers, the next read finishes writing the legacy retired marker and clears spent.
    blockRetiredMarker = false
    expect(await readPreparedSubmission(key)).toBeUndefined()
    expect(window.localStorage.getItem(legacyRetiredPrefix + key)).toBe('legacy-admitted-1')
    expect(window.localStorage.getItem('hermes.desktop.preparedSubmissions.spent.v2:' + key)).toBeNull()
  } finally {
    blockRetiredMarker = false
    await removePreparedSubmission(key, 'legacy-admitted-1').catch(() => undefined)
    warn.mockRestore()
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})

test('bounds in-memory browserFallbackEntries to 25 and releases Web Locks on evicted owned entries', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const quotaStorage = createQuotaStorage(10)
  Object.defineProperty(window, 'localStorage', { configurable: true, value: quotaStorage })

  const heldLocks = new Set<string>()
  const locksMock = {
    request: (
      name: string,
      options: { ifAvailable?: boolean },
      cb: (lock: { name: string } | null) => Promise<void> | null
    ) => {
      if (options.ifAvailable && heldLocks.has(name)) {
        return Promise.resolve(cb(null))
      }
      heldLocks.add(name)
      const promise = cb({ name })

      return Promise.resolve(promise).finally(() => {
        heldLocks.delete(name)
      })
    }
  }
  Object.defineProperty(navigator, 'locks', { configurable: true, value: locksMock })

  const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const created: { id: string; key: string }[] = []

  try {
    for (let i = 0; i < 30; i += 1) {
      const intent = preparedSubmissionKey(`sess-fb-${i}`, destination, `msg ${i}`, [])
      const slot = await preparedSubmissionSlot(intent)
      const id = `fb-${i}`
      created.push({ id, key: slot })
      await writePreparedSubmission(slot, {
        id,
        owner,
        attachments: [],
        text: `msg ${i}`,
        params: { submission_id: id }
      })
    }

    // Oldest 5 fallback entries were evicted and their held Web Locks released.
    for (let i = 0; i < 5; i += 1) {
      expect(await readPreparedSubmission(created[i]!.key)).toBeUndefined()
      expect(heldLocks.has(`hermes.desktop.preparedSubmissions.v1.${created[i]!.key}`)).toBe(false)
    }

    // Most recent 25 remain readable in memory with their locks intact.
    for (let i = 5; i < 30; i += 1) {
      expect((await readPreparedSubmission(created[i]!.key))?.id).toBe(created[i]!.id)
    }
  } finally {
    for (const item of created) {
      await removePreparedSubmission(item.key, item.id).catch(() => undefined)
    }
    Reflect.deleteProperty(navigator, 'locks')
    warn.mockRestore()
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})

test('evicting an owned localStorage entry under quota demotes it to fallback and keeps its lock coherent', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const heldLocks = new Set<string>()
  const locksMock = {
    request: (
      name: string,
      options: { ifAvailable?: boolean },
      cb: (lock: { name: string } | null) => Promise<void> | null
    ) => {
      if (options.ifAvailable && heldLocks.has(name)) {
        return Promise.resolve(cb(null))
      }
      heldLocks.add(name)
      const promise = cb({ name })

      return Promise.resolve(promise).finally(() => {
        heldLocks.delete(name)
      })
    }
  }
  Object.defineProperty(navigator, 'locks', { configurable: true, value: locksMock })

  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const intent1 = preparedSubmissionKey('sess-own-1', destination, 'first owned', [])
  const intent2 = preparedSubmissionKey('sess-own-2', destination, 'second owned', [])
  const entry1: PreparedSubmission = {
    id: 'own-1',
    owner,
    attachments: [],
    text: 'a'.repeat(1_500),
    params: { submission_id: 'own-1' }
  }
  const entry2: PreparedSubmission = {
    id: 'own-2',
    owner,
    attachments: [],
    text: 'second owned',
    params: { submission_id: 'own-2' }
  }

  const quotaStorage = createQuotaStorage((ENTRY_PREFIX + intent1).length + JSON.stringify(entry1).length + 40)
  Object.defineProperty(window, 'localStorage', { configurable: true, value: quotaStorage })

  let slot1 = intent1
  let slot2 = intent2

  try {
    slot1 = await preparedSubmissionSlot(intent1)
    await writePreparedSubmission(slot1, entry1)
    expect(window.localStorage.getItem(ENTRY_PREFIX + slot1)).not.toBeNull()

    slot2 = await preparedSubmissionSlot(intent2)
    await writePreparedSubmission(slot2, entry2)

    // slot2 persisted in localStorage by evicting slot1, and slot1 was demoted into fallback memory.
    expect(window.localStorage.getItem(ENTRY_PREFIX + slot2)).not.toBeNull()
    expect(window.localStorage.getItem(ENTRY_PREFIX + slot1)).toBeNull()
    expect((await readPreparedSubmission(slot1))?.id).toBe('own-1')
    expect((await adoptPreparedSubmission(intent1, 'own-1'))?.entry.id).toBe('own-1')

    await removePreparedSubmission(slot1, 'own-1')
    expect(await readPreparedSubmission(slot1)).toBeUndefined()
    expect(heldLocks.has(`hermes.desktop.preparedSubmissions.v1.${slot1}`)).toBe(false)
  } finally {
    await removePreparedSubmission(slot1, 'own-1').catch(() => undefined)
    await removePreparedSubmission(slot2, 'own-2').catch(() => undefined)
    Reflect.deleteProperty(navigator, 'locks')
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})

test('self-healing removes a bloated >64 KB entry before rewriting so its compacted record fits on a full store', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  const realStorage = window.localStorage
  const owner = { connectionId: 'local', profile: 'default' }
  const destination = { scopeKey: '["local","default"]' } as SubmissionDestination
  const bloatedKey = preparedSubmissionKey('sess-full', destination, 'shot', [
    { id: 'shot-1', kind: 'image', label: 'shot.png' }
  ])
  const bloatedVal = JSON.stringify({
    id: 'full-1',
    owner,
    attachments: [
      {
        id: 'shot-1',
        kind: 'image',
        label: 'shot.png',
        path: '/cache/shot.png',
        previewUrl: `data:image/png;base64,${'Q'.repeat(80_000)}`
      }
    ],
    text: 'shot',
    params: { submission_id: 'full-1' }
  })
  // Budget barely holds the bloated entry; an in-place rewrite without deleting first would exceed quota.
  const quotaStorage = createQuotaStorage((ENTRY_PREFIX + bloatedKey).length + bloatedVal.length + 10)
  Object.defineProperty(window, 'localStorage', { configurable: true, value: quotaStorage })

  try {
    window.localStorage.setItem(ENTRY_PREFIX + bloatedKey, bloatedVal)

    const nextKey = preparedSubmissionKey('sess-next', destination, 'hi', [])
    await writePreparedSubmission(nextKey, {
      id: 'next-1',
      owner,
      attachments: [],
      text: 'hi',
      params: { submission_id: 'next-1' }
    })

    // Bloated entry survived in compacted form AND the new entry also fit!
    const healed = window.localStorage.getItem(ENTRY_PREFIX + bloatedKey)
    expect(healed).not.toBeNull()
    expect(healed!.length).toBeLessThan(1_000)
    expect((await readPreparedSubmission(bloatedKey))?.id).toBe('full-1')
    expect((await readPreparedSubmission(nextKey))?.id).toBe('next-1')
  } finally {
    Object.defineProperty(window, 'localStorage', { configurable: true, value: realStorage })
  }
})
