import { formatExactDecimal, localeSeparators } from '@/lib/format'
import type { Asset, AssetTransaction } from '@/types'

export function isTrade(tx: AssetTransaction): boolean {
  return tx.kind === 'buy' || tx.kind === 'sell'
}

/** Whether a row moved units or money by an amount nobody knows: a movement, or a trade without a price. */
export function hasUnknownCash(tx: AssetTransaction): boolean {
  return tx.kind !== 'split' && (!isTrade(tx) || tx.price === null)
}

/** A movement's quantity with every digit the source wrote, in the display format's decimal mark. */
export function formatMovementUnits(tx: AssetTransaction, locale: string): string {
  return formatExactDecimal(tx.quantity_exact ?? String(tx.quantity)).replace('.', localeSeparators(locale).decimal)
}

/**
 * The chain and address of a watched wallet's native coin, which the trace page
 * takes. A token holding appends its contract and has no trace of its own.
 */
export function watchedAddress(asset: Pick<Asset, 'source' | 'external_id'>): [string, string] | null {
  const parts = asset.source === 'onchain' ? (asset.external_id?.split(':') ?? []) : []
  return parts.length === 2 ? [parts[0], parts[1]] : null
}
