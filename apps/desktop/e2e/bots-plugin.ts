import type { Page } from '@playwright/test'

const PLUGIN_DECISIONS_KEY = 'hermes.desktop.pluginDecisions.v2'

/**
 * Opt the bundled `hermes-bots` plugin in via localStorage while preserving any
 * existing plugin decisions. Returns true when the stored decision changed so
 * the caller knows to reload the renderer and let `discoverBundledPlugins()`
 * activate Bot Mode.
 */
export async function seedBotsPluginDecision(page: Page): Promise<boolean> {
  return page.evaluate(key => {
    let decisions: Record<string, boolean> = {}

    try {
      const parsed = JSON.parse(window.localStorage.getItem(key) || '{}')

      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        decisions = parsed as Record<string, boolean>
      }
    } catch {
      decisions = {}
    }

    if (decisions['hermes-bots'] === true) {
      return false
    }

    window.localStorage.setItem(key, JSON.stringify({ ...decisions, 'hermes-bots': true }))

    return true
  }, PLUGIN_DECISIONS_KEY)
}
