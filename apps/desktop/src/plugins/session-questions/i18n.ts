/**
 * Plugin-scoped copy for the Questions pane. Core `i18n/en.ts` stays untouched:
 * every string the pane, its openers, and its status words paint lives here, so
 * the plugin is one self-contained translation unit.
 */

import type { StatusView } from './store'

export const text = {
  allPage: {
    archived: 'Archived',
    backToAll: '← All questions',
    emptyBody: 'Open questions from every Hermes session appear here, grouped by project and session.',
    emptyTitle: 'No open questions',
    nav: 'Questions',
    noMatchesBody: 'Try a different filter or clear the search box.',
    noMatchesTitle: 'No matching questions',
    noProject: 'No project',
    openChat: 'Open chat',
    pinned: 'Pinned',
    refresh: 'Refresh',
    searchPlaceholder: 'Filter projects, sessions, or questions…',
    sendAndNext: 'Send & Next',
    sendAndNextCount: (count: number) => `Send & Next (${count})`,
    sendAndOpen: 'Send & Open',
    sendAndOpenCount: (count: number) => `Send & Open (${count})`,
    sendAndStay: 'Send & Stay',
    sendAndStayCount: (count: number) => `Send & Stay (${count})`,
    sortNewest: 'Newest',
    sortProject: 'Project (A–Z)',
    submitHelperNext: 'Send & Next sends and opens the next question. Send & Open sends and jumps to that chat.',
    submitHelperStay: 'Send & Stay sends and keeps you here. Send & Open sends and jumps to that chat.',
    summary: (questions: number, sessions: number) =>
      `${questions} open ${questions === 1 ? 'question' : 'questions'} across ${sessions} ${sessions === 1 ? 'session' : 'sessions'}`,
    title: 'All Questions',
    untitledSession: (id: string) => `Session ${id.slice(0, 12)}`
  },
  badge: (open: number) => `Questions, ${open} open`,
  chip: {
    open: 'Open pane',
    registered: (count: number) => `Registered ${count} questions on this session`
  },
  detail: {
    back: (open: number) => `← Questions (${open})`,
    backAction: 'Back',
    backToList: 'Back to list',
    chatSettlement: 'Answering in chat leaves this open until the model resolves it.',
    explanation: 'Explanation',
    freeText: 'Type your answer…',
    include: 'Include in batch',
    multiHint: 'Select all that apply',
    nextAction: 'Next',
    noAnswer: 'No answer yet',
    other: 'Other (type your own answer)',
    pickOne: 'Pick one',
    saveAndSend: 'Save & Send',
    saveAndSendCount: (count: number) => `Save & Send (${count})`,
    sendBatchCount: (count: number) => `Send (${count})`,
    submit: 'Submit this question',
    submitHelper: 'Back saves your choice. Next adds to batch; Save & Send sends the batch now.',
    submitHelperLast: 'Back saves your choice. Save & Send sends the batch now.',
    suggestion: 'Suggestion:',
    title: 'Questions',
    withdraw: 'Withdraw'
  },
  empty: {
    allQuestions: (count: number) => `All questions (${count})`,
    body: 'When the agent registers questions on this session, they appear here without blocking chat.',
    close: 'Close',
    title: 'No open questions'
  },
  list: {
    conflict: 'Batch not sent — conflict',
    dismiss: 'Dismiss',
    draft: 'Draft:',
    inFlight: 'Earlier answer batch in flight',
    include: 'Include',
    noDraft: 'No draft yet',
    openCard: 'Tap to read & answer ›',
    status: 'Status:',
    submit: 'Submit selected',
    submitCount: (count: number) => `Submit selected (${count})`,
    submitHelper: 'Sends the included questions together as one message.',
    submitNone: 'None included yet — stage and check any question above.',
    unavailable: 'Questions are unavailable right now.',
    tryAgain: 'Try again'
  },
  secret: {
    bytes: 'Bytes',
    enter: 'Enter via native protected prompt',
    facts: 'Protected entry',
    group: 'Group',
    mode: 'Mode',
    name: 'Name',
    noEntry: 'No protected entry here',
    owner: 'Owner',
    path: 'Path',
    receipt: 'Receipt ready',
    reenter: 'Re-enter via native protected prompt',
    save: 'Save',
    cancel: 'Cancel',
    // Closed capture-failure copy. SecretPanel selects one of these by status code.
    // Never interpolate a gateway message, detail, or exception string into them.
    captureRefused: 'The protected value was not saved.',
    captureCancelled: 'The protected entry was cancelled. Nothing was saved.',
    captureUnavailable: 'Protected entry is unavailable right now.',
    storedAs: 'Stored as',
    value: 'Value',
    valuePlaceholder: 'Enter the protected value'
  },
  sidebar: {
    openQuestions: (count: number) => (count === 1 ? '1 open question' : `${count} open questions`)
  },
  stack: {
    open: 'Open',
    questions: 'Questions',
    view: 'View ›',
    openCount: (count: number) => `${count} open`
  },
  status: {
    deliveryUnknown: 'Delivery unknown',
    needsEntry: 'Needs protected entry',
    noEntry: 'No protected entry here',
    nothingSent: 'Nothing sent',
    open: 'Open',
    queued: 'Queued',
    receipt: 'Receipt ready',
    resolved: 'Resolved',
    resolvedFromChat: 'Resolved from chat',
    sending: 'Sending',
    sent: 'Sent',
    staged: 'Staged',
    waiting: 'Waiting to send',
    withdrawn: 'Withdrawn'
  },
  tab: 'Questions'
} as const

export function statusLabel(status: StatusView): string {
  switch (status.kind) {
    case 'delivery-unknown':
      return text.status.deliveryUnknown

    case 'needs-entry':
      return text.status.needsEntry

    case 'no-entry':
      return text.status.noEntry

    case 'nothing-sent':
      return text.status.nothingSent

    case 'open':
      return text.status.open

    case 'queued':
      return text.status.queued

    case 'receipt':
      return text.status.receipt

    case 'resolved':
      return status.source === 'chat' ? text.status.resolvedFromChat : text.status.resolved

    case 'sending':
      return text.status.sending

    case 'sent':
      return text.status.sent

    case 'staged':
      return text.status.staged

    case 'steering':
      return 'steering'

    case 'stopped':
      return status.outcome

    case 'waiting':
      return text.status.waiting

    case 'withdrawn':
      return text.status.withdrawn
  }
}
