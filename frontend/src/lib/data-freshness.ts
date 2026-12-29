import type { Account, BankConnection } from '@/types'

/** Syncs run every few hours, so data older than this means something stopped. */
const STALE_AFTER_MS = 3 * 24 * 60 * 60 * 1000

const newest = (times: (string | null | undefined)[]): string | null =>
  times.reduce<string | null>(
    (latest, time) => (time && (!latest || Date.parse(time) > Date.parse(latest)) ? time : latest),
    null,
  )

/** When data last came in. With one bank broken, `last_sync_at` waits and `last_data_at` moves on. */
export function lastDataAt(connection: Pick<BankConnection, 'last_sync_at' | 'last_data_at'>): string | null {
  return newest([connection.last_sync_at, connection.last_data_at])
}

/** When the account was last fully updated, if that is long enough ago to say so. */
export function staleSince(account: Pick<Account, 'is_closed' | 'connection_links'>, now = Date.now()): string | null {
  if (account.is_closed) return null
  const latest = newest((account.connection_links ?? []).map((link) => link.status === 'active' ? link.last_synced_at : null))
  return latest && now - Date.parse(latest) > STALE_AFTER_MS ? latest : null
}
