/**
 * Whether the composer shows the repository/branch bar above the chat input.
 *
 * On by default: the status stack's base row shows the current folder, git
 * branch, pull request and diff summary, and keeps its worktree probes active.
 * Off unmounts that row and drawer, hides the idle status grip when nothing
 * else is stacked, and skips its git/PR probes so the composer stays quiet.
 */

import { Codecs, persistentAtom } from '@/lib/persisted'

const KEY = 'hermes.desktop.composerRepoBar.v1'

export const $composerRepoBar = persistentAtom(KEY, true, Codecs.bool)

export function setComposerRepoBar(enabled: boolean): void {
  $composerRepoBar.set(enabled)
}
