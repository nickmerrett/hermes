/**
 * Tests for single sign-on in the UI: the login page redirect / button / error
 * messages, and the callback page that swaps a one-time ticket for tokens.
 */

import React from 'react'
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { server } from '../../../src/mocks/server'
import LoginPage from '../../../src/pages/LoginPage'
import SsoCallbackPage from '../../../src/pages/SsoCallbackPage'
import { AuthProvider, SKIP_SSO_KEY } from '../../../src/contexts/AuthContext'

const API = '/api'

function token(payload) {
  const enc = (o) => btoa(JSON.stringify(o))
  return `${enc({ alg: 'HS256', typ: 'JWT' })}.${enc(payload)}.sig`
}
const accessToken = token({ sub: '1', email: 'nick@example.com', role: 'user', exp: Math.floor(Date.now() / 1000) + 3600 })

function Home() {
  return <div data-testid="home">Home</div>
}
function Analytics() {
  return <div data-testid="analytics">Analytics</div>
}

function renderAt(path) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/auth/callback" element={<SsoCallbackPage />} />
          <Route path="/" element={<Home />} />
          <Route path="/analytics" element={<Analytics />} />
        </Routes>
      </AuthProvider>
    </MemoryRouter>
  )
}

function ssoStatus(enabled) {
  server.use(http.get(`${API}/auth/oidc/status`, () => HttpResponse.json({ enabled })))
}

describe('LoginPage with single sign-on', () => {
  let assign

  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, assign })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('redirects straight to the provider when SSO is enabled (no login screen)', async () => {
    ssoStatus(true)
    renderAt('/login')
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1))
    expect(assign.mock.calls[0][0]).toBe('/api/auth/oidc/login?next=%2F')
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument()
  })

  it('does not redirect when SSO is not configured, and shows the normal form', async () => {
    ssoStatus(false)
    renderAt('/login')
    expect(await screen.findByLabelText(/password/i)).toBeInTheDocument()
    expect(assign).not.toHaveBeenCalled()
    expect(screen.queryByText(/single sign-on/i)).not.toBeInTheDocument()
  })

  it('falls back to the normal form when the status call fails', async () => {
    server.use(http.get(`${API}/auth/oidc/status`, () => HttpResponse.error()))
    renderAt('/login')
    expect(await screen.findByLabelText(/password/i)).toBeInTheDocument()
    expect(assign).not.toHaveBeenCalled()
  })

  it('shows the local form plus an SSO button for ?local=1 (break-glass)', async () => {
    ssoStatus(true)
    renderAt('/login?local=1')
    expect(await screen.findByLabelText(/password/i)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /single sign-on/i })).toBeInTheDocument()
    expect(assign).not.toHaveBeenCalled()
  })

  it('does not bounce back to the provider right after logging out', async () => {
    ssoStatus(true)
    sessionStorage.setItem(SKIP_SSO_KEY, '1')
    renderAt('/login')
    expect(await screen.findByLabelText(/password/i)).toBeInTheDocument()
    expect(assign).not.toHaveBeenCalled()
  })

  it('shows a clear message instead of redirecting in a loop when SSO failed', async () => {
    ssoStatus(true)
    renderAt('/login?error=oidc_no_account')
    expect(await screen.findByRole('alert')).toHaveTextContent(/no Hermes user/i)
    expect(assign).not.toHaveBeenCalled()
  })

  it('ignores unknown error codes (does not echo query text into the page)', async () => {
    ssoStatus(false)
    renderAt('/login?error=<img src=x onerror=alert(1)>')
    expect(await screen.findByLabelText(/password/i)).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(document.querySelector('img')).toBeNull()
  })
})

describe('SsoCallbackPage', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })

  it('exchanges the ticket, stores tokens and goes to the requested page', async () => {
    let received
    server.use(http.post(`${API}/auth/oidc/exchange`, async ({ request }) => {
      received = await request.json()
      return HttpResponse.json({ access_token: accessToken, refresh_token: 'refresh-1', token_type: 'bearer', expires_in: 1800 })
    }))
    sessionStorage.setItem(SKIP_SSO_KEY, '1')

    renderAt('/auth/callback?ticket=abc123&next=%2Fanalytics')

    expect(await screen.findByTestId('analytics')).toBeInTheDocument()
    expect(received).toEqual({ ticket: 'abc123' })
    expect(localStorage.getItem('hermes_access_token')).toBe(accessToken)
    expect(localStorage.getItem('hermes_refresh_token')).toBe('refresh-1')
    expect(sessionStorage.getItem(SKIP_SSO_KEY)).toBeNull()
  })

  it('only ever redirects to same-site paths', async () => {
    server.use(http.post(`${API}/auth/oidc/exchange`, () =>
      HttpResponse.json({ access_token: accessToken, refresh_token: 'r', token_type: 'bearer', expires_in: 1800 })))
    renderAt('/auth/callback?ticket=abc&next=%2F%2Fevil.example.com')
    expect(await screen.findByTestId('home')).toBeInTheDocument()
  })

  it('spends the single-use ticket only once even when effects run twice (StrictMode)', async () => {
    let calls = 0
    server.use(http.post(`${API}/auth/oidc/exchange`, () => {
      calls += 1
      if (calls > 1) return HttpResponse.json({ detail: 'Invalid or expired sign-in ticket' }, { status: 401 })
      return HttpResponse.json({ access_token: accessToken, refresh_token: 'r', token_type: 'bearer', expires_in: 1800 })
    }))
    render(
      <React.StrictMode>
        <MemoryRouter initialEntries={['/auth/callback?ticket=once']}>
          <AuthProvider>
            <Routes>
              <Route path="/auth/callback" element={<SsoCallbackPage />} />
              <Route path="/" element={<Home />} />
            </Routes>
          </AuthProvider>
        </MemoryRouter>
      </React.StrictMode>
    )
    expect(await screen.findByTestId('home')).toBeInTheDocument()
    expect(calls).toBe(1)
  })

  it('shows a failure and stores nothing when the ticket is rejected', async () => {
    server.use(http.post(`${API}/auth/oidc/exchange`, () =>
      HttpResponse.json({ detail: 'Invalid or expired sign-in ticket' }, { status: 401 })))
    renderAt('/auth/callback?ticket=stale')
    expect(await screen.findByText(/sign-in failed/i)).toBeInTheDocument()
    expect(localStorage.getItem('hermes_access_token')).toBeNull()
  })

  it('fails without calling the API when there is no ticket', async () => {
    const called = vi.fn()
    server.use(http.post(`${API}/auth/oidc/exchange`, () => { called(); return HttpResponse.json({}) }))
    renderAt('/auth/callback')
    expect(await screen.findByText(/sign-in failed/i)).toBeInTheDocument()
    expect(called).not.toHaveBeenCalled()
  })
})
