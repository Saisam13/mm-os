import React, { useEffect, useRef, useState } from 'react'
import { useAuth } from '../auth/AuthContext'
import { mmosApi } from '../api'
import './AssistantLauncher.css'

// Keep the frame mounted when minimized so navigation and reopening preserve chat.
export function AssistantLauncher() {
  const { me } = useAuth()
  const service = me?.services.find((item) => item.slug === 'erp-assistant')
  // Key the session to the identity and endpoint so neither can reuse an old frame.
  return service ? <AssistantChat key={`${me!.user.id}:${service.base_url}`} baseUrl={service.base_url} /> : null
}

function AssistantChat({ baseUrl }: { baseUrl: string }) {
  const [open, setOpen] = useState(false)
  const [started, setStarted] = useState(false)
  const [frameUrl, setFrameUrl] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [openingFull, setOpeningFull] = useState(false)
  const [retry, setRetry] = useState(0)
  const trigger = useRef<HTMLButtonElement>(null)
  const closeButton = useRef<HTMLButtonElement>(null)
  const alive = useRef(true)
  const fullPending = useRef(false)
  const blocked = window.location.protocol === 'https:' && new URL(baseUrl, window.location.href).protocol === 'http:'

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])

  useEffect(() => {
    if (!started || blocked) return
    let cancelled = false
    setLoading(true)
    setError(null)
    setFrameUrl(null)
    mmosApi.mintServiceToken('erp-assistant')
      .then((result) => { if (!cancelled) setFrameUrl(result.launch_url) })
      .catch((reason) => {
        if (!cancelled) {
          setError(reason instanceof Error ? reason.message : 'Could not open ERP Assistant. Please try again.')
          setLoading(false)
        }
      })
    return () => { cancelled = true }
  }, [started, blocked, retry])

  // Keyboard users enter the panel at its controls; closing returns to the launcher.
  useEffect(() => { if (open) closeButton.current?.focus() }, [open])
  const minimize = () => {
    setOpen(false)
    trigger.current?.focus()
  }

  const openFull = async () => {
    if (fullPending.current) return
    // Open synchronously with the click so popup blockers do not lose the handoff.
    const target = window.open('about:blank', '_blank')
    if (!target) {
      setError('Your browser blocked the new tab. Allow popups for MM OS and try again.')
      return
    }
    target.opener = null
    fullPending.current = true
    setOpeningFull(true)
    setError(null)
    try {
      const result = await mmosApi.mintServiceToken('erp-assistant')
      if (!alive.current) { target.close(); return }
      target.location.replace(result.launch_url)
    } catch (reason) {
      target.close()
      if (alive.current) setError(reason instanceof Error ? reason.message : 'Could not open ERP Assistant. Please try again.')
    } finally {
      fullPending.current = false
      if (alive.current) setOpeningFull(false)
    }
  }

  return (
    <div className="assistant-widget">
      {started && (
        <section id="erp-assistant-chat" className="assistant-chat" role="dialog" aria-label="ERP Assistant chat" hidden={!open}
          onKeyDown={(event) => { if (event.key === 'Escape') { event.stopPropagation(); minimize() } }}>
          <header className="assistant-chat-header">
            <ChatIcon />
            <div className="assistant-chat-heading"><h2>ERP Assistant</h2><span>Ask a question</span></div>
            <button type="button" className="assistant-icon-button" onClick={openFull} disabled={openingFull}
              aria-label="Open full interface in a new tab" title="Open full interface">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true"><path d="M14 3h7v7m0-7L10 14M10 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-5" /></svg>
            </button>
            <button ref={closeButton} type="button" className="assistant-icon-button" onClick={minimize} aria-label="Minimize chat" title="Minimize chat">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true"><path d="M5 12h14" /></svg>
            </button>
          </header>
          <div className="assistant-chat-body">
            {blocked ? (
              <div className="assistant-chat-message">
                <ChatIcon /><h3>Open ERP Assistant</h3>
                <p>For local testing, open the full interface with the chatbot running on your computer. Chat inside MM OS needs an HTTPS chatbot address.</p>
              </div>
            ) : <>
              {loading && <div className="assistant-chat-message" role="status">Opening your chat…</div>}
              {frameUrl && <iframe src={frameUrl} title="ERP Assistant chat" referrerPolicy="no-referrer" allow="microphone"
                onLoad={() => setLoading(false)} onError={() => { setLoading(false); setError('Chat could not load here. Try the full interface.') }} />}
            </>}
          </div>
          {error && <div className="assistant-chat-error" role="alert">{error}
            {!blocked && <button type="button" className="btn-q" onClick={() => setRetry((value) => value + 1)}>Retry chat</button>}
          </div>}
          <footer className="assistant-chat-footer">
            <span>Need more room?</span>
            <button type="button" className="btn-q" disabled={openingFull} onClick={openFull}>
              {openingFull ? 'Opening…' : 'Open full interface ↗'}
            </button>
          </footer>
        </section>
      )}
      <button ref={trigger} type="button" className="assistant-launcher" aria-label={open ? 'Minimize ERP Assistant' : 'Open ERP Assistant'}
        aria-expanded={open} aria-controls={started ? 'erp-assistant-chat' : undefined}
        onClick={() => { if (open) minimize(); else { setStarted(true); setOpen(true) } }}>
        <ChatIcon /><span>Ask ERP Assistant</span>
      </button>
    </div>
  )
}

function ChatIcon() {
  return <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M21 11.5a8.4 8.4 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7a8.4 8.4 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.4 8.4 0 0 1 3.8-.9h.5a8.5 8.5 0 0 1 8 8v.5Z" /><path d="M8 10h8m-8 4h5" />
  </svg>
}
