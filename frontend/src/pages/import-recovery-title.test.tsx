import { expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import ImportPage from '@/pages/import'
import { renderWithProviders } from '@/test/utils'

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ current: { id: 'workspace', name: 'Household' }, canWrite: true, hasModule: () => true }),
}))
vi.mock('@/components/recovery-evidence-panel', () => ({ RecoveryEvidencePanel: () => null }))
vi.mock('@/components/evidence-import-panel', () => ({ EvidenceImportPanel: () => null }))

it.each([
  ['recovery', 'Recovery evidence'],
  ['opening_lots', 'Backfill opening lots'],
  ['evidence', 'Review investment sources'],
])('titles the %s investment import after what it does', (mode, title) => {
  renderWithProviders(<ImportPage />, { route: `/import?tab=investments&mode=${mode}` })
  expect(screen.getByRole('heading', { level: 1, name: title })).toBeInTheDocument()
})
