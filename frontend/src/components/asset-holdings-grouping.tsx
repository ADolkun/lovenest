import { useTranslation } from 'react-i18next'

import type { AssetGrouping } from '@/lib/asset-view'

export function HoldingsGrouping({ value, onChange }: { value: AssetGrouping; onChange: (view: AssetGrouping) => void }) {
  const { t } = useTranslation()
  return (
    <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
      <p className="text-sm text-muted-foreground">
        {t(value === 'assets' ? 'assets.byAssetHint' : 'assets.byWalletHint')}
      </p>
      <div
        role="group"
        aria-label={t('assets.groupHoldings')}
        className="inline-flex w-full shrink-0 items-center rounded-lg border border-border bg-muted/40 p-0.5 sm:w-auto"
      >
        {(['wallets', 'assets'] as const).map((view) => (
          <button
            key={view}
            type="button"
            aria-pressed={value === view}
            onClick={() => onChange(view)}
            className={`min-h-11 flex-1 whitespace-nowrap rounded-md px-3 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-ring sm:min-h-8 ${value === view ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
          >
            {t(view === 'assets' ? 'assets.groupByAsset' : 'assets.groupByWallet')}
          </button>
        ))}
      </div>
    </div>
  )
}
