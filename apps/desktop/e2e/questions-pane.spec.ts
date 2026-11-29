/**
 * Questions pane — the whole feature on a real gateway and a real renderer.
 *
 * One scenario walks the chain Renderer → gateway → plugin tool → SQLite
 * store → REST/SSE → pane against the mock inference server, with
 * `session-questions` enabled in the temporary sandbox profile's
 * `plugins.enabled`. A turn whose user text carries
 * `E2E_SESSION_QUESTION_REGISTER{...}` answers with a REAL
 * `session_question_register` tool call, so registration is a live turn, not a
 * route call: the tab badge, the titlebar tool and the composer stack row all
 * follow the gateway event.
 *
 * The transcript register chip is asserted too: `ClaimedToolCard` resolves the
 * claim and `RegisterChip` paints the registered ids both live and after the
 * stored-history refresh, because the history projection keeps the register
 * tool's compact id receipt. Its `Open pane` is the third opener and lands on
 * the first registered question.
 *
 * Journeys (see docs/persistent-questions/lld.md § Verify): pq-see, pq-read,
 * pq-deep, pq-stage, pq-submit, pq-settle, pq-conflict, pq-secret,
 * pq-progress, pq-narrow — plus zero console errors, zero unhandled
 * rejections, and the secret echo assertion (DOM, mock prompts, plugin route
 * traffic, store bytes).
 *
 * Prerequisite: `pnpm run build` must have been run so dist/ exists.
 */

import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

import { type ElectronApplication, type Page } from '@playwright/test'

import { composerText, readMockPrompts } from '../../../tests-js/scripts/desktop-chat-smoke'
import {
  SESSION_QUESTION_REGISTER_CLOSING,
  SESSION_QUESTION_REGISTER_TRIGGER
} from '../../../tests-js/scripts/mock-server'

import {
  buildAppEnv,
  launchDesktop,
  type MockBackendFixture,
  setupMockBackend,
  waitForAppReady
} from './fixtures'
import { stopSandboxGatewayDaemons } from './run-tmp-reaper'
import { expect, test } from './test'

// ─── Questions used by the journeys ────────────────────────────────────

const SHORT_QUESTION = 'Which cache should the E2E run read from?'
const DEEP_QUESTION = 'How should a dropped submit response be retried?'
const OPEN_QUESTION = 'What note should the follow-up turn carry?'
const DEEP_PRO = 'Pro: the same press id commits at most one batch.'
const DEEP_CON = 'Con: the press waits for a scoped read.'
const DEEP_PARAGRAPH = `Retry the same press.\n${DEEP_PRO}\n${DEEP_CON}`
const OPEN_DRAFT = 'The follow-up note stays out of this press.'

const CONFLICT_A = 'Which transport should the conflict press use?'
const CONFLICT_B = 'Which retry budget should the conflict press keep?'
const CONFLICT_A_PICK = 'Websocket'
const CONFLICT_B_PICK = 'Three attempts'

const SECRET_QUESTION = 'Which token should the protected E2E entry store?'
const SECRET_NAME = 'E2E_QPN_SECRET_TOKEN'
const SECRET_CANARY = 'canary-secret-value-94721'

const RESTART_QUESTION = 'Which draft should survive the gateway restart?'
const RESTART_DRAFT = 'Keep this draft across the restart.'

const REPO_ROOT = path.resolve(import.meta.dirname, '..', '..', '..')

const PANE_ID = 'session-questions:questions'
const PANE = '[data-testid="questions-pane"]'
const DETAIL = '[data-testid="questions-detail"]'
const OVERLAY = `[data-narrow-overlay="${PANE_ID}"]`

// ─── Console / page-error guard ────────────────────────────────────────

const consoleErrors: string[] = []
const pageErrors: string[] = []

function watchPage(page: Page): void {
  page.on('console', message => {
    if (message.type() === 'error') {
      consoleErrors.push(message.text().slice(0, 500))
    }
  })
  page.on('pageerror', error => {
    pageErrors.push(String(error).slice(0, 500))
  })
}

// ─── Locators and interactions ─────────────────────────────────────────

const composer = (page: Page) =>
  page.locator('[data-slot="composer-root"] [contenteditable="true"]').first()

const questionsTab = (page: Page) => page.locator(`[data-tree-tab="${PANE_ID}"]`)

const titlebarTool = (page: Page) => page.getByRole('button', { exact: true, name: 'Questions' })

/** The composer status-stack row. Its textContent runs "Questions3 openView ›", so match the prefix. */
const stackRow = (page: Page, count: number) =>
  page.locator('button').filter({ hasText: new RegExp(`^Questions\\s*${count} open`) })

/** The transcript register chip's receipt, live and after stored-history hydration. */
const registerChip = (page: Page, count: number) =>
  page.getByText(`Registered ${count} questions on this session`, { exact: true })

/** Click the chip's own opener; the generic tool fallback has no such button. */
async function openRegisterChip(page: Page, count: number): Promise<void> {
  const card = registerChip(page, count).last().locator('xpath=..')

  await expect(card.getByRole('button', { name: 'Open pane' })).toBeVisible({ timeout: 60_000 })
  await card.getByRole('button', { name: 'Open pane' }).click()
}

