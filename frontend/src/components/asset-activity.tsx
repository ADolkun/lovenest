import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import ContributionsTab from '@/components/contributions-tab'
import { OwnedCoinTimeline } from '@/components/owned-coin-timeline'
import { OwnedTransfersPanel } from '@/components/owned-transfers-panel'
import { RecoveryEvidencePanel } from '@/components/recovery-evidence-panel'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { useWorkspace } from '@/contexts/workspace-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import type { AssetActivity } from '@/lib/asset-view'
import { OwnedWalletActivity } from '@/pages/trace'
import type { Asset, AssetGroup } from '@/types'

/** The Transactions tab: the trade ledger, or one of the other records of what happened to holdings. */
export function AssetActivityPanel({
  activity,
  onActivityChange,
  collectionId,
  walletId,
  scoped,
  wallets,
  holdings,
  currency,
  locale,
  dateLocale,
  mask,
  trades,
}: {
  activity: AssetActivity
  onActivityChange: (activity: string) => void
  collectionId: string | null
  walletId: string | null
  /** A collection or wallet filter is on, so records are limited to `wallets`. */
  scoped: boolean
  wallets: AssetGroup[]
  holdings: Asset[]
  currency: string
  locale: string
  dateLocale: string
  mask: (value: string) => string
  trades: ReactNode
}) {
  const { t } = useTranslation()
  const { current, canWrite, hasModule } = useWorkspace()
  const { onchainEnabled } = useFeatureFlags()
  const walletActivity = onchainEnabled && hasModule('accounts')
  const shown = activity === 'wallets' && !walletActivity ? 'trades' : activity
  const walletIds = scoped ? wallets.map((wallet) => wallet.id) : null
  const scopeKey = `${current?.id}:${collectionId ?? ''}:${walletId ?? ''}`

  function panel() {
    if (!current || shown === 'trades') return trades
    if (shown === 'timeline') {
      return (
        <OwnedCoinTimeline key={scopeKey} workspaceId={current.id} collectionId={collectionId} groupId={walletId}
          wallets={wallets} nativeTraceEnabled={walletActivity} />
      )
    }
    if (shown === 'recovery') return <RecoveryEvidencePanel key={scopeKey} scopeWalletIds={walletIds} />
    if (shown === 'transfers') {
      return <OwnedTransfersPanel key={scopeKey} workspaceId={current.id} wallets={wallets} scopeWalletIds={walletIds} />
    }
    if (shown === 'contributions') {
      return (
        <ContributionsTab key={scopeKey} wallets={wallets} currency={currency} locale={locale}
          dateLocale={dateLocale} mask={mask} canWrite={canWrite} />
      )
    }
    const addressKeys = [...new Set([
      ...holdings.flatMap((asset) => asset.source === 'onchain' && asset.external_id
        ? [asset.external_id.split(':').slice(0, 2).join(':')]
        : []),
      ...wallets.flatMap((wallet) => wallet.watched_address_keys ?? []),
    ])]
    // Unkeyed: a server's trace cooldown outlives a change of wallet.
    return <OwnedWalletActivity addressKeys={scoped ? addressKeys : undefined} />
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="assets-activity-kind" className="text-sm font-medium">{t('assets.activityType')}</label>
        <Select value={shown} onValueChange={onActivityChange}>
          <SelectTrigger id="assets-activity-kind" className="max-w-full min-w-0 data-[size=default]:h-11 sm:data-[size=default]:h-9">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="trades">{t('assets.activityTrades')}</SelectItem>
            <SelectItem value="timeline">{t('timeline.title')}</SelectItem>
            <SelectItem value="contributions">{t('assets.activityContributions')}</SelectItem>
            <SelectItem value="transfers">{t('ownedTransfers.title')}</SelectItem>
            <SelectItem value="recovery">{t('recovery.title')}</SelectItem>
            {walletActivity && <SelectItem value="wallets">{t('assets.activityWallets')}</SelectItem>}
          </SelectContent>
        </Select>
      </div>
      {panel()}
    </div>
  )
}
