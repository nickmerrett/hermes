import React, { useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'
import { authApi } from '../api/auth'
import './LoginPage.css'

// Landing page after the backend finished single sign-on. The URL carries a one-time ticket
// (never a token); swap it for Hermes tokens, then go where the user was heading.
function SsoCallbackPage() {
  const [searchParams] = useSearchParams()
  const { loginWithTokens } = useAuth()
  const navigate = useNavigate()
  const [failed, setFailed] = useState(false)
  // React StrictMode runs effects twice in development, and a ticket is single-use
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true

    const ticket = searchParams.get('ticket')
    const rawNext = searchParams.get('next') || '/'
    // Same-site relative paths only
    const next = rawNext.startsWith('/') && !rawNext.startsWith('//') ? rawNext : '/'

    if (!ticket) {
      setFailed(true)
      return
    }

    authApi.oidcExchange(ticket)
      .then((response) => {
        const { access_token, refresh_token } = response.data
        loginWithTokens(access_token, refresh_token)
        navigate(next, { replace: true })
      })
      .catch(() => setFailed(true))
  }, [searchParams, loginWithTokens, navigate])

  return (
    <div className="login-page">
      <div className="login-container">
        <div className="login-header">
          <h1>Hermes</h1>
          <p>{failed ? 'Sign-in failed.' : 'Signing in...'}</p>
        </div>
        {failed && (
          <div className="login-footer">
            <p><a href="/login?error=oidc_failed">Back to sign in</a></p>
          </div>
        )}
      </div>
    </div>
  )
}

export default SsoCallbackPage
