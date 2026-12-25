import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { History } from 'lucide-react'

import { BalanceDetails } from '@/components/balance-details'
import { Badge } from '@/components/ui/badge'
import { Label } from '@/components/ui/label'
import { NativeSelect } from '@/components/ui/native-select'
import { contributions } from '@/lib/api'
import { valueInCurrency } from '@/lib/balance-explanation'
import { summariesByWallet } from '@/lib/contributions'
import { formatCurrency } from '@/lib/format'
import { Hint } from '@/components/ui/tooltip'
import type { Asset, AssetGroup, TaxTreatment } from '@/types'

const TAX_TREATMENTS: readonly TaxTreatment[] = ['taxable', 'roth', 'traditional', 'hsa', 'other']

interface Display {
  currency: string
  locale: string
  mask: (value: string) => string
}

export function WalletTaxBadge({ treatment }: { treatment: TaxTreatment }) {
  const { t } = useTranslation()
  // Taxable is the default: labelling every wallet would be noise.
  if (treatment === 'taxable') return null
  return (
    <Badge variant="secondary" className="shrink-0 text-[10px]">
      {t(`assets.taxTreatment.${treatment}`)}
    </Badge>
  )
}

/** How much of a wallet's balance was paid in; nothing for a wallet with no history, which is not zero. */
export function WalletContribution({ walletId, currency, locale, mask }: Display & { walletId: string }) {
  const { t } = useTranslation()
  const { data } = useQuery({ queryKey: ['contribution-summary'], queryFn: () => contributions.summary() })
  const summary = useMemo(() => summariesByWallet(data ?? []).get(walletId), [data, walletId])
  if (!summary) return null
  return (
    <span className="hidden shrink-0 whitespace-nowrap text-[11px] tabular-nums text-muted-foreground md:inline">
      {t('assets.contribNetShort')} {mask(formatCurrency(summary.net, currency, locale))}
    </span>
  )
}

/**
 * What a wallet's shown holdings are worth. Only valued holdings count: a
 * wallet rollup from an earlier day is never passed off as today's figure.
 */
export function WalletTotal({
  wallet,
  assets,
  currency,
  locale,
  mask,
  assetsError,
  canWrite,
  workspaceId,
  canOpenAccounts,
}: Display & {
  wallet: AssetGroup
  assets: Asset[]
  assetsError: boolean
  canWrite: boolean
  workspaceId?: string
  canOpenAccounts: boolean
}) {
  const { t } = useTranslation()
  let total = 0
  let priced = 0
  // Values with no exchange rate are listed apart, never added to the total (issue #574).
  const unconverted = new Map<string, number>()
  for (const asset of assets) {
    const value = valueInCurrency(asset, currency)
    if (value !== null) {
      total += value
      priced += 1
    } else if (asset.current_value !== null && asset.currency !== currency) {
      unconverted.set(asset.currency, (unconverted.get(asset.currency) ?? 0) + Number(asset.current_value))
    }
  }
  const partial = assetsError || priced !== assets.length
    || (wallet.unvalued_count ?? 0) > 0 || (wallet.unconverted_count ?? 0) > 0
  const known = priced > 0 || (!assetsError && assets.length === 0)

  return (
    <div className="flex shrink-0 flex-col items-end max-sm:me-auto max-sm:items-start">
      <span className="text-sm font-bold tabular-nums text-foreground">
        {known ? mask(formatCurrency(total, currency, locale)) : '—'}
      </span>
      <span className="text-[10px] text-muted-foreground">
        {t(partial ? 'assets.knownHoldingsValue' : 'assets.holdingsValue')}
      </span>
      {[...unconverted.entries()].map(([code, amount]) => (
        <span key={code} className="text-[10px] tabular-nums text-warning-foreground">
          + {mask(formatCurrency(amount, code, locale))} {code} · {t('assets.noFxRate')}
        </span>
      ))}
      <BalanceDetails
        canWrite={canWrite}
        wallets={[wallet]}
        holdings={assets}
        workspaceId={workspaceId}
        holdingsError={assetsError}
        canOpenAccounts={canOpenAccounts}
      />
    </div>
  )
}

export function WalletTimelineButton({ walletName, onClick }: { walletName: string; onClick: () => void }) {
  const { t } = useTranslation()
  return (
    <Hint label={t('timeline.openWallet')}>
      <button
        type="button"
        onClick={onClick}
        aria-label={`${t('timeline.openWallet')}: ${walletName}`}
        className="flex size-11 shrink-0 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring sm:size-8"
      >
        <History size={14} aria-hidden="true" />
      </button>
    </Hint>
  )
}

export function WalletTaxTreatmentField({
  value,
  onChange,
}: {
  value: TaxTreatment
  onChange: (value: TaxTreatment) => void
}) {
  const { t } = useTranslation()
  return (
    <div className="space-y-2">
      <Label htmlFor="wallet-tax-treatment">{t('assets.walletTaxTreatment')}</Label>
      <NativeSelect
        id="wallet-tax-treatment"
        aria-describedby="wallet-tax-treatment-hint"
        className="w-full rounded-lg border border-border bg-card px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
        value={value}
        onChange={(event) => onChange(event.target.value as TaxTreatment)}
      >
        {TAX_TREATMENTS.map((treatment) => (
          <option key={treatment} value={treatment}>{t(`assets.taxTreatment.${treatment}`)}</option>
        ))}
      </NativeSelect>
      <p id="wallet-tax-treatment-hint" className="text-[11px] text-muted-foreground">
        {t('assets.walletTaxTreatmentHint')}
      </p>
    </div>
  )
}
