/**
 * The sidebar subtotal says in text only what changes its meaning, so the
 * account list under it stays in view.
 */
import { screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import { AppLayout } from './app-layout'
import { renderWithProviders, t } from '@/test/utils'

const workspace = vi.hoisted(() => ({ id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner' }))
const state = vi.hoisted(() => ({ currencies: ['USD'] }))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: {
      email: 'synthetic@example.com',
      is_superuser: false,
      preferences: { onboarding_completed: true, currency_display: 'USD' },
    },
    logout: vi.fn(),
    updateUser: vi.fn(),
  }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: workspace,
    workspaces: [workspace],
    switchWorkspace: vi.fn(),
    refresh: vi.fn(),
    hasModule: () => false,
    canWrite: true,
    isLoading: false,
  }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
}))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ isLoading: false, agentsEnabled: false, managedInstance: false }),
}))
vi.mock('@/lib/api', () => ({
  auth: { oidcConfig: async () => ({ enabled: false, local_auth_enabled: true }) },
  admin: {
    defaultColors: async () => ({ light: null, dark: null }),
    numberFormat: async () => ({ format: 'auto' }),
  },
  accounts: {
    list: async () =>
      state.currencies.map((currency) => ({
        id: currency,
        name: `Invented ${currency}`,
        type: 'checking',
        currency,
        current_balance: 100,
        is_closed: false,
      })),
  },
  quotas: { mine: async () => ({ enforced: false, info_url: null, counters: [] }) },
  workspaces: { create: vi.fn() },
  info: { get: async () => ({ features: { agents: false, managed: false } }) },
  notifications: { list: async () => ({ items: [], total: 0, unread_count: 0 }) },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/command-palette', () => ({ CommandPalette: () => null }))
vi.mock('@/components/global-chat-panel', () => ({ GlobalChatPanel: () => null }))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))

beforeEach(() => {
  state.currencies = ['USD']
})

const toggle = () => screen.findByRole('button', { name: new RegExp(t('balanceExplanation.accountAggregate')) })

it('explains a complete subtotal in the hint, not in the sidebar', async () => {
  const { user } = renderWithProviders(<AppLayout />)
  const button = await toggle()
  expect(screen.queryByText(t('balanceExplanation.aggregateHint'))).not.toBeInTheDocument()
  expect(screen.queryByText(t('balanceExplanation.aggregatePartial'))).not.toBeInTheDocument()

  await user.hover(button)
  expect(await screen.findByRole('tooltip')).toHaveTextContent(t('balanceExplanation.aggregateHint'))
})

it('says in text, once, that a subtotal leaves money out', async () => {
  state.currencies = ['USD', 'EUR']
  renderWithProviders(<AppLayout />)
  await toggle()
  expect(await screen.findByText(t('balanceExplanation.aggregatePartial'))).toBeInTheDocument()
  expect(screen.queryByText(t('balanceExplanation.aggregateHint'))).not.toBeInTheDocument()
})
