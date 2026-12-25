import type { ButtonHTMLAttributes, HTMLAttributes, ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertTriangle, ArrowDown, ArrowUp, ChevronDown, ChevronUp, GripVertical } from 'lucide-react'

import { AssetRowMenuButton, type AssetRowAction } from '@/components/asset-row-actions'
import { Badge } from '@/components/ui/badge'
import { formatCurrency, formatPercent, formatUnits } from '@/lib/format'
import type { HoldingSort, HoldingSortKey, HoldingSortVariant } from '@/lib/holding-sort'
import { cn } from '@/lib/utils'
import type { Asset } from '@/types'

/** A holdings table where the value stays in view: two columns, the rest under each row. */
export function CompactHoldingsTable({
  variant,
  sort,
  onSort,
  children,
}: {
  variant: HoldingSortVariant
  sort: HoldingSort
  onSort: (key: HoldingSortKey) => void
  children: ReactNode
}) {
  const { t } = useTranslation()
  const columns: { key: HoldingSortKey; label: string }[] = [
    { key: 'asset', label: t('assets.colAsset') },
    variant === 'sold'
      ? { key: 'proceeds', label: t('assets.colProceeds') }
      : { key: 'balance', label: t('assets.colBalance') },
  ]
  return (
    // A container, so an opened holding's detail takes the card's width as in the wide table.
    <div className="@container rounded-xl border border-border bg-card shadow-sm">
      <div role="table" aria-label={variant === 'sold' ? t('assets.soldAssets') : t('assets.tabHoldings')}>
        <div role="row" className="flex items-center justify-between gap-2 border-b border-border px-3">
          {columns.map(({ key, label }) => {
            const active = sort?.key === key
            return (
              <div key={key} role="columnheader" aria-sort={active ? (sort.direction === 'asc' ? 'ascending' : 'descending') : 'none'}>
                <button
                  type="button"
                  onClick={() => onSort(key)}
                  className="inline-flex min-h-11 cursor-pointer items-center gap-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground hover:text-foreground"
                >
                  {label}
                  {active && (sort.direction === 'asc' ? <ArrowUp size={12} aria-hidden="true" /> : <ArrowDown size={12} aria-hidden="true" />)}
                  {active && <span className="sr-only">{t(sort.direction === 'asc' ? 'transactions.sortAsc' : 'transactions.sortDesc')}</span>}
                </button>
              </div>
            )
          })}
        </div>
      </div>
      {children}
    </div>
  )
}

interface CompactHoldingRowProps extends HTMLAttributes<HTMLDivElement> {
  asset: Asset
  variant: HoldingSortVariant
  expanded: boolean
  onToggle: () => void
  handle?: ButtonHTMLAttributes<HTMLButtonElement>
  icon: ReactNode
  name: string
  secondary: string
  actions: AssetRowAction[]
  profit: { amount: number; percentage: number | null } | null
  share: number | null
  investedShare: number | null
  showUnrealized: boolean
  needsBuys: boolean
  onAddBuys?: () => void
  unconverted: boolean
  staleSince: string | null
  providerOwned: boolean
  rateSetup: ReactNode
  updated: string | null
  userCurrency: string
  locale: string
  dateLocale: string
  mask: (value: string) => string
}

