import { useTranslation } from 'react-i18next'
import { AlertTriangle, Info } from 'lucide-react'

import { Button } from '@/components/ui/button'
import type { AssetImportSkip } from '@/types'

const LISTED = 8

export function StandaloneImportWarning() {
  const { t } = useTranslation()
  return (
    <div className="flex items-start gap-2 rounded-xl border border-border bg-muted/40 p-4 text-sm">
      <Info className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
      <p>{t('evidence.standaloneWarning')}</p>
    </div>
  )
}

export function PreviewError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <div
      role="alert"
      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-warning/30 bg-warning/10 p-4 text-sm text-warning-foreground"
    >
      <span className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
        {message}
      </span>
      <Button type="button" variant="outline" className="min-h-11" onClick={onRetry}>
        {t('common.retry')}
      </Button>
    </div>
  )
}

/**
 * Rows that read correctly and create nothing, such as a transfer between the
 * user's own wallets. Kept neutral so they do not pass for mistakes.
 */
export function SkippedRows({ rows }: { rows: AssetImportSkip[] }) {
  const { t } = useTranslation()
  if (rows.length === 0) return null
  return (
    <div className="border-b border-border bg-muted/40 px-4 py-3 sm:px-5">
      <p className="mb-2 flex items-center gap-2 text-sm font-medium text-muted-foreground">
        <Info className="size-3.5" aria-hidden="true" />
        {t('assetImport.rowsNotImported', { count: rows.length })}
      </p>
      <ul className="space-y-1 text-xs text-muted-foreground">
        {rows.slice(0, LISTED).map((row) => (
          <li key={`${row.row}-${row.reason}`}>
            {t('assetImport.rowError', {
              row: row.row,
              ticker: row.ticker ?? '—',
              reason: t(`assetImport.skip.${row.reason}`, row.reason),
            })}
            {row.detail ? ` (${row.detail})` : ''}
          </li>
        ))}
        {rows.length > LISTED && <li>{t('assetImport.moreErrors', { count: rows.length - LISTED })}</li>}
      </ul>
    </div>
  )
}
