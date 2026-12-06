import { describe, expect, it } from 'vitest'

import { groupOutlineByDay, mergeOutline, outlinePath } from './outline-sheet'

describe('outline sheet data', () => {
  it('requests newest prompts and compaction marks, then older pages by cursor', () => {
    expect(outlinePath()).toContain('order=latest')
    expect(outlinePath()).toContain('limit=200')
    expect(outlinePath()).toContain('include_compactions=true')
    expect(outlinePath(80)).toContain('before_row_id=80')
  })

  it('merges prompts and compaction boundaries newest-first without duplicates', () => {
    const merged = mergeOutline([
      {
        entries: [{ row_id: 9, preview: 'new ask', timestamp: 200 }],
        compactions: [{ row_id: 8, preview: 'summary', timestamp: 180, compacted_messages: 3 }],
        pagination: { has_more: true, next_cursor: 7 }
      },
      {
        entries: [{ row_id: 4, preview: 'old ask', timestamp: 100 }],
        compactions: [{ row_id: 8, preview: 'summary', timestamp: 180, compacted_messages: 3 }],
        pagination: { has_more: false, next_cursor: null }
      }
    ])
    expect(merged.entries.map(entry => `${entry.kind}:${entry.rowId}`)).toEqual(['prompt:9', 'compaction:8', 'prompt:4'])
    expect(merged.hasMore).toBe(false)
    const groups = groupOutlineByDay(merged.entries, new Date(2026, 11, 6))
    expect(groups.length).toBeGreaterThan(0)
  })
})
