import { TriangleAlert } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { useDateLocale } from '@/hooks/use-display-locale'
import { getAccountLabel } from '@/lib/account-utils'
import { staleSince } from '@/lib/data-freshness'
import { cn } from '@/lib/utils'
import type { Account } from '@/types'

/** Says which of `accounts` hold old data, and since when; nothing when all are current. */
export function StaleDataNote({ accounts, named = false, className }: {
  accounts: Account[]
  /** For a list of accounts, where each line has to say which one it is. */
  named?: boolean
  className?: string
}) {
  const { t } = useTranslation()
  const dateLocale = useDateLocale()
  const stale = accounts.flatMap((account) => {
    const since = staleSince(account)
    return since ? [{ account, since }] : []
  })
  if (stale.length === 0) return null
  return (
    <ul className={cn('space-y-1 text-xs text-amber-700 dark:text-amber-400', className)} data-testid="stale-data">
      {stale.map(({ account, since }) => {
        const date = new Date(since).toLocaleDateString(dateLocale, {
          day: 'numeric',
          month: 'short',
          year: 'numeric',
        })
        return (
          <li key={account.id} className="flex items-start gap-1.5">
            <TriangleAlert size={14} className="mt-0.5 shrink-0" aria-hidden />
            <span>
              {named
                ? t('accounts.namedNotUpdatedSince', { name: getAccountLabel(account), date })
                : t('accounts.notUpdatedSince', { date })}
            </span>
          </li>
        )
      })}
    </ul>
  )
}
