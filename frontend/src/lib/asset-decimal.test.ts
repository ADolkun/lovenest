import { describe, expect, it } from 'vitest'

import { exactDecimal, roundedDecimal, untouched } from '@/lib/asset-decimal'
import { parseAmountInput } from '@/lib/format'

const sent = (text: string, locale: string) => exactDecimal(text, locale, parseAmountInput(text, locale))

describe('exactDecimal', () => {
  it('sends a number when a double holds every typed digit', () => {
    expect(sent('10', 'en-US')).toBe(10)
    expect(sent('1,234.50', 'en-US')).toBe(1234.5)
    expect(sent('0,000000000000000001', 'de-DE')).toBe(1e-18)
    expect(sent('5.25', 'ro-RO')).toBe(5.25)
  })

  it('sends the typed text when a double would drop digits', () => {
    expect(sent('1.123456789012345678', 'en-US')).toBe('1.123456789012345678')
    expect(sent('1.234,123456789012345678', 'de-DE')).toBe('1234.123456789012345678')
  })

  it('keeps no more decimals than the columns hold', () => {
    expect(sent('1.1234567890123456789', 'en-US')).toBe('1.123456789012345678')
  })

  it('sends nothing for text that could not be read', () => {
    expect(sent('', 'en-US')).toBeNull()
    expect(sent('12,5,0', 'en-US')).toBeNull()
  })
})

describe('roundedDecimal', () => {
  it('leaves a quantity or unit price as typed and rounds money to its scale', () => {
    expect(roundedDecimal(0.123456789012, 18)).toBe(0.123456789012)
    expect(roundedDecimal(1.005, 2)).toBe(1.01)
    expect(roundedDecimal(1e21, 2)).toBeNull()
  })
})

describe('untouched', () => {
  it('sends back a number a double holds exactly, and leaves out one it may have rounded', () => {
    expect(untouched(1000.5)).toBe(1000.5)
    expect(untouched(0.123456789012)).toBe(0.123456789012)
    expect(untouched(1000000)).toBe(1000000)
    expect(untouched(1.1234567890123457)).toBeUndefined()
  })
})
