import { PROVIDER_VALUE_STALE_AFTER_DAYS } from '@/lib/asset-provider-freshness'
import type { Account, BankConnection } from '@/types'

const newest = (times: (string | null | undefined)[]): string | null =>
  times.reduce<string | null>(
    (latest, time) => (time && (!latest || Date.parse(time) > Date.parse(latest)) ? time : latest),
    null,
  )

/** When data last came in. With one bank broken, `last_sync_at` waits and `last_data_at` moves on. */
export function lastDataAt(connection: Pick<BankConnection, 'last_sync_at' | 'last_data_at'>): string | null {
  return newest([connection.last_sync_at, connection.last_data_at])
}

/** How recent the account's data is, if it is old enough to say so. */
export function staleSince(account: Pick<Account, 'is_closed' | 'connection_links'>, now = Date.now()): string | null {
  if (account.is_closed) return null
  // Either time alone misleads: `last_synced_at` is held by errors about other banks, and a balance
  // time may not move on a quiet account.
  const latest = newest((account.connection_links ?? []).flatMap((link) =>
    link.status === 'active' && link.connection_status !== 'disconnected'
      ? [link.last_data_at, link.last_synced_at]
      : [],
  ))
  return latest && now - Date.parse(latest) > PROVIDER_VALUE_STALE_AFTER_DAYS * 86_400_000 ? latest : null
}
