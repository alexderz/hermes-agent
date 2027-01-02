import { describe, expect, it } from 'vitest'

import {
  BUILTIN_ICONS,
  COLOR_PALETTE,
  lookupAssignmentForSession,
  resolveBadge,
  resolveDotTone,
  resolveProjectSessionPriority,
  validateIconSpec
} from './roles'
import type { ProjectsRolesState } from './types'

const state: ProjectsRolesState = {
  active_segment_to_root: { 'segment-1': 'root-1' },
  assignments: {
    'root-1': { invalid_reason: null, role: 'owner', source: 'explicit' }
  },
  profiles: {
    default: {
      active_segment_to_root: { 'segment-1': 'root-1' },
      assignments: {
        'root-1': { invalid_reason: null, role: 'owner', source: 'explicit' },
        'shared-id': { invalid_reason: null, role: 'worker', source: 'explicit' }
      }
    },
    peer: {
      active_segment_to_root: { 'peer-segment': 'shared-id' },
      assignments: { 'shared-id': { invalid_reason: null, role: 'owner', source: 'explicit' } }
    }
  },
  roles: [{ name: 'owner' }]
}

describe('role glyph helpers', () => {
  it('maps dot states with project colour winning on idle and live state colours winning on active dots', () => {
    expect(resolveDotTone(undefined, null, COLOR_PALETTE.teal.icon)).toMatchObject({
      color: COLOR_PALETTE.teal.icon,
      filled: false,
      isLiveStatus: false,
      strokeWidth: '1.4'
    })
    expect(resolveDotTone('idle', '#3b82f6', COLOR_PALETTE.teal.icon)).toMatchObject({
      color: '#3b82f6',
      opacity: 0.78
    })
    expect(resolveDotTone('working', '#3b82f6', COLOR_PALETTE.teal.icon)).toMatchObject({
      color: 'var(--ui-accent)',
      filled: true,
      isLiveStatus: true,
      strokeWidth: '1.65'
    })
    expect(resolveDotTone('stalled', null, COLOR_PALETTE.teal.icon)).toMatchObject({
      filled: false,
      hubHollow: true,
      opacity: 0.62,
      strokeWidth: '1.25'
    })
    expect(resolveDotTone('draft', null, undefined)).toMatchObject({
      color: 'var(--ui-text-quaternary)',
      isLiveStatus: false,
      opacity: 1
    })
  })

  it('validates icon specs and rejects traversal or malformed geometry', () => {
    expect(validateIconSpec(BUILTIN_ICONS.owner)).toMatchObject({ color: 'teal' })
    expect(validateIconSpec({ color: 'not-a-colour', paths: ['M0 0L1 1'] })).toBeNull()
    expect(validateIconSpec({ paths: ['http://bad'] })).toBeNull()
    expect(validateIconSpec({ circles: [{ cx: 20, cy: 1, r: 1 }], paths: ['M0 0H1'] })).toBeNull()
    expect(validateIconSpec({ extra: true, paths: ['M0 0H1'] })).toBeNull()
  })

  it('resolves the active segment to its lineage root assignment', () => {
    expect(
      lookupAssignmentForSession(state, { id: 'segment-1', profile: 'default' }, { activeProfile: 'default' })
    ).toEqual(state.assignments['root-1'])
    expect(lookupAssignmentForSession(state, { id: 'missing', profile: 'default' })).toBeNull()
  })

  it('isolates profiles and supports sibling segment mappings for owner-first priority', () => {
    const defaultShared = { id: 'shared-id', profile: 'default' }
    const peerShared = { id: 'shared-id', profile: 'peer' }
    const peerSegment = { id: 'peer-segment', profile: 'peer' }

    expect(resolveProjectSessionPriority(state, defaultShared, { activeProfile: 'default' })).toBe(0)
    expect(resolveProjectSessionPriority(state, peerShared, { activeProfile: 'default' })).toBe(1)
    expect(resolveProjectSessionPriority(state, peerSegment, { activeProfile: 'peer' })).toBe(1)
    expect(resolveProjectSessionPriority(state, { id: 'other', profile: 'unknown' })).toBe(0)
  })

  it('ignores rows from another connection than the active one', () => {
    expect(
      resolveProjectSessionPriority(
        state,
        { connection_id: 'remote-1', id: 'shared-id', profile: 'peer' },
        { activeConnection: 'local' }
      )
    ).toBe(0)
    expect(
      resolveProjectSessionPriority(
        state,
        { connection_id: 'remote-1', id: 'shared-id', profile: 'peer' },
        { activeConnection: 'remote-1' }
      )
    ).toBe(1)
  })

  it('builds role badge models for valid, invalid and custom role icons', () => {
    const model = resolveBadge(state, 'root-1', { dotState: 'idle', projectColor: '#3b82f6' })

    expect(model).toMatchObject({
      ariaRole: 'img',
      iconColor: '#3b82f6',
      invalid: false,
      name: 'owner',
      tip: 'Role: owner'
    })
    expect(model?.paths).toEqual(BUILTIN_ICONS.owner.paths)

    const customState: ProjectsRolesState = {
      active_segment_to_root: {},
      assignments: {
        'custom-1': {
          invalid_reason: null,
          icon: { color: 'rose', paths: ['M0 0L4 4'], source: 'custom' },
          role: 'critic'
        }
      },
      roles: []
    }

    expect(resolveBadge(customState, 'custom-1')).toMatchObject({
      iconColor: COLOR_PALETTE.rose.icon,
      paths: ['M0 0L4 4']
    })
    expect(
      resolveBadge(
        {
          active_segment_to_root: {},
          assignments: { 'bad-1': { invalid_reason: 'missing file', role: 'critic' } },
          roles: []
        },
        'bad-1'
      )
    ).toMatchObject({ invalid: true, tip: 'Role critic invalid: missing file' })
  })
})
