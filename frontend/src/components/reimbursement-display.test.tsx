import { describe, expect, it } from 'vitest'
import { screen } from '@testing-library/react'

import { ReimbursementAmountNote } from '@/components/reimbursement-display'
import type { ReimbursementSource } from '@/lib/reimbursements'
import { renderWithProviders, t } from '@/test/utils'

const anchor: ReimbursementSource = {
  type: 'debit',
  currency: 'USD',
  reimbursement_role: 'anchor',
  reimbursement_net: 67,
}
const counterpart: ReimbursementSource = {
  type: 'credit',
  currency: 'USD',
  reimbursement_role: 'counterpart',
  reimbursement_unallocated: 13,
}
const hide = () => '•••••'

describe('ReimbursementAmountNote', () => {
  it.each([
    ['the net of an anchor', anchor, undefined, 'reimbursements.rowNet', '−$67.00'],
    ['an anchor paid back more than in full', { ...anchor, reimbursement_net: -5 }, undefined, 'reimbursements.rowNet', '+$5.00'],
    ['what is left of a counterpart', counterpart, undefined, 'reimbursements.rowLeft', '$13.00'],
    ['a hidden net', anchor, hide, 'reimbursements.rowNet', '•••••'],
    ['a hidden rest', counterpart, hide, 'reimbursements.rowLeft', '•••••'],
  ])('shows %s', (_, tx, mask, key, amount) => {
    renderWithProviders(<ReimbursementAmountNote tx={tx} locale="en-US" mask={mask} />)

    expect(screen.getByText(t(key, { amount }))).toBeInTheDocument()
  })

  it.each([
    ['a fully linked counterpart', { ...counterpart, reimbursement_unallocated: 0 }],
    ['a row without links', { ...anchor, reimbursement_role: null }],
  ])('shows nothing for %s', (_, tx) => {
    const { container } = renderWithProviders(<ReimbursementAmountNote tx={tx} locale="en-US" />)

    expect(container).toBeEmptyDOMElement()
  })
})
