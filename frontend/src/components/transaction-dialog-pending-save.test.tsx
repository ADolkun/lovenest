import { screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import payload from '@/test/fixtures/pending-category-save.json'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction } from '@/types'

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, MASK: '••••' }),
}))

vi.mock('@/contexts/auth-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/auth-context')>()),
  useAuth: () => ({ user: null }),
}))

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  currencies: { list: vi.fn().mockResolvedValue([]) },
  payees: { list: vi.fn().mockResolvedValue([]) },
  settings: { attachments: vi.fn().mockResolvedValue({ allowed_extensions: [] }) },
  admin: {
    numberFormat: vi.fn().mockResolvedValue({ format: 'auto' }),
    dateFormat: vi.fn().mockResolvedValue({ format: 'auto' }),
  },
  groups: { list: vi.fn().mockResolvedValue([]) },
  info: { get: vi.fn().mockResolvedValue({ features: {} }) },
  transactions: {
    reimbursements: vi.fn().mockResolvedValue({ anchors: [], counterparts: [] }),
    attachments: { list: vi.fn().mockResolvedValue([]) },
  },
}))

// The backend posts the same file, to show that this save leaves a pending charge to the bank.
it('sends the whole form, unchanged values included, for a pending synced card charge', async () => {
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      isSynced
      onClose={vi.fn()}
      transaction={{
        id: 'tx-1',
        account_id: 'card-1',
        description: 'Sample merchant',
        amount: 100,
        currency: 'USD',
        date: '2026-09-20',
        type: 'debit',
        source: 'sync',
        status: 'pending',
        category_id: payload.category_id,
        payee_id: null,
        notes: payload.notes,
        is_ignored: false,
        exclude_from_pnl: false,
        effective_bill_date: null,
      } as Transaction}
      categories={[]}
      categoryGroups={[]}
      accounts={[{ id: 'card-1', name: 'Card', currency: 'USD', type: 'credit_card' }]}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.save') }))

  expect(JSON.parse(JSON.stringify(onSave.mock.calls[0][0]))).toEqual(payload)
})
