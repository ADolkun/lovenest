import { describe, expect, it } from 'vitest'
import { screen } from '@testing-library/react'

import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { renderWithProviders } from '@/test/utils'

describe('DialogContent column', () => {
  it('holds to the dialog, so long unwrapped text cannot push controls off it', () => {
    renderWithProviders(
      <Dialog open>
        <DialogContent>
          <DialogTitle>Connection settings</DialogTitle>
          <DialogDescription>Choose what to sync.</DialogDescription>
        </DialogContent>
      </Dialog>,
    )

    // jsdom lays nothing out: an implicit grid column would grow to the longest nowrap line.
    expect(screen.getByRole('dialog')).toHaveClass('grid', 'grid-cols-1')
  })
})
