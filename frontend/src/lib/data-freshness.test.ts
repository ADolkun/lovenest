import { describe, expect, it } from 'vitest'
import { lastDataAt, staleSince } from './data-freshness'
import type { Account, AccountConnectionLink } from '@/types'

const NOW = Date.parse('2026-11-20T12:00:00Z')

const linked = (...links: [string, string | null][]) => ({
  is_closed: false,
  connection_links: links.map(([status, last_synced_at]) => ({ status, last_synced_at }) as AccountConnectionLink),
})

describe('lastDataAt', () => {
  it.each([
    ['2026-11-01T00:00:00Z', '2026-11-19T00:00:00Z', '2026-11-19T00:00:00Z'],
    ['2026-11-19T00:00:00Z', '2026-11-01T00:00:00Z', '2026-11-19T00:00:00Z'],
    ['2026-11-19T00:00:00Z', undefined, '2026-11-19T00:00:00Z'],
    [null, '2026-11-19T00:00:00Z', '2026-11-19T00:00:00Z'],
    [null, null, null],
  ])('takes the newer of %s and %s', (last_sync_at, last_data_at, expected) => {
    expect(lastDataAt({ last_sync_at, last_data_at })).toBe(expected)
  })
})

describe('staleSince', () => {
  it.each<[string, Pick<Account, 'is_closed' | 'connection_links'>, string | null]>([
    ['an old update', linked(['active', '2026-11-10T00:00:00Z']), '2026-11-10T00:00:00Z'],
    ['a recent update', linked(['active', '2026-11-19T00:00:00Z']), null],
    ['one feed still current', linked(['active', '2026-11-10T00:00:00Z'], ['active', '2026-11-19T00:00:00Z']), null],
    ['only a feed that was detached', linked(['detached', '2026-11-10T00:00:00Z']), null],
    ['never updated', linked(['active', null]), null],
    ['a manual account', { is_closed: false }, null],
    ['a closed account', { ...linked(['active', '2026-11-10T00:00:00Z']), is_closed: true }, null],
  ])('%s', (_case, account, expected) => {
    expect(staleSince(account, NOW)).toBe(expected)
  })
})
