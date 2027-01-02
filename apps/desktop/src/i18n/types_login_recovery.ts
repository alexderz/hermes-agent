import type { DataPolicyErrorCopy } from './types_data_policy'

/** Pinned-login failure copy (errorSurface.loginRecovery): labels name the login alias. */
export interface ErrorLoginRecoveryCopy {
  /** Title for a pinned-login failure; `label` names the login alias. */
  errorLoginTitle: (label: string) => string
  /** Pinned-login signed out: renew in the account's official app, never a default sign-in. */
  errorLoginSignedOut: (label: string) => string
  /** Pinned-login limit with a known reset time. */
  errorLoginLimit: (label: string, limit: string, time: string) => string
  /** Pinned-login limit with no known reset time. */
  errorLoginLimitNoReset: (label: string, limit: string) => string
  errorLoginLimitWeekly: string
  errorLoginLimit5h: string
  errorLoginLimitQuota: string
  /** Pinned login removed/remapped: this chat's pinned login is no longer configured. */
  errorLoginMissing: (label: string) => string
  /** No current usage reading for the pinned login. */
  errorLoginUnknown: (label: string) => string
}

/** Thread error-card copy: data-policy errors plus pinned-login recovery copy. */
export interface ThreadErrorCopy extends DataPolicyErrorCopy, ErrorLoginRecoveryCopy {}