export function CompactHoldingRow({
  asset,
  variant,
  expanded,
  onToggle,
  handle,
  icon,
  name,
  secondary,
  actions,
  profit,
  share,
  investedShare,
  showUnrealized,
  needsBuys,
  onAddBuys,
  unconverted,
  staleSince,
  providerOwned,
  rateSetup,
  updated,
  userCurrency,
  locale,
  dateLocale,
  mask,
  ...rowProps
}: CompactHoldingRowProps) {
  const { t } = useTranslation()
  const sold = variant === 'sold'
  const value = sold ? asset.sale_proceeds : asset.current_value
  const money = (amount: number) => mask(formatCurrency(amount, asset.currency, locale))
  const optional = (amount: number | null | undefined) => (amount != null ? money(amount) : '—')
  const day = (date: string) => new Date(date + 'T00:00:00').toLocaleDateString(dateLocale)
  const gain = (amount: number) => (
    <span dir="ltr">{amount >= 0 ? '+' : ''}{money(amount)}</span>
  )
  const result = profit ? (
    <span className={profit.amount >= 0 ? 'text-emerald-600' : 'text-rose-500'}>
      <span className="block">{gain(profit.amount)}</span>
      {profit.percentage != null && (
        <span className="block text-[10px]">{mask(formatPercent(profit.percentage, locale, { signed: true }))}</span>
      )}
      {showUnrealized && (
        <span className="block text-[10px] text-muted-foreground">
          {t('assets.unrealized')} {gain(asset.gain_loss!)}
        </span>
      )}
    </span>
  ) : '—'

  const figures: [string, ReactNode][] = sold
    ? [
        [t('assets.colDates'), asset.purchase_date || asset.sell_date ? `${asset.purchase_date ? day(asset.purchase_date) : '—'} → ${asset.sell_date ? day(asset.sell_date) : '—'}` : '—'],
        [t('assets.colAvgBuyPrice'), optional(asset.average_buy_price)],
        [t('assets.colAvgSellPrice'), optional(asset.average_sell_price)],
        [t('assets.colInvested'), optional(asset.sold_cost)],
        [t('assets.colProceeds'), optional(asset.sale_proceeds)],
        [t('assets.colResult'), result],
      ]
    : [
        [t('assets.colQuantity'), asset.units != null ? mask(formatUnits(asset.units, locale)) : '—'],
        [
          t('assets.colAvgPrice'),
          asset.average_price == null && onAddBuys ? (
            <button type="button" onClick={onAddBuys} className="min-h-11 text-xs font-medium text-primary hover:underline">
              + {t('assets.addBuys')}
            </button>
          ) : optional(asset.average_price),
        ],
        [t('assets.colCurrentPrice'), optional(asset.last_price)],
        [t('assets.colTotalReturn'), result],
        ...(asset.realized_gain ? [[t('assets.colRealized'), gain(asset.realized_gain)] as [string, ReactNode]] : []),
        [
          t('assets.colPortfolioPct'),
          <>
            {share != null ? mask(formatPercent(share, locale)) : '—'}
            {investedShare != null && (
              <span className="block text-[10px] text-muted-foreground">
                {t('assets.colPctInvestedValue', { pct: mask(formatPercent(investedShare, locale)) })}
              </span>
            )}
          </>,
        ],
      ]

  return (
    <div {...rowProps}>
      <div className="flex cursor-pointer items-center gap-2 py-2 ps-3 pe-1 text-sm transition-colors hover:bg-muted/20" onClick={onToggle}>
        {handle && (
          <button
            {...handle}
            type="button"
            onClick={(e) => e.stopPropagation()}
            className="-mx-1 touch-none cursor-grab rounded-md p-1 text-muted-foreground/60 hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring active:cursor-grabbing aria-disabled:cursor-default aria-disabled:opacity-30"
            aria-label={t('assets.reorder', { name })}
          >
            <GripVertical size={14} aria-hidden="true" />
          </button>
        )}
        {icon}
        <div className="min-w-0 flex-1">
          <button
            type="button"
            aria-expanded={expanded}
            onClick={(e) => { e.stopPropagation(); onToggle() }}
            className={cn('max-w-full break-words rounded-sm text-start font-semibold text-foreground focus-visible:outline-2 focus-visible:outline-ring', !expanded && 'line-clamp-2')}
          >
            {name}
          </button>
          <span className="block truncate text-[11px] text-muted-foreground">{secondary}</span>
          <div className="flex flex-wrap gap-1 empty:hidden">
            {needsBuys && (
              <Badge variant="warning" className="gap-0.5 px-1 py-0 text-[9px]">
                <AlertTriangle size={9} />
                {t('assets.noPriceBadge')}
              </Badge>
            )}
            {staleSince && (
              <Badge variant="warning" className="gap-0.5 px-1 py-0 text-[9px]">
                <AlertTriangle size={9} />
                {t('assets.providerValueStale', { date: day(staleSince) })}
              </Badge>
            )}
            {asset.is_sold && !sold && <Badge variant="outline" className="border-rose-200 px-1 py-0 text-[9px] text-rose-600">{t('assets.sold')}</Badge>}
            {providerOwned && <Badge variant="outline" className="border-sky-200 px-1 py-0 text-[9px] text-sky-600">{t('assets.synced')}</Badge>}
          </div>
        </div>
        <div className="shrink-0 text-end tabular-nums">
          {value != null ? (
            <>
              <span className="inline-flex items-center justify-end gap-1">
                <span className="font-semibold text-foreground">{money(value)}</span>
                {rateSetup}
              </span>
              {sold ? (
                profit && <span className={`block text-[11px] ${profit.amount >= 0 ? 'text-emerald-600' : 'text-rose-500'}`}>{gain(profit.amount)}</span>
              ) : (
                <>
                  {asset.current_value_primary != null && asset.currency !== userCurrency && (
                    <span className="block text-[10px] text-muted-foreground">{mask(formatCurrency(asset.current_value_primary, userCurrency, locale))}</span>
                  )}
                  {unconverted && <span className="block text-[10px] text-warning-foreground">{t('assets.noFxRate')}</span>}
                  {updated && <span className="block text-[10px] text-muted-foreground">{t('assets.lastUpdated', { when: updated })}</span>}
                </>
              )}
            </>
          ) : <span className="text-muted-foreground">—</span>}
        </div>
        <div className="flex shrink-0 flex-col items-center text-muted-foreground [&>button]:flex [&>button]:size-11 [&>button]:items-center [&>button]:justify-center">
          {actions.length > 0 && <AssetRowMenuButton label={`${t('common.more')}: ${name}`} actions={actions} />}
          {expanded ? <ChevronUp size={15} className="mx-3" aria-hidden="true" /> : <ChevronDown size={15} className="mx-3" aria-hidden="true" />}
        </div>
      </div>
      {expanded && (
        <dl className="grid grid-cols-2 gap-x-4 gap-y-3 border-t border-border px-3 py-3 text-xs">
          {figures.map(([label, figure]) => (
            <div key={label} className="min-w-0">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="mt-1 break-all tabular-nums">{figure}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  )
}
