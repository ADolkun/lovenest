import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import { accounts, admin, assets, assetGroups, contributions, currencies, priceHistory } from '@/lib/api'
import type { Asset, AssetGroup } from '@/types'

vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }) }))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ current: { id: 'workspace', name: 'Household' }, canWrite: true, hasModule: () => true }) }))
vi.mock('@/contexts/collection-filter-context', () => ({ useCollectionFilter: () => ({ activeWalletIds: null, activeCollectionId: null }) }))
vi.mock('@/hooks/use-feature-flags', () => ({ useFeatureFlags: () => ({ onchainEnabled: false }) }))
vi.mock('@/lib/page-chat-context', () => ({ useRegisterPageChatContext: () => undefined }))

const wallet = { id: 'wallet', name: 'Brokerage', color: '#6366f1', position: 0, source: 'manual', tax_treatment: 'taxable', current_value: 0, current_value_primary: 0, unvalued_count: 0 } as AssetGroup
const fund = {
  id: 'fund', name: 'A fund with a long name from the institution', type: 'investment', source: 'manual', valuation_method: 'manual',
  currency: 'USD', group_id: 'wallet', units: 7.5, average_price: 100, total_invested: 750, last_price: 120,
  current_value: 900, current_value_primary: 900, gain_loss: 150, realized_gain: 0, ticker: null, sell_date: null,
  is_archived: false, is_sold: false, value_count: 2,
} as Asset

function screenWidth(belowLg: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({ matches: belowLg && query === '(max-width: 1023px)', media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() }),
  })
}

beforeEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  vi.spyOn(accounts, 'list').mockResolvedValue([])
  vi.spyOn(admin, 'numberFormat').mockResolvedValue({ format: 'auto' })
  vi.spyOn(admin, 'dateFormat').mockResolvedValue({ format: 'auto' })
  vi.spyOn(assets, 'archivedCount').mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  vi.spyOn(assets, 'portfolioInvested').mockResolvedValue([])
  vi.spyOn(priceHistory, 'gaps').mockResolvedValue({ gaps: [], filled_asset_ids: [] })
  vi.spyOn(assets, 'list').mockResolvedValue([fund])
  vi.spyOn(assets, 'portfolioTrend').mockResolvedValue({ assets: [], trend: [], total: 0 })
  vi.spyOn(assets, 'values').mockResolvedValue([])
  vi.spyOn(assets, 'valueTrend').mockResolvedValue([])
  vi.spyOn(assetGroups, 'list').mockResolvedValue([wallet])
  vi.spyOn(contributions, 'summary').mockResolvedValue([])
  vi.spyOn(currencies, 'list').mockResolvedValue([])
})

const holdings = async () => screen.findByRole('table', { name: t('assets.tabHoldings') })
const renderByWallet = () => renderWithProviders(<AssetsPage />, { route: '/assets?view=wallets' })

describe('Holdings below lg', () => {
  it('keeps the value beside the name and moves the other figures under the row', async () => {
    screenWidth(true)
    const { user } = renderByWallet()

    const table = await holdings()
    expect(within(table).getAllByRole('columnheader').map((header) => header.textContent)).toEqual([t('assets.colAsset'), t('assets.colBalance')])
    const name = screen.getByRole('button', { name: fund.name })
    expect(name).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText(t('assets.colQuantity'))).not.toBeInTheDocument()

    await user.click(name)

    expect(name).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText(t('assets.colQuantity')).nextElementSibling).toHaveTextContent('7.5')
    expect(screen.getByText(t('assets.colCurrentPrice')).nextElementSibling).toHaveTextContent('$120.00')
    expect(screen.getByText(t('assets.colTotalReturn')).nextElementSibling).toHaveTextContent('+$150.00')
    expect(screen.getByRole('button', { name: t('timeline.openHolding') })).toBeInTheDocument()
  })

  it('keeps the row menu', async () => {
    screenWidth(true)
    const { user } = renderByWallet()

    await user.click(await screen.findByRole('button', { name: `${t('common.more')}: ${fund.name}` }))

    expect(await screen.findByRole('menuitem', { name: t('common.edit') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: fund.name, hidden: true })).toHaveAttribute('aria-expanded', 'false')
  })

  it('sorts by the value from its header', async () => {
    screenWidth(true)
    const { user } = renderByWallet()

    const table = await holdings()
    await user.click(within(table).getByRole('button', { name: t('assets.colBalance') }))

    expect(within(table).getAllByRole('columnheader')[1]).toHaveAttribute('aria-sort', 'descending')
  })

  it('leaves the wide table as it is from lg up', async () => {
    screenWidth(false)
    renderByWallet()

    const table = await holdings()
    expect(within(table).getByRole('columnheader', { name: t('assets.colQuantity') })).toBeInTheDocument()
  })
})
