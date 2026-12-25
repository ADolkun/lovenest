import { useTranslation } from 'react-i18next'
import { X } from 'lucide-react'

import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Hint } from '@/components/ui/tooltip'
import type { AssetGroup } from '@/types'

// Radix reserves the empty string for "no value".
const ALL_WALLETS = 'all'

/** The wallet the whole page is narrowed to, kept in the URL. */
export function AssetWalletFilter({
  wallets,
  selectedId,
  onSelect,
}: {
  wallets: AssetGroup[]
  selectedId: string | null
  onSelect: (walletId: string | null) => void
}) {
  const { t } = useTranslation()
  const unavailable = !!selectedId && !wallets.some((wallet) => wallet.id === selectedId)
  if (wallets.length === 0 && !selectedId) return null
  return (
    <div className="flex min-w-0 items-center gap-2">
      <label htmlFor="assets-wallet-filter" className="text-xs text-muted-foreground">
        {t('assets.wallet')}
      </label>
      <Select value={selectedId ?? ALL_WALLETS} onValueChange={(value) => onSelect(value === ALL_WALLETS ? null : value)}>
        <SelectTrigger id="assets-wallet-filter" className="max-w-60 min-w-0 data-[size=default]:h-11 sm:data-[size=default]:h-9">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL_WALLETS}>{t('assets.allWallets')}</SelectItem>
          {unavailable && <SelectItem value={selectedId}>{t('assets.walletUnavailable')}</SelectItem>}
          {wallets.map((wallet) => (
            <SelectItem key={wallet.id} value={wallet.id}>{wallet.name}</SelectItem>
          ))}
        </SelectContent>
      </Select>
      {selectedId && (
        <Hint label={t('assets.clearWalletFilter')}>
          <Button
            type="button"
            variant="ghost"
            onClick={() => onSelect(null)}
            aria-label={t('assets.clearWalletFilter')}
            className="size-11 p-0 sm:size-9"
          >
            <X size={15} aria-hidden="true" />
          </Button>
        </Hint>
      )}
    </div>
  )
}

export function UnavailableWalletNotice({
  wallets,
  selectedId,
}: {
  wallets: AssetGroup[] | undefined
  selectedId: string | null
}) {
  const { t } = useTranslation()
  if (!selectedId || !wallets || wallets.some((wallet) => wallet.id === selectedId)) return null
  return <Alert>{t('assets.walletUnavailableHint')}</Alert>
}
