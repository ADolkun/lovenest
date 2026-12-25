import { screen, waitFor } from '@testing-library/react'
import { AxiosError, AxiosHeaders } from 'axios'
import { Route, Routes, useLocation } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { markReviewOnConnect } from '@/lib/account-allowlist'
import { renderWithProviders, t } from '@/test/utils'
import OAuthCallbackPage from './oauth-callback'

const api = vi.hoisted(() => ({
  handleCallback: vi.fn(),
  toastSuccess: vi.fn(),
  toastWarning: vi.fn(),
  toastError: vi.fn(),
}))
vi.mock('@/lib/api', () => ({
  connections: { handleCallback: api.handleCallback },
  quotas: { mine: () => Promise.resolve({ enforced: true, info_url: null, counters: [] }) },
}))
vi.mock('@/lib/invalidate-queries', () => ({ invalidateSyncedRecords: vi.fn() }))
vi.mock('sonner', () => ({
  toast: { success: api.toastSuccess, warning: api.toastWarning, error: api.toastError },
}))

beforeEach(() => {
  vi.resetAllMocks()
  sessionStorage.clear()
})

it('warns instead of reporting success when only the first import failed', async () => {
  // The callback answers with the connection kept in error: the bank
  // authorization is not spent, so the message must not read as a failure to
  // connect (issue #1406).
  api.handleCallback.mockResolvedValue({ id: 'connection-1', status: 'error' })
  renderWithProviders(<OAuthCallbackPage />, {
    route: '/oauth/callback?code=synthetic-code&state=synthetic-state',
  })

  await waitFor(() =>
    expect(api.toastWarning).toHaveBeenCalledWith(t('accounts.connectedImportFailed')),
  )
  expect(api.toastSuccess).not.toHaveBeenCalled()
})

function refused(status: number, detail: unknown): AxiosError {
  const config = { headers: new AxiosHeaders() }
  return new AxiosError('refused', undefined, config, undefined, {
    status, statusText: '', headers: {}, config, data: { detail },
  })
}

it('says the connection limit filled when the bank comes back refused (#1972)', async () => {
  api.handleCallback.mockRejectedValue(refused(403, {
    code: 'quota_exceeded', counter: 'max_bank_connections', current: 1, maximum: 1, message: 'x',
  }))
  renderWithProviders(<OAuthCallbackPage />, {
    route: '/oauth/callback?code=synthetic-code&state=synthetic-state',
  })

  await waitFor(() =>
    expect(api.toastError).toHaveBeenCalledWith(t('quota.reached.max_bank_connections', { maximum: 1, count: 1 }), undefined),
  )
  expect(api.toastError).not.toHaveBeenCalledWith(t('accounts.connectError'))
})

it('shows the message of a coded refusal instead of "[object Object]"', async () => {
  api.handleCallback.mockRejectedValue(refused(400, { code: 'something_else', message: 'The bank said no' }))
  renderWithProviders(<OAuthCallbackPage />, {
    route: '/oauth/callback?code=synthetic-code&state=synthetic-state',
  })

  await waitFor(() => expect(api.toastError).toHaveBeenCalledWith('The bank said no'))
})

function Accounts() {
  return <div>Back to accounts{useLocation().search}</div>
}

function renderCallback() {
  return renderWithProviders(
    <Routes>
      <Route path="/oauth/callback" element={<OAuthCallbackPage />} />
      <Route path="/accounts" element={<Accounts />} />
    </Routes>,
    { route: '/oauth/callback?code=synthetic-code&state=synthetic-state' },
  )
}

it('opens the account review after a review-first connect', async () => {
  markReviewOnConnect()
  api.handleCallback.mockResolvedValue({ id: 'connection-1', status: 'active', settings: { account_allowlist: [] } })
  renderCallback()

  expect(await screen.findByText('Back to accounts?review=connection-1')).toBeInTheDocument()
})

it('leaves a reauthorised connection alone when no review was asked for', async () => {
  api.handleCallback.mockResolvedValue({ id: 'connection-1', status: 'active', settings: { account_allowlist: [] } })
  renderCallback()

  expect(await screen.findByText('Back to accounts')).toBeInTheDocument()
})

it('shows the bounded sync conflict and returns to accounts to restart reconnect', async () => {
  const message = 'Connection sync in progress. Please try again shortly.'
  api.handleCallback.mockRejectedValue(refused(409, { code: 'sync_in_progress', message }))
  renderCallback()

  await waitFor(() => expect(api.toastError).toHaveBeenCalledWith(message))
  expect(await screen.findByText('Back to accounts')).toBeInTheDocument()
  expect(api.handleCallback).toHaveBeenCalledExactlyOnceWith('synthetic-code', '', 'synthetic-state')
  expect(sessionStorage.getItem('oauth-submitted:synthetic-code:synthetic-state')).toBeNull()
})