const rowFor = (page: Page, wording: string) => page.locator('li[data-question-id]', { hasText: wording })

const includeBox = (page: Page, wording: string) =>
  page.getByRole('checkbox', { name: `Include in next submit: ${wording}` })

const detail = (page: Page) => page.locator(DETAIL)

/** A stored choice card's control. The deep question's label carries its paragraph,
 *  so match the leading label rather than the whole accessible name. */
const choiceRadio = (page: Page, label: string) =>
  detail(page).getByRole('radio', { name: new RegExp(`^${label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`) })

/**
 * Tabs above a zone are `auto` by default, and `auto` gives a LONE right-side pane no
 * strip (strip-visibility.ts: two or more panes need one, unless the pane is a main tile).
 * The pane's tab and its count badge are the LLD's "Questions tab beside Files", so this
 * journey turns tabs on through the real Settings ▸ Appearance ▸ Window & layout control —
 * the same preference a user flips for a tabbed right sidebar.
 */
async function showTabsAlways(page: Page): Promise<void> {
  await page.getByRole('button', { exact: true, name: 'Open settings' }).click()
  await page.getByRole('button', { exact: true, name: 'Appearance' }).click()
  await page.getByRole('button', { exact: true, name: 'Window & layout' }).click()
  await page.getByRole('button', { exact: true, name: 'Always' }).click()

  const strip = page.getByRole('button', { exact: true, name: 'Always' })

  await expect(strip).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: 'Close settings' }).click()
  await expect(page.getByRole('button', { exact: true, name: 'Open settings' })).toBeVisible()
}

/** Front the pane from its titlebar tool: registration alone does not open it. */
async function openQuestionsPane(page: Page): Promise<void> {
  await titlebarTool(page).click()
  await page.locator(PANE).waitFor({ state: 'visible', timeout: 30_000 })
}

/** Focus the composer without scrolling the app, then type and submit. */
async function sendPrompt(page: Page, text: string): Promise<void> {
  const editor = composer(page)

  await editor.waitFor({ state: 'visible', timeout: 30_000 })
  await editor.evaluate(node => (node as HTMLElement).focus({ preventScroll: true }))
  await page.keyboard.type(text)

  await expect
    .poll(() => composerText(editor), { message: 'the composer must hold the typed prompt', timeout: 30_000 })
    .toContain(text.slice(0, 64))

  await page.keyboard.press('Enter')
  await expect
    .poll(() => composerText(editor), { message: 'the submitted prompt must clear', timeout: 60_000 })
    .toBe('')
}

/**
 * Register questions through a live turn and wait for its closing line, then for the
 * titlebar opener to carry the session's open count — the live badge is the receipt
 * that the gateway event reached this window.
 */
async function registerQuestions(
  page: Page,
  questions: Record<string, unknown>[],
  openCount: number
): Promise<void> {
  await sendPrompt(page, `${SESSION_QUESTION_REGISTER_TRIGGER}${JSON.stringify({ questions })}`)

  await page.getByText(SESSION_QUESTION_REGISTER_CLOSING).last().waitFor({ state: 'visible', timeout: 60_000 })
  await expect(titlebarTool(page)).toContainText(String(openCount), { timeout: 60_000 })
}

/** The stored id of the open question whose wording is `wording`, read off the list card. */
async function questionIdFor(page: Page, wording: string): Promise<string> {
  const card = rowFor(page, wording).first()

  await card.waitFor({ state: 'visible', timeout: 30_000 })
  const id = await card.getAttribute('data-question-id')

  if (!id) {
    throw new Error(`the list card for "${wording}" carried no data-question-id`)
  }

  return id
}

interface DesktopBridge {
  api: <T>(request: { body?: unknown; method?: string; path: string }) => Promise<T>
}

/** One authenticated plugin-route call from the renderer, through the desktop bridge. */
async function desktopApi<T>(page: Page, request: { body?: unknown; method?: string; path: string }): Promise<T> {
  return page.evaluate(async (call: { body?: unknown; method?: string; path: string }) => {
    // The preload bridge is the renderer's only gateway door (see global.d.ts).
    const desktop = window as unknown as { hermesDesktop?: DesktopBridge }
    const bridge = desktop.hermesDesktop

    if (!bridge) {
      throw new Error('the desktop bridge is unavailable')
    }

    return bridge.api<T>(call)
  }, request)
}

interface QuestionRecord {
  draft: null | string
  id: string
  question: string
  safe_receipt: null | Record<string, unknown>
  settlement_source: null | string
  state: string
}

async function fetchQuestion(page: Page, questionId: string): Promise<QuestionRecord> {
  const payload = await desktopApi<{ ok: boolean; question: QuestionRecord }>(page, {
    body: {},
    method: 'POST',
    path: `/api/plugins/session-questions/questions/${encodeURIComponent(questionId)}/get`
  })

  if (!payload?.ok || !payload.question) {
    throw new Error(`the question route answered ${JSON.stringify(payload)}`)
  }

  return payload.question
}

