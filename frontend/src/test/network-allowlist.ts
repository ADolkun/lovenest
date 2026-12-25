/**
 * Upstream's test files that make requests nothing stubs. network-guard.ts still
 * blocks those requests; it only lets these files pass, since a stub there costs
 * a conflict on every upstream sync. A file only this fork has is stubbed, never
 * listed.
 */
const NUMBER_FORMAT = 'renders money through useDisplayLocale, which asks for the number format'
const RULE_DIALOG = 'the rule dialog asks for the number and date formats'
const TRANSACTION_DIALOG = 'the transaction dialog asks for instance info, groups and per-transaction data'

export const networkAllowlist: Record<string, string> = {
  'src/components/auth-controls.test.tsx': 'the app shell asks for the quota standing and the plugins',
  'src/components/budget-spending-progress.test.tsx': NUMBER_FORMAT,
  'src/components/rule-dialog-add-to-group.test.tsx': RULE_DIALOG,
  'src/components/rule-dialog-category-conditions.test.tsx': RULE_DIALOG,
  'src/components/rule-dialog-payee-filter.test.tsx': RULE_DIALOG,
  'src/components/rule-dialog-preview-layout.test.tsx': RULE_DIALOG,
  'src/components/rule-dialog-provider-category.test.tsx': RULE_DIALOG,
  'src/components/transaction-dialog-group-size.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-installment-delete.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-installments.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-modules.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-payee.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-read-file.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog-space-comma.test.tsx': TRANSACTION_DIALOG,
  'src/components/transaction-dialog.test.tsx': TRANSACTION_DIALOG,
  'src/pages/account-number-notation.test.tsx': 'the account dialog asks for the timezones',
  'src/pages/accounts-dialog-balance-date.test.tsx': 'the account dialog asks for the assets to link',
  'src/pages/accounts-dialog-loan-terms.test.tsx': 'the account dialog asks for the timezones',
  'src/pages/amount-separators.test.tsx': 'the dialogs under test ask for instance info, groups and assets',
  'src/pages/assets-fx-warning.test.tsx': 'the assets page asks for instance info and the accounts',
  'src/pages/assets-split.test.tsx': 'the assets page asks for instance info, the wallets and price gaps',
}
