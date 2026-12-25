import { formatAmountInput, localeSeparators, roundHalfUp } from '@/lib/format'

/** The scale of the quantity and unit price columns. */
export const ASSET_DECIMALS = 18

/**
 * A parsed number kept at a field's scale. At `ASSET_DECIMALS` it stays as it
 * is: scaling a double by 1e18 changes it instead of rounding it.
 */
export function roundedDecimal(value: number, places: number): number | null {
  return places < ASSET_DECIMALS ? roundHalfUp(value, places) : value
}

const significant = (text: string) => text.replace(/\D/g, '').replace(/^0+/, '').replace(/0+$/, '')

/**
 * What to send for a typed quantity or unit price: `parsed`, or the digits as
 * typed when a double cannot hold them all.
 */
export function exactDecimal(text: string, locale: string, parsed: number | null): number | string | null {
  if (parsed === null) return null
  if (significant(text) === significant(formatAmountInput(parsed, 'en-US', 20))) return parsed
  const [whole, fraction = ''] = text.split(localeSeparators(locale).decimal)
  const digits = (part: string) => part.replace(/\D/g, '')
  return `${parsed < 0 ? '-' : ''}${digits(whole) || '0'}.${digits(fraction).slice(0, ASSET_DECIMALS)}`
}

// A double holds any decimal of this many significant digits exactly.
const HELD_DIGITS = 15

/**
 * What an edit sends for a stored number the field was left at: the number, or
 * nothing, so the stored decimal stays, when the double may have rounded it.
 */
export function untouched(stored: number): number | undefined {
  return significant(formatAmountInput(stored, 'en-US', 20)).length > HELD_DIGITS ? undefined : stored
}
