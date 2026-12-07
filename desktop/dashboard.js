'use strict'

const { WebContentsView } = require('electron')
const { sameSite, shouldPreloadDashboard } = require('./lib')
const { bindDashboardAgent } = require('./agent-terminal')

/**
 * `makeView` is for the unit test (lib.test.js has no Electron): the app
 * leaves it out and gets a real WebContentsView.
 */
function hostDashboard(win, url, guardNavigation, openAgent, makeView = (options) => new WebContentsView(options)) {
  let view
  let wanted = false
  let ready = false
  let loading = false
  // The Dashboard was asked for again while a load was still ending.
  let askedAgain = false
  const entry = new URL('/', url).href
  let titleHeight = 34
  let pending

  const layout = () => {
    if (!view) return
    const { width, height } = win.getContentBounds()
    view.setBounds({ x: 0, y: titleHeight, width, height: Math.max(0, height - titleHeight) })
  }
  const updateVisibility = () => {
    if (!view || win.isDestroyed()) return
    const visible = wanted && ready
    if (view.getVisible() === visible) return
    view.setVisible(visible)
    const contents = visible ? view.webContents : win.webContents
    contents.focus()
  }
  const deliverRecord = () => {
    const contents = view?.webContents
    if (!ready || !pending || !contents || contents.isDestroyed() || contents.isLoadingMainFrame() || !sameSite(url, contents.getURL())) return
    const id = pending
    pending = undefined
    // Its own router reads this validated ID on mount or on receipt of the event.
    void contents.executeJavaScript(
      `window.__spDashboardRecord = ${JSON.stringify(id)}; window.dispatchEvent(new Event('sp-dashboard-record'))`,
    ).catch(() => {})
  }

  function loadEntry(contents) {
    if (ready || contents.isDestroyed()) return
    if (loading) {
      // A load that failed is over for the page (it showed its error) a moment
      // before its promise settles here. An open in that moment used to be
      // dropped: the Dashboard stayed on «Loading» until it was opened again.
      // It is remembered, and the entry is loaded once that load has ended.
      askedAgain = true
      return
    }
    loading = true
    askedAgain = false
    let reachedEntry = false
    let finished = false
    const navigate = (_event, at, status) => {
      reachedEntry = at === entry && status >= 200 && status < 300
    }
    const finish = () => { finished = reachedEntry && contents.getURL() === entry }
    contents.on('did-navigate', navigate)
    contents.on('did-finish-load', finish)
    void contents.loadURL(entry).then(() => {
      if (!finished || contents.isDestroyed()) return
      ready = true
      deliverRecord()
      updateVisibility()
    }, () => {
      // A later open can retry. The loading state and queued record stay.
    }).finally(() => {
      contents.removeListener('did-navigate', navigate)
      contents.removeListener('did-finish-load', finish)
      loading = false
      if (askedAgain && !ready) loadEntry(contents)
    })
  }

  function ensureView() {
    if (win.isDestroyed()) return
    if (!view) {
      view = makeView({
        webPreferences: {
          session: win.webContents.session,
          contextIsolation: true,
          sandbox: true,
          nodeIntegration: false,
        },
      })
      const contents = view.webContents
      guardNavigation(contents)
      bindDashboardAgent(contents, url, openAgent)
      contents.on('did-stop-loading', deliverRecord)
      view.setVisible(false)
      win.contentView.addChildView(view)
      layout()
    }
    loadEntry(view.webContents)
  }

  win.webContents.on('did-start-navigation', (details) => {
    if (details.isMainFrame && !details.isSameDocument) {
      wanted = false
      view?.setVisible(false)
    }
  })
  win.on('resize', layout)
  win.on('closed', () => {
    const contents = view?.webContents
    if (contents && !contents.isDestroyed()) contents.close()
  })

  return {
    preload: ensureView,
    show(visible, height) {
      titleHeight = height
      wanted = visible
      if (visible) ensureView()
      layout()
      updateVisibility()
    },
    open(id) {
      pending = id
      deliverRecord()
    },
  }
}

module.exports = { hostDashboard, shouldPreloadDashboard }
