import type { Asset, AssetTransaction } from '@/types'

const ACTIVITIES = ['trades', 'timeline', 'contributions', 'transfers', 'recovery', 'wallets'] as const
export type AssetActivity = (typeof ACTIVITIES)[number]
export type AssetGrouping = 'wallets' | 'assets'

// The names a tab has had, so that shared links keep opening their content.
const TAB_NAMES = new Map<string, 'holdings' | 'transactions' | 'performance'>([
  ['holdings', 'holdings'],
  ['portfolio', 'holdings'],
  ['positions', 'holdings'],
  ['transactions', 'transactions'],
  ['activity', 'transactions'],
  ['contributions', 'transactions'],
  ['performance', 'performance'],
])

/** What a link to the assets page says to open; null where it says nothing. */
export function readAssetView(params: URLSearchParams) {
  const tab = params.get('tab')
  const view = params.get('view')
  const activity = tab === 'contributions' ? 'contributions' : params.get('activity')

  let grouping: AssetGrouping | null = null
  if (view === 'wallets' || view === 'assets') grouping = view
  else if (tab === 'positions' || params.has('allocation')) grouping = 'assets'
  else if (params.has('wallet') || params.has('holding')) grouping = 'wallets'

  const known = ACTIVITIES.find((name) => name === activity)
  return {
    tab: TAB_NAMES.get(tab ?? '') ?? (known ? 'transactions' as const : grouping ? 'holdings' as const : null),
    view: grouping,
    activity: known ?? 'trades' as const,
  }
}

/** The ledger endpoint is workspace-wide; the visible holdings define its slice. */
export function transactionsForHoldings(rows: AssetTransaction[], holdings: Asset[]): AssetTransaction[] {
  const ids = new Set(holdings.map((holding) => holding.id))
  return rows.filter((row) => ids.has(row.asset_id))
}
