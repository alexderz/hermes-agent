import type { Page } from '@playwright/test'

const PLUGIN_DECISIONS_KEY = 'hermes.desktop.pluginDecisions.v2'
const BOTS_DEFAULT_OFF_MIGRATION_KEY = 'hermes.desktop.pluginDecisions.botsDefaultOffMigrated.v1'

/**
 * Opt the bundled `hermes-bots` plugin in via localStorage while preserving any
 * existing plugin decisions and marking the default-off migration as complete.
 * Returns true when the stored decision or migration marker changed so the
 * caller knows to reload the renderer and let `discoverBundledPlugins()`
 * activate Bot Mode.
 */
export async function seedBotsPluginDecision(page: Page): Promise<boolean> {
  return page.evaluate(
    ({ decisionsKey, migrationKey }) => {
      let decisions: Record<string, boolean> = {}

      try {
        const parsed = JSON.parse(window.localStorage.getItem(decisionsKey) || '{}')

        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          decisions = parsed as Record<string, boolean>
        }
      } catch {
        decisions = {}
      }

      const alreadyEnabled = decisions['hermes-bots'] === true
      const alreadyMigrated = window.localStorage.getItem(migrationKey) === '1'

      if (alreadyEnabled && alreadyMigrated) {
        return false
      }

      if (!alreadyEnabled) {
        window.localStorage.setItem(decisionsKey, JSON.stringify({ ...decisions, 'hermes-bots': true }))
      }

      if (!alreadyMigrated) {
        window.localStorage.setItem(migrationKey, '1')
      }

      return true
    },
    { decisionsKey: PLUGIN_DECISIONS_KEY, migrationKey: BOTS_DEFAULT_OFF_MIGRATION_KEY }
  )
}