/**
 * Settle one open question through the plugin's OWN withdraw handler in a
 * second process on the same profile home.
 *
 * That process runs no gateway, so its `questions.withdrawn` event reaches no
 * desktop client (delivery is per process — see hermes_cli/plugin_events.py):
 * the focused viewer keeps its stale row. That is the two-viewer overlap
 * pq-conflict is about — another authority settles a question after this
 * screen staged it, and the press is refused whole.
 */
function withdrawOutsideViewer(hermesHome: string, questionId: string): void {
  const python = process.env.HERMES_DESKTOP_PYTHON

  if (!python) {
    throw new Error('HERMES_DESKTOP_PYTHON must point at the worktree venv to settle a question outside the viewer')
  }

  const script = `
import importlib.util, json, sys
from pathlib import Path

root = Path(sys.argv[1])
package = root / "plugins" / "session-questions"
spec = importlib.util.spec_from_file_location(
    "session_questions_e2e", package / "__init__.py", submodule_search_locations=[str(package)])
module = importlib.util.module_from_spec(spec)
sys.modules["session_questions_e2e"] = module
spec.loader.exec_module(module)
row = module.SessionQuestionStore().get(sys.argv[2])
if row is None:
    raise SystemExit("no such question: " + sys.argv[2])
print(module._handle_withdraw({"question_id": sys.argv[2], "source": "pane"}, session_id=row["session_id"]))
`

  // The app's own runtime environment is scrubbed: only the profile home crosses.
  const env: Record<string, string> = {}

  for (const [name, value] of Object.entries(process.env)) {
    if (value && !name.startsWith('HERMES_')) {
      env[name] = value
    }
  }

  env.HERMES_HOME = hermesHome

  const result = spawnSync(python, ['-', REPO_ROOT, questionId], { encoding: 'utf8', env, input: script })

  if (result.status !== 0) {
    throw new Error(`the second authority could not settle the question: ${result.stderr || result.stdout}`)
  }

  const line = (result.stdout ?? '').trim().split('\n').pop() ?? '{}'
  const answer = JSON.parse(line) as { error?: string; ok?: boolean }

  if (!answer.ok) {
    throw new Error(`the second authority refused the withdrawal: ${answer.error ?? line}`)
  }
}

/** Every owner input the model actually received, in arrival order. */
const ownerInputs = async (mockUrl: string): Promise<string[]> =>
  (await readMockPrompts(mockUrl)).filter(prompt => prompt.startsWith('Session questions ('))

/** The question-store bytes on disk: the database plus its WAL sidecars. */
function storeBytes(hermesHome: string): Buffer[] {
  const dir = path.join(hermesHome, 'plugin-data', 'session-questions')
  const files = ['session-questions.sqlite3', 'session-questions.sqlite3-wal', 'session-questions.sqlite3-shm']

  return files
    .map(name => path.join(dir, name))
    .filter(file => fs.existsSync(file))
    .map(file => fs.readFileSync(file))
}

const containsBytes = (buffers: Buffer[], needle: string): boolean =>
  buffers.some(buffer => buffer.includes(Buffer.from(needle, 'utf8')))

/**
 * Nothing inside `selector` may scroll sideways. Only real scroll containers count:
 * a `truncate` span clips with an ellipsis on purpose, so its scrollWidth > clientWidth
 * is the intended one-line row, not a sideways scroll.
 */
async function expectNoHorizontalOverflow(page: Page, selector: string, label: string): Promise<void> {
  const offenders = await page.locator(selector).first().evaluate(root => {
    const nodes = [root, ...root.querySelectorAll('*')]

    return nodes
      .filter(node => {
        const axis = getComputedStyle(node).overflowX

        return (axis === 'auto' || axis === 'scroll') && node.scrollWidth > node.clientWidth + 1
      })
      .map(
        node =>
          `${node.tagName.toLowerCase()}.${String(node.className).slice(0, 120)} [${(node.textContent ?? '').trim().slice(0, 60)}] ${node.scrollWidth} > ${node.clientWidth}`
      )
  })

  expect(offenders, `${label} must not scroll sideways`).toEqual([])
}

// ─── The scenario ──────────────────────────────────────────────────────

test.describe.configure({ mode: 'serial' })

