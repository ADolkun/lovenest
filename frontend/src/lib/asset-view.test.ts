import { describe, expect, it } from 'vitest'
import { readAssetView, transactionsForHoldings } from './asset-view'
import type { Asset, AssetTransaction } from '@/types'

describe('consolidated asset navigation', () => {
  const read = (query: string) => readAssetView(new URLSearchParams(query))

  it('opens shared links of the former tabs on the tab that holds their content now', () => {
    expect(read('tab=positions')).toEqual({ tab: 'holdings', view: 'assets', activity: 'trades' })
    expect(read('tab=portfolio&view=wallets&wallet=w')).toMatchObject({ tab: 'holdings', view: 'wallets' })
    expect(read('tab=holdings')).toMatchObject({ tab: 'holdings', view: null })
    expect(read('tab=transactions').tab).toBe('transactions')
    expect(read('tab=activity').tab).toBe('transactions')
    expect(read('tab=contributions')).toMatchObject({ tab: 'transactions', activity: 'contributions' })
    expect(read('tab=performance').tab).toBe('performance')
    for (const activity of ['wallets', 'transfers', 'recovery', 'timeline'] as const) {
      expect(read(`tab=activity&activity=${activity}&wallet=w`)).toMatchObject({ tab: 'transactions', activity })
    }
  })

  it('takes the tab and the grouping from what a link without a tab points at', () => {
    expect(read('wallet=w')).toEqual({ tab: 'holdings', view: 'wallets', activity: 'trades' })
    expect(read('holding=h')).toMatchObject({ tab: 'holdings', view: 'wallets' })
    expect(read('allocation=type')).toMatchObject({ tab: 'holdings', view: 'assets' })
    expect(read('view=assets&wallet=w')).toMatchObject({ tab: 'holdings', view: 'assets' })
    expect(read('activity=timeline')).toMatchObject({ tab: 'transactions', activity: 'timeline' })
  })

  it('leaves the choice to what was used last when the link says nothing', () => {
    expect(read('')).toEqual({ tab: null, view: null, activity: 'trades' })
    expect(read('tab=unknown&view=unknown&activity=unknown')).toEqual({ tab: null, view: null, activity: 'trades' })
  })

  it('never shows trades outside the selected wallet or collection, including an empty slice', () => {
    const rows = [{ id: 'mine', asset_id: 'inside' }, { id: 'other', asset_id: 'outside' }] as AssetTransaction[]
    const holdings = [{ id: 'inside' }] as Asset[]
    expect(transactionsForHoldings(rows, holdings).map((row) => row.id)).toEqual(['mine'])
    expect(transactionsForHoldings(rows, [])).toEqual([])
  })
})
