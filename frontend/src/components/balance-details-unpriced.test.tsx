import { expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { BalanceDetails } from './balance-details'
import { renderWithProviders } from '@/test/utils'
import { reportedWallet } from '@/test/balance-fixtures'
import { admin } from '@/lib/api'
import type { AssetGroup } from '@/types'

vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }) }))

vi.spyOn(admin, 'numberFormat').mockResolvedValue({ format: 'auto' })

it('says how many positions without a trusted price the total leaves out', async () => {
  const wallet = reportedWallet({ id: 'wallet-a', name: 'Wallet A', account_balance: 120 } as AssetGroup)
  const counted = { ...wallet, balance_explanation: { ...wallet.balance_explanation!, unpriced_count: 3 } }
  const { user } = renderWithProviders(<BalanceDetails workspaceId="workspace" wallets={[counted]} />)
  await user.click(screen.getByRole('button', { name: 'Balance details: Wallet A' }))
  expect(screen.getByText('Positions without a trusted price, not counted in the total: 3.')).toBeInTheDocument()
})
