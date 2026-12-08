import { describe, expect, it } from 'vitest'

import { resolveModelPickerOwner } from './model-picker-owner'

describe('resolveModelPickerOwner', () => {
  it('keeps an active-A focused-B picker on the focused tile owner', () => {
    expect(
      resolveModelPickerOwner({
        ambientConnectionId: 'connection-a',
        ambientProfile: 'profile-a',
        focusedStoredSessionId: 'stored-b',
        selectedStoredSessionId: 'stored-a',
        sessionTiles: [
          {
            ownerRoute: {
              connectionId: 'connection-b',
              profile: 'desktop-b',
              targetProfile: 'backend-b'
            },
            storedSessionId: 'stored-b'
          }
        ]
      })
    ).toEqual({
      connectionId: 'connection-b',
      profile: 'backend-b',
      route: {
        connectionId: 'connection-b',
        profile: 'desktop-b',
        targetProfile: 'backend-b'
      }
    })
  })

  it('uses the ambient owner when the primary session is focused', () => {
    expect(
      resolveModelPickerOwner({
        ambientConnectionId: 'connection-a',
        ambientProfile: 'profile-a',
        focusedStoredSessionId: 'stored-a',
        selectedStoredSessionId: 'stored-a',
        sessionTiles: []
      })
    ).toEqual({ connectionId: 'connection-a', profile: 'profile-a', route: undefined })
  })

  it('recognizes a focused tile with a legacy profile-only owner', () => {
    expect(
      resolveModelPickerOwner({
        ambientConnectionId: 'local',
        ambientProfile: 'default',
        focusedStoredSessionId: 'stored-work',
        selectedStoredSessionId: 'stored-default',
        sessionTiles: [{ ownerProfile: 'work', storedSessionId: 'stored-work' }]
      })
    ).toEqual({
      connectionId: undefined,
      ownerScope: 'work',
      profile: 'work',
      route: undefined
    })
  })

  it('recognizes a retargeted primary blank draft (routed and legacy)', () => {
    expect(
      resolveModelPickerOwner({
        ambientConnectionId: 'local',
        ambientProfile: 'default',
        focusedStoredSessionId: null,
        primaryDraftProfile: 'work',
        primaryDraftRoute: { connectionId: 'local', profile: 'work' },
        selectedStoredSessionId: null,
        sessionTiles: []
      })
    ).toEqual({
      connectionId: 'local',
      isolatedDraft: true,
      ownerScope: { connectionId: 'local', profile: 'work' },
      profile: 'work',
      route: { connectionId: 'local', profile: 'work' }
    })

    expect(
      resolveModelPickerOwner({
        ambientConnectionId: undefined,
        ambientProfile: 'default',
        focusedStoredSessionId: null,
        primaryDraftProfile: 'work',
        primaryDraftRoute: null,
        selectedStoredSessionId: null,
        sessionTiles: []
      })
    ).toEqual({
      connectionId: undefined,
      isolatedDraft: true,
      ownerScope: 'work',
      profile: 'work',
      route: undefined
    })
  })

  it('recognizes a live cross-profile primary session (routed and bare profile)', () => {
    expect(
      resolveModelPickerOwner({
        ambientConnectionId: 'local',
        ambientProfile: 'default',
        focusedStoredSessionId: 'stored-work',
        primaryLiveOwner: { connectionId: 'local', profile: 'work' },
        selectedStoredSessionId: 'stored-work',
        sessionTiles: []
      })
    ).toEqual({
      connectionId: 'local',
      ownerScope: { connectionId: 'local', profile: 'work' },
      profile: 'work',
      route: { connectionId: 'local', profile: 'work' }
    })

    expect(
      resolveModelPickerOwner({
        ambientConnectionId: undefined,
        ambientProfile: 'default',
        focusedStoredSessionId: 'stored-work',
        primaryLiveOwner: 'work',
        selectedStoredSessionId: 'stored-work',
        sessionTiles: []
      })
    ).toEqual({
      connectionId: undefined,
      ownerScope: 'work',
      profile: 'work',
      route: undefined
    })
  })
})
