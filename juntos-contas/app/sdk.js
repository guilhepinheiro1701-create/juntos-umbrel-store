/*
 * juntos Contas SDK, for the juntos web on the TV and the PC.
 *
 *   <script src="http://umbrel.local:8097/sdk.js"></script>
 *   JuntosContas.signIn()                    // shows a code to approve on the phone
 *   JuntosContas.report({ id: 'tt0111161', type: 'movie', position: 120, duration: 8520,
 *                         title: 'Um Sonho de Liberdade', poster: '...' })
 *   JuntosContas.resumeAt({ id, type, season, episode })   // -> seconds or 0
 *
 * The session token stays in this origin's localStorage; nothing is a cookie.
 */
(function () {
  const BASE = (document.currentScript && new URL(document.currentScript.src).origin) || ''
  const KEY = 'juntos-contas'
  const load = () => { try { return JSON.parse(localStorage.getItem(KEY)) || {} } catch { return {} } }
  const save = (v) => localStorage.setItem(KEY, JSON.stringify(v))
  let state = load()
  let lastSent = 0

  async function call(method, path, body) {
    const res = await fetch(BASE + '/api' + path, {
      method,
      headers: { 'Content-Type': 'application/json', ...(state.token ? { Authorization: 'Bearer ' + state.token } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) throw Object.assign(new Error(data.error || res.status), { status: res.status })
    return data
  }

  function overlay(code) {
    const el = document.createElement('div')
    el.style.cssText = 'position:fixed;inset:0;z-index:2147483647;display:grid;place-items:center;' +
      'background:rgba(0,0,0,.55);backdrop-filter:blur(30px) saturate(1.6);-webkit-backdrop-filter:blur(30px) saturate(1.6);' +
      'font:600 22px -apple-system,system-ui,sans-serif;color:#fff;text-align:center'
    el.innerHTML = '<div style="padding:48px 64px;border-radius:36px;background:rgba(255,255,255,.08);' +
      'border:1px solid rgba(255,255,255,.18);box-shadow:0 0 120px rgba(255,118,64,.35)">' +
      '<div style="opacity:.7">No app juntos do celular: Perfil › Conectar TV</div>' +
      '<div style="font-size:72px;letter-spacing:.3em;margin-top:24px;color:#FF7640">' + code + '</div></div>'
    document.body.appendChild(el)
    return el
  }

  async function signIn(device = 'TV') {
    if (state.token) return state
    const { code } = await call('POST', '/pair/start', { device })
    const el = overlay(code)
    try {
      for (;;) {
        await new Promise((r) => setTimeout(r, 2500))
        const poll = await call('GET', '/pair/poll?code=' + code)
        if (poll.status === 'ok') {
          state = { token: poll.token, profile: poll.profiles[0].id, profiles: poll.profiles }
          save(state)
          return state
        }
      }
    } finally { el.remove() }
  }

  function useProfile(id) { state.profile = id; save(state) }

  async function report(item, force = false) {
    if (!state.token || !state.profile) return
    const t = Date.now()
    if (!force && t - lastSent < 10000) return
    lastSent = t
    await call('PUT', `/profiles/${state.profile}/progress`, { ...item, updated: t }).catch(() => {})
  }

  async function progress() {
    if (!state.token) return []
    return (await call('GET', `/profiles/${state.profile}/progress`)).items
  }

  async function resumeAt({ id, type, season, episode }) {
    const key = type === 'movie' ? id : `${id}:${season}:${episode}`
    const item = (await progress()).find((p) => p.key === key)
    return item && !item.watched ? item.position : 0
  }

  /** Follows a <video>: reports every 10 s, on pause and when the page hides. */
  function track(video, describe) {
    const send = (force) => {
      if (!video.duration || !isFinite(video.duration)) return
      report({ ...describe(), position: video.currentTime, duration: video.duration }, force)
    }
    video.addEventListener('timeupdate', () => send(false))
    video.addEventListener('pause', () => send(true))
    video.addEventListener('ended', () => send(true))
    document.addEventListener('visibilitychange', () => document.hidden && send(true))
  }

  function signOut() { call('POST', '/auth/logout').catch(() => {}); state = {}; save(state) }

  window.JuntosContas = { signIn, signOut, useProfile, report, progress, resumeAt, track, get state() { return state } }
})()