test.describe('questions pane on the real chain', () => {
  test.setTimeout(420_000)

  let fixture: MockBackendFixture
  let app: ElectronApplication
  let page: Page

  test.beforeAll(async () => {
    fixture = await setupMockBackend({
      extraConfig: 'plugins:\n  enabled:\n    - session-questions\nskills:\n  creation_nudge_interval: 0\n',
      mockServer: { sessionQuestions: true }
    })
    app = fixture.app
    page = fixture.page
    watchPage(page)
    await waitForAppReady(fixture, 180_000)
  })

  test.afterAll(async () => {
    fixture?.mock.close()

    try {
      await app?.close()
    } catch {
      // Already closed by the restart step.
    }

    stopSandboxGatewayDaemons(fixture.sandbox.root, fixture.sandbox.hermesHome)
    fixture?.sandbox.cleanup()
  })

  test.beforeEach(() => {
    consoleErrors.length = 0
    pageErrors.length = 0
  })

  test.afterEach(() => {
    expect(pageErrors, 'no unhandled rejection may reach the renderer').toEqual([])
    expect(consoleErrors, 'the renderer console must stay free of errors').toEqual([])
  })

  /** Relaunch Electron against the SAME sandbox: same profile home, same userData. */
  async function relaunch(): Promise<void> {
    const relaunched = await launchDesktop(buildAppEnv(fixture.sandbox))

    app = relaunched.app
    page = relaunched.page
    watchPage(page)
    await waitForAppReady({ ...fixture, app, page }, 180_000)
  }

  test('pq-see / pq-read / pq-deep: live registration, openers, and deep reading', async () => {
    const promptsBefore = (await readMockPrompts(fixture.mockUrl)).length

    await showTabsAlways(page)

    // The tab widget is bound to the store as soon as the pane registers (a lone
    // right-side zone starts collapsed, so the label is the engine-of-truth here).
    const tab = questionsTab(page)

    await registerQuestions(page, [
      {
        explanation: 'The mock provider answers every completion; the cache only decides what the pane reads.',
        choices: ['Edge cache', 'Local cache', 'No cache'],
        question: SHORT_QUESTION,
        recommendation: 'The edge cache keeps repeat runs cold-start free.'
      },
      {
        explanation: 'A dropped response must never become a second owner input.',
        choices: ['Retry the same press', 'Drop the batch'],
        choice_explanations: [DEEP_PARAGRAPH, 'Drop the batch.\nPro: nothing is sent twice.\nCon: the staged answers are lost.'],
        question: DEEP_QUESTION
      },
      { question: OPEN_QUESTION }
    ], 3)

    // Openers: the titlebar tool, the stack row, and the tab.
    const tool = titlebarTool(page)

    await expect(tool).toBeVisible({ timeout: 30_000 })
    await expect(tool).toContainText('3')
    await expect(stackRow(page, 3)).toContainText('Questions')
    await expect(stackRow(page, 3)).toContainText('3 open')

    // The transcript chip keeps the register receipt through the settle refresh:
    // it carries the ids, not the generic tool row.
    await expect(registerChip(page, 3).last()).toBeVisible({ timeout: 60_000 })
    await expect(page.getByText('Session Question Register 3 items')).toHaveCount(0)

    await tab.waitFor({ state: 'attached', timeout: 30_000 })
    await expect(tab).toHaveAttribute('aria-label', 'Questions, 3 open')

    // Registration did not open the pane: the detail stays closed and the body stays out.
    await expect(page.locator(DETAIL)).toHaveCount(0)
    await expect(page.locator(PANE)).toBeHidden()

    // The chip's own opener reveals the pane on the first registered question.
    await openRegisterChip(page, 3)
    await page.locator(PANE).waitFor({ state: 'visible', timeout: 30_000 })
    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await expect(detail(page).getByRole('heading')).toHaveText(SHORT_QUESTION)
    await expect(detail(page).getByRole('button', { name: '← Questions (3)' })).toBeVisible()

    // Back returns to the list; the tab paints with the same count.
    await detail(page).getByRole('button', { name: '← Questions (3)' }).click()
    await expect(detail(page)).toHaveCount(0)
    await expect(page.locator('li[data-question-id]')).toHaveCount(3)
    await expect(tab).toBeVisible()
    await expect(tab).toContainText('Questions')
    await rowFor(page, SHORT_QUESTION).locator('[data-question-open]').click()

    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await expect(detail(page).getByRole('heading')).toHaveText(SHORT_QUESTION)
    await expect(detail(page).getByRole('button', { name: '← Questions (3)' })).toBeVisible()

    // pq-read: the short question reads whole, its recommendation is a suggestion, not a pick.
    const shortText = await detail(page).innerText()

    expect(shortText).toContain(SHORT_QUESTION)
    expect(shortText).toContain('The mock provider answers every completion')
    expect(shortText).toContain('Pick one')
    expect(shortText).toContain('(Recommended)')
    expect(shortText).toContain('Suggestion:')
    expect(shortText).toContain('The edge cache keeps repeat runs cold-start free.')
    expect(shortText).toContain('Other (type your own answer)')

    for (const choice of ['Edge cache', 'Local cache', 'No cache']) {
      expect(shortText).toContain(choice)
    }

    await expect(detail(page).getByRole('radio')).toHaveCount(3)

    for (const radio of await detail(page).getByRole('radio').all()) {
      await expect(radio).not.toBeChecked()
    }

    // Back returns to the list; nothing was submitted or withdrawn.
    await detail(page).getByRole('button', { name: '← Questions (3)' }).click()
    await expect(detail(page)).toHaveCount(0)
    await expect(page.locator('li[data-question-id]')).toHaveCount(3)

    // The list row stays one line: no explanation, no option paragraph.
    const deepRow = rowFor(page, DEEP_QUESTION)
    const rowLine = await deepRow.innerText()

    expect(rowLine).not.toContain('Pro:')
    expect(rowLine).not.toContain('A dropped response must never')
    const nowrap = await deepRow.locator('span.truncate').first().evaluate(node => getComputedStyle(node).whiteSpace)

    expect(nowrap).toBe('nowrap')

    // pq-deep: the same detail surface reads the per-option paragraphs whole.
    await deepRow.locator('[data-question-open]').click()
    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await expect(detail(page).getByRole('heading')).toHaveText(DEEP_QUESTION)

    const deepText = await detail(page).innerText()

    expect(deepText).toContain('A dropped response must never become a second owner input.')
    expect(deepText).toContain(DEEP_PRO)
    expect(deepText).toContain(DEEP_CON)
    // Line breaks are kept: the paragraph reads as three separate lines.
    expect(deepText).toContain(DEEP_PARAGRAPH)
    expect(deepText).toContain('Drop the batch.')

    // Escape returns to the list without submitting or withdrawing.
    await page.keyboard.press('Escape')
    await expect(detail(page)).toHaveCount(0)
    await expect(page.locator('li[data-question-id]')).toHaveCount(3)
    expect((await readMockPrompts(fixture.mockUrl)).length).toBe(promptsBefore + 2)
    expect(await ownerInputs(fixture.mockUrl)).toEqual([])
  })

  test('pq-stage / pq-submit / pq-settle: staged subset sends ONE owner input', async () => {
    const before = (await readMockPrompts(fixture.mockUrl)).length

    await openQuestionsPane(page)

    // Q1 (short): pick a choice that is NOT the recommended one.
    await rowFor(page, SHORT_QUESTION).locator('[data-question-open]').click()
    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await choiceRadio(page, 'Local cache').check()
    await detail(page).getByRole('button', { name: '← Questions (3)' }).click()

    // Q2 (deep): pick a choice.
    await rowFor(page, DEEP_QUESTION).locator('[data-question-open]').click()
    await choiceRadio(page, 'Drop the batch').check()
    await detail(page).getByRole('button', { name: '← Questions (3)' }).click()

    // The stage reached the store for both.
    await expect(rowFor(page, SHORT_QUESTION)).toContainText('Draft: Local cache')
    await expect(rowFor(page, DEEP_QUESTION)).toContainText('Draft: Drop the batch')

    // Q3 is unstaged: Include disabled with "No answer yet".
    await expect(includeBox(page, OPEN_QUESTION)).toBeDisabled()
    await expect(rowFor(page, OPEN_QUESTION)).toContainText('No answer yet')
    await expect(includeBox(page, SHORT_QUESTION)).toBeEnabled()
    await expect(includeBox(page, DEEP_QUESTION)).toBeEnabled()

    // Stage Q3 too, but deliberately leave it out of the press.
    await rowFor(page, OPEN_QUESTION).locator('[data-question-open]').click()
    await detail(page).getByPlaceholder('Type your answer…').fill(OPEN_DRAFT)
    await detail(page).getByRole('button', { name: '← Questions (3)' }).click()
    await expect(rowFor(page, OPEN_QUESTION)).toContainText(`Draft: ${OPEN_DRAFT}`)

    await includeBox(page, SHORT_QUESTION).check()
    await includeBox(page, DEEP_QUESTION).check()
    await expect(rowFor(page, OPEN_QUESTION).getByRole('checkbox')).not.toBeChecked()

    const submit = page.getByRole('button', { name: 'Submit selected (2)' })

    await expect(submit).toBeEnabled()
    await submit.click()

    // Exactly one owner input, and it carries only the two included answers.
    await expect
      .poll(async () => (await ownerInputs(fixture.mockUrl)).length, {
        message: 'one committed subset admits exactly one owner input',
        timeout: 60_000
      })
      .toBe(1)

    const [frozen] = await ownerInputs(fixture.mockUrl)

    expect(frozen).toContain('Session questions (2 answered):')
    expect(frozen).toContain(`${SHORT_QUESTION}: Local cache`)
    expect(frozen).toContain(`${DEEP_QUESTION}: Drop the batch`)
    expect(frozen).not.toContain(OPEN_QUESTION)
    expect(frozen).not.toContain(OPEN_DRAFT)
    expect(frozen).not.toContain('(Recommended)')

    // Q1/Q2 leave the list; Q3 stays open with its draft intact.
    await expect(rowFor(page, SHORT_QUESTION)).toHaveCount(0)
    await expect(rowFor(page, DEEP_QUESTION)).toHaveCount(0)
    await expect(rowFor(page, OPEN_QUESTION)).toContainText(`Draft: ${OPEN_DRAFT}`)
    await expect(questionsTab(page)).toHaveAttribute('aria-label', 'Questions, 1 open')

    // pq-settle: Withdraw settles the open question without an owner input.
    const promptsBeforeWithdraw = (await readMockPrompts(fixture.mockUrl)).length
    const openId = await questionIdFor(page, OPEN_QUESTION)

    await rowFor(page, OPEN_QUESTION).locator('[data-question-open]').click()
    await detail(page).getByRole('button', { name: 'Withdraw' }).click()

    await expect
      .poll(async () => (await fetchQuestion(page, openId)).state, {
        message: 'the Question pane withdraws on the stored record',
        timeout: 30_000
      })
      .toBe('withdrawn')
    expect((await fetchQuestion(page, openId)).settlement_source).toBe('pane')
    await expect(rowFor(page, OPEN_QUESTION)).toHaveCount(0)
    await expect
      .poll(async () => (await readMockPrompts(fixture.mockUrl)).length, { timeout: 5_000 })
      .toBe(promptsBeforeWithdraw)

    expect((await readMockPrompts(fixture.mockUrl)).length).toBeGreaterThan(before)
  })

  test('pq-conflict: an overlapping press is refused whole and names the settled question', async () => {
    await registerQuestions(page, [
      {
        choices: [CONFLICT_A_PICK, 'Long poll'],
        question: CONFLICT_A
      },
      {
        choices: [CONFLICT_B_PICK, 'One attempt'],
        question: CONFLICT_B
      }
    ], 2)

    await openQuestionsPane(page)
    await expect(page.locator('li[data-question-id]')).toHaveCount(2)

    for (const [wording, pick] of [
      [CONFLICT_A, CONFLICT_A_PICK],
      [CONFLICT_B, CONFLICT_B_PICK]
    ] as const) {
      await rowFor(page, wording).locator('[data-question-open]').click()
      await choiceRadio(page, pick).check()
      await detail(page).getByRole('button', { name: '← Questions (2)' }).click()
      await expect(rowFor(page, wording)).toContainText(`Draft: ${pick}`)
    }

    await includeBox(page, CONFLICT_A).check()
    await includeBox(page, CONFLICT_B).check()

    // Let every draft save's gateway event land (each one re-reads the list) so the
    // settle below is the ONLY write this screen has not seen when it presses.
    await page.waitForTimeout(2_500)

    // Settle C1 outside this press, through the plugin's own withdraw handler in a
    // second process: this screen never hears it, so it still stages C1 when pressed.
    const settledId = await questionIdFor(page, CONFLICT_A)

    withdrawOutsideViewer(fixture.sandbox.hermesHome, settledId)

    const promptsBefore = (await readMockPrompts(fixture.mockUrl)).length

    await page.getByRole('button', { name: 'Submit selected (2)' }).click()

    const conflict = page.getByTestId('questions-conflict')

    await conflict.waitFor({ state: 'visible', timeout: 30_000 })
    await expect(conflict).toContainText('Batch not sent — conflict')
    await expect(conflict).toContainText(CONFLICT_A)

    // No owner input for the refused press, not even for the question still open.
    await page.waitForTimeout(3_000)
    expect((await readMockPrompts(fixture.mockUrl)).length).toBe(promptsBefore)
    // The other authority really committed the settlement the press overlapped with.
    expect((await fetchQuestion(page, settledId)).state).toBe('withdrawn')

    // C2 stays open with its staged draft.
    await expect(rowFor(page, CONFLICT_B)).toContainText(`Draft: ${CONFLICT_B_PICK}`)

    // Dismiss clears the notice and changes nothing else.
    await conflict.getByRole('button', { name: 'Dismiss' }).click()
    await expect(page.getByTestId('questions-conflict')).toHaveCount(0)
    await expect(rowFor(page, CONFLICT_B)).toContainText(`Draft: ${CONFLICT_B_PICK}`)
    expect((await readMockPrompts(fixture.mockUrl)).length).toBe(promptsBefore)

    // Leave the surviving question out of the next journeys through the pane itself.
    await rowFor(page, CONFLICT_B).locator('[data-question-open]').click()
    await detail(page).getByRole('button', { name: 'Withdraw' }).click()
    await expect(rowFor(page, CONFLICT_B)).toHaveCount(0, { timeout: 30_000 })
  })

  test('pq-secret: protected entry stages a safe receipt and never echoes the value', async () => {
    await registerQuestions(page, [
      { question: SECRET_QUESTION, secret_facts: { name: SECRET_NAME }, secret_kind: 'secret_env' }
    ], 1)

    await openQuestionsPane(page)
    const secretId = await questionIdFor(page, SECRET_QUESTION)

    await rowFor(page, SECRET_QUESTION).locator('[data-question-open]').click()
    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await expect(detail(page).getByRole('heading')).toHaveText(SECRET_QUESTION)

    const detailText = await detail(page).innerText()

    expect(detailText).toContain(SECRET_NAME)
    expect(detailText).toContain('Needs protected entry')
    expect(detailText).not.toContain(SECRET_CANARY)
    // No value field exists until the native card opens.
    await expect(detail(page).getByLabel('Value')).toHaveCount(0)

    await detail(page).getByRole('button', { name: 'Enter via native protected prompt' }).click()

    const valueField = detail(page).getByLabel('Value')

    await valueField.fill(SECRET_CANARY)
    await detail(page).getByRole('button', { name: 'Save' }).click()

    // The safe receipt replaces the entry state on the still-open question.
    await expect(detail(page).getByText('Receipt ready').first()).toBeVisible({ timeout: 60_000 })
    await expect(detail(page)).toContainText('Stored as')
    await expect(detail(page)).toContainText(SECRET_NAME)

    // No owner input yet: the receipt is staged, not sent.
    expect(await ownerInputs(fixture.mockUrl)).toHaveLength(1)

    // The native save reached the profile's .env.
    const envText = fs.readFileSync(path.join(fixture.sandbox.hermesHome, '.env'), 'utf8')

    expect(envText).toContain(`${SECRET_NAME}=${SECRET_CANARY}`)

    // The echo assertion, at the moment the value is newest.
    expect(await page.evaluate(() => document.body.innerText)).not.toContain(SECRET_CANARY)
    expect(await page.evaluate(() => document.body.innerHTML)).not.toContain(SECRET_CANARY)

    const promptsBefore = (await readMockPrompts(fixture.mockUrl)).length

    await detail(page).getByRole('button', { name: 'Submit this question' }).click()

    await expect
      .poll(async () => (await ownerInputs(fixture.mockUrl)).length, { timeout: 60_000 })
      .toBe(2)

    const frozen = (await ownerInputs(fixture.mockUrl))[1]

    expect(frozen).toContain('Session questions (1 answered):')
    expect(frozen).toContain(SECRET_NAME)
    expect(frozen).not.toContain(SECRET_CANARY)

    // 1. The model never received the value; nothing after the press did either.
    for (const prompt of await readMockPrompts(fixture.mockUrl)) {
      expect(prompt).not.toContain(SECRET_CANARY)
    }

    // 2. The rendered DOM never holds it.
    expect(await page.evaluate(() => document.body.innerText)).not.toContain(SECRET_CANARY)
    expect(await page.evaluate(() => document.body.innerHTML)).not.toContain(SECRET_CANARY)

    // 3. No plugin route reply carries it. The pane's REST rides the desktop bridge
    //    (IPC to main), so the page's network events never see plugin traffic — the
    //    rows those routes answered with are the observable request/response bodies.
    const secretRow = await fetchQuestion(page, secretId)

    expect(JSON.stringify(secretRow)).not.toContain(SECRET_CANARY)
    expect(JSON.stringify(secretRow.safe_receipt)).toContain(SECRET_NAME)

    // 4. The store's own bytes never hold it.
    expect(containsBytes(storeBytes(fixture.sandbox.hermesHome), SECRET_CANARY)).toBe(false)
    expect((await readMockPrompts(fixture.mockUrl)).length).toBeGreaterThan(promptsBefore)
  })

  test('pq-progress: open questions, snapshots, and drafts survive reload and a gateway restart', async () => {
    await registerQuestions(page, [{ question: RESTART_QUESTION }, { question: 'Which colour should the restart chip use?' }], 2)

    await openQuestionsPane(page)
    await rowFor(page, RESTART_QUESTION).locator('[data-question-open]').click()
    await detail(page).getByPlaceholder('Type your answer…').fill(RESTART_DRAFT)
    await detail(page).getByRole('button', { name: '← Questions (2)' }).click()
    await expect(rowFor(page, RESTART_QUESTION)).toContainText(`Draft: ${RESTART_DRAFT}`)

    // A committed batch already exists from the earlier presses. Count owner inputs,
    // not every model prompt: background review prompts are not batch submissions.
    const committedInputs = (await ownerInputs(fixture.mockUrl)).length

    await page.reload()
    await waitForAppReady({ ...fixture, app, page }, 180_000)

    await expect(rowFor(page, RESTART_QUESTION)).toContainText(`Draft: ${RESTART_DRAFT}`, { timeout: 60_000 })
    // Include marks do not survive a reload (window memory).
    await expect(includeBox(page, RESTART_QUESTION)).not.toBeChecked()
    // The register chip survives the reload on its stored id receipt.
    await expect(registerChip(page, 2).last()).toBeVisible({ timeout: 60_000 })

    // Real gateway restart: close the app, stop the daemon, relaunch on the same sandbox.
    await app.close()
    stopSandboxGatewayDaemons(fixture.sandbox.root, fixture.sandbox.hermesHome)
    await relaunch()

    await expect(rowFor(page, RESTART_QUESTION)).toContainText(`Draft: ${RESTART_DRAFT}`, { timeout: 90_000 })
    await expect(includeBox(page, RESTART_QUESTION)).not.toBeChecked()
    await expect(rowFor(page, 'Which colour should the restart chip use?')).toBeVisible()
    // ...and it is still the chip, not the generic tool row, after the gateway restart.
    await expect(registerChip(page, 2).last()).toBeVisible({ timeout: 60_000 })
    await expect(page.getByText('Session Question Register 2 items')).toHaveCount(0)

    // The batch that already committed is not submitted a second time.
    await page.waitForTimeout(5_000)
    expect((await ownerInputs(fixture.mockUrl)).length).toBe(committedInputs)

    // No secret canary came back with the restored state.
    expect(await page.evaluate(() => document.body.innerText)).not.toContain(SECRET_CANARY)
    expect(containsBytes(storeBytes(fixture.sandbox.hermesHome), SECRET_CANARY)).toBe(false)
  })

  test('pq-narrow: the pane is the drawer at 344px, nothing overflows, composer keeps its height', async () => {
    const resized = await app.evaluate(({ BrowserWindow }, size) => {
      const win = BrowserWindow.getAllWindows()[0]

      if (!win) {
        return null
      }

      win.setMinimumSize(size.width, size.height)
      win.setSize(size.width, size.height, false)

      return win.getSize()
    }, { height: 720, width: 344 })

    expect(resized, 'the Electron window must exist').not.toBeNull()
    await page.waitForFunction(() => window.matchMedia('(max-width: 639.98px)').matches, undefined, {
      timeout: 30_000
    })

    const composerBox = page.locator('[data-slot="composer-root"]')
    const composerHeight = (await composerBox.boundingBox())?.height ?? 0

    expect(composerHeight).toBeGreaterThan(0)

    // The register chip is the opener here too: at 344px its Open pane reveals the
    // slide-over drawer directly on that first registered question's detail.
    await expect(registerChip(page, 2).last()).toBeVisible({ timeout: 60_000 })
    await expect(page.getByText('Session Question Register 2 items')).toHaveCount(0)
    await openRegisterChip(page, 2)

    const overlay = page.locator(OVERLAY)

    await overlay.waitFor({ state: 'visible', timeout: 30_000 })
    await detail(page).waitFor({ state: 'visible', timeout: 30_000 })
    await expect(detail(page).getByRole('heading')).toHaveText(RESTART_QUESTION)
    await expect(detail(page).getByRole('button', { name: '← Questions (2)' })).toBeVisible()
    await expectNoHorizontalOverflow(page, OVERLAY, 'the narrow detail')
    await expectNoHorizontalOverflow(page, DETAIL, 'the narrow register detail')
    await expectNoHorizontalOverflow(page, `${DETAIL} h2`, 'the narrow registered question text')

    // Back returns to the list inside the drawer.
    await detail(page).getByRole('button', { name: '← Questions (2)' }).click()
    await expect(detail(page)).toHaveCount(0)
    await expect(overlay).toBeVisible()
    await expect(page.locator('li[data-question-id]').first()).toBeVisible()
    await expectNoHorizontalOverflow(page, OVERLAY, 'the narrow list')
    await expectNoHorizontalOverflow(page, PANE, 'the narrow pane')

    // Reachable by keyboard: focus a row, Enter opens its detail.
    const firstRow = page.locator('[data-question-open]').first()
    const firstId = await firstRow.getAttribute('data-question-open')

    await firstRow.focus()
    await page.keyboard.press('Enter')
    await expect(detail(page)).toBeVisible()
    // The list and the detail are never on screen together.
    await expect(page.locator('[data-question-open]')).toHaveCount(0)
    await expectNoHorizontalOverflow(page, DETAIL, 'the narrow detail')
    await expectNoHorizontalOverflow(page, `${DETAIL} h2`, 'the narrow question text')

    // Enter does not submit from the detail.
    const ownerInputsBefore = (await ownerInputs(fixture.mockUrl)).length

    await page.keyboard.press('Enter')
    await page.waitForTimeout(1_000)
    expect((await ownerInputs(fixture.mockUrl)).length).toBe(ownerInputsBefore)

    // Escape returns detail → list inside the drawer, focus back on the row.
    await page.keyboard.press('Escape')
    await expect(detail(page)).toHaveCount(0)
    await expect(overlay).toBeVisible()
    await expect(page.locator('li[data-question-id]').first()).toBeVisible()

    const focused = await page.evaluate(() => {
      const node = document.activeElement

      return node instanceof HTMLElement ? node.getAttribute('data-question-open') : null
    })

    expect(focused).toBe(firstId)

    // The empty state fits too: settle both remaining questions by pointer, leaving the
    // drawer pinned. Each withdrawal empties the list by one more row.
    for (const wording of ['Which colour should the restart chip use?', RESTART_QUESTION]) {
      await rowFor(page, wording).locator('[data-question-open]').click()
      await detail(page).getByRole('button', { name: 'Withdraw' }).click()
      await expect(rowFor(page, wording)).toHaveCount(0, { timeout: 30_000 })
      await page.keyboard.press('Escape')
    }

    await expect(page.getByText('No open questions')).toBeVisible({ timeout: 30_000 })
    await expectNoHorizontalOverflow(page, OVERLAY, 'the narrow empty state')

    // Escape with the list showing closes the drawer.
    await page.keyboard.press('Escape')
    await expect(page.locator(OVERLAY)).toHaveCount(0)

    // The composer kept its height through every reveal.
    const afterHeight = (await composerBox.boundingBox())?.height ?? 0

    expect(Math.abs(afterHeight - composerHeight)).toBeLessThanOrEqual(1)
  })
})
