import React, { useState, useEffect } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import { useAuth, SKIP_SSO_KEY } from '../contexts/AuthContext'
import { authApi, oidcLoginUrl } from '../api/auth'
import './LoginPage.css'

// Shown for the fixed reason codes the backend puts in /login?error=oidc_<reason>
const SSO_ERRORS = {
  oidc_no_account: 'Your single sign-on account has no Hermes user. Ask an administrator to add your email.',
  oidc_disabled: 'This Hermes account is disabled.',
  oidc_subject: 'This Hermes account is linked to a different single sign-on identity.',
  oidc_email: 'Single sign-on did not return a verified email address.',
  oidc_denied: 'Single sign-on was cancelled or denied.',
  oidc_unavailable: 'Single sign-on is unavailable right now.',
  oidc_state: 'The sign-in session expired. Please try again.',
  oidc_failed: 'Single sign-on failed. Please try again.'
}

function LoginPage() {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [error, setError] = useState(null)

  const { login, isAuthenticated } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()

  const params = new URLSearchParams(location.search)
  const ssoError = SSO_ERRORS[params.get('error')] || null
  const wantsLocal = params.get('local') === '1'
  const [ssoAvailable, setSsoAvailable] = useState(false)
  // Hold the form back until we know whether to redirect, so it does not flash
  const [ssoChecked, setSsoChecked] = useState(false)
  const next = location.state?.from?.pathname || '/'

  useEffect(() => {
    let cancelled = false
    authApi.oidcStatus()
      .then((response) => {
        if (cancelled) return
        const enabled = !!response.data?.enabled
        setSsoAvailable(enabled)
        // Skip the form and go straight to the provider, unless the user just signed out,
        // came back with an SSO error, or explicitly asked for the local form (break-glass).
        const skip = sessionStorage.getItem(SKIP_SSO_KEY) === '1'
        if (enabled && !skip && !wantsLocal && !params.get('error')) {
          window.location.assign(oidcLoginUrl(next))
          return
        }
        setSsoChecked(true)
      })
      .catch(() => {
        if (!cancelled) setSsoChecked(true)
      })
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Redirect if already authenticated
  React.useEffect(() => {
    if (isAuthenticated) {
      const from = location.state?.from?.pathname || '/'
      navigate(from, { replace: true })
    }
  }, [isAuthenticated, navigate, location])

  const handleSubmit = async (e) => {
    e.preventDefault()
    setError(null)
    setIsSubmitting(true)

    const result = await login(email, password)

    if (result.success) {
      const from = location.state?.from?.pathname || '/'
      navigate(from, { replace: true })
    } else {
      setError(result.error)
    }

    setIsSubmitting(false)
  }

  if (!ssoChecked && !isAuthenticated) {
    return (
      <div className="login-page">
        <div className="login-container">
          <div className="login-header">
            <h1>Hermes</h1>
            <p>Signing in...</p>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="login-page">
      <div className="login-container">
        <div className="login-header">
          <h1>Hermes</h1>
          <p>Customer Intelligence Platform</p>
        </div>

        {ssoAvailable && (
          <a className="login-button login-sso-button" href={oidcLoginUrl(next)}>
            Sign in with single sign-on
          </a>
        )}

        <form onSubmit={handleSubmit} className="login-form">
          {ssoError && (
            <div className="login-error" role="alert">
              {ssoError}
            </div>
          )}
          {error && (
            <div className="login-error">
              {error}
            </div>
          )}

          <div className="form-group">
            <label htmlFor="email">Email</label>
            <input
              type="email"
              id="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="Enter your email"
              required
              autoComplete="email"
              disabled={isSubmitting}
            />
          </div>

          <div className="form-group">
            <label htmlFor="password">Password</label>
            <input
              type="password"
              id="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter your password"
              required
              autoComplete="current-password"
              disabled={isSubmitting}
            />
          </div>

          <button
            type="submit"
            className="login-button"
            disabled={isSubmitting}
          >
            {isSubmitting ? 'Signing in...' : 'Sign In'}
          </button>
        </form>

        <div className="login-footer">
          <p>Contact your administrator if you need access.</p>
        </div>
      </div>
    </div>
  )
}

export default LoginPage
