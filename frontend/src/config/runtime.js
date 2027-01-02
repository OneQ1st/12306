// Resolve platform details here; transport and views do not inspect Electron.
export function createRuntimeConfig({ windowObject = globalThis.window, dev = false } = {}) {
  const electronProduction = !!windowObject?.electronAPI && !dev
  const getBaseURL = () => electronProduction
    ? windowObject.electronAPI.getBackendUrl?.() || 'http://127.0.0.1:8000/api/v1'
    : '/api/v1'

  const getTerminalLogsWsUrl = (token = '') => {
    let base
    if (electronProduction) {
      base = getBaseURL().replace(/^http:/, 'ws:').replace(/^https:/, 'wss:')
    } else {
      const location = windowObject?.location
      const protocol = location?.protocol === 'https:' ? 'wss:' : 'ws:'
      base = `${protocol}//${location?.host || 'localhost'}/api/v1`
    }
    const url = `${base}/logs/ws/terminal`
    return token ? `${url}?token=${encodeURIComponent(token)}` : url
  }

  return { getBaseURL, getTerminalLogsWsUrl }
}

export const runtimeConfig = createRuntimeConfig({ dev: import.meta.env?.DEV ?? false })
