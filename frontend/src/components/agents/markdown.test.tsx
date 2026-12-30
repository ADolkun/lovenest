import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import { Markdown } from '@/components/agents/markdown'
import { renderWithProviders } from '@/test/utils'

// A chart's shares follow the workspace number format, which the app shell
// provides through the signed-in user.
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

const fence = (body: string) => '```securo-chart\n' + body + '\n```'

describe('Markdown securo-chart blocks', () => {
  it('draws a chart in place of the code block, not inside it', () => {
    const spec = { type: 'breakdown', title: 'Where it went', data: [{ name: 'Rent', value: 3 }, { name: 'Food', value: 1 }] }
    renderWithProviders(<Markdown>{`Here it is.\n\n${fence(JSON.stringify(spec))}`}</Markdown>)
    const chart = screen.getByText('Where it went').closest('figure')!
    // In the <pre> it took the code block's frame, monospace font and whitespace.
    expect(chart.closest('pre')).toBeNull()
    expect(document.querySelector('pre')).toBeNull()
    expect(screen.getByText('Rent')).toBeInTheDocument()
  })

  it('keeps a body that is not JSON as a code block, so what the model sent stays readable', () => {
    renderWithProviders(<Markdown>{fence('{ not json')}</Markdown>)
    expect(screen.getByText('{ not json').closest('pre')).not.toBeNull()
  })
})

describe('Markdown pictures', () => {
  it.each([
    ['inline', '![A cat](https://example.com/p.png)'],
    ['by reference', '![A cat][r]\n\n[r]: https://example.com/p.png'],
  ])('shows a picture given %s as a link', (_form, body) => {
    renderWithProviders(<Markdown>{body}</Markdown>)
    expect(document.querySelector('img')).toBeNull()
    const link = screen.getByRole('link', { name: 'A cat' })
    expect(link).toHaveAttribute('href', 'https://example.com/p.png')
    expect(link).toHaveAttribute('target', '_blank')
  })

  it('names a picture without alt text by its address', () => {
    renderWithProviders(<Markdown>{'![](https://example.com/p.png)'}</Markdown>)
    expect(screen.getByRole('link', { name: 'https://example.com/p.png' })).toBeInTheDocument()
  })

  it.each([
    ['another site', 'https://example.com/page'],
    ['a page in the app', '/budgets'],
  ])('keeps the link around a picture to %s', (_target, href) => {
    renderWithProviders(<Markdown>{`[![A cat](https://example.com/p.png)](${href})`}</Markdown>)
    expect(screen.getAllByRole('link')).toHaveLength(1)
    expect(screen.getByRole('link', { name: 'A cat' })).toHaveAttribute('href', href)
  })

  it('shows only the words of a picture without a usable address', () => {
    renderWithProviders(<Markdown>{'![A cat](data:image/png;base64,AAAA)'}</Markdown>)
    expect(screen.getByText('A cat')).toBeInTheDocument()
    expect(document.querySelector('a')).toBeNull()
  })
})
