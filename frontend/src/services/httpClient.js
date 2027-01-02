// Axios is injected to keep transport testable with no DOM, Router or Store.
export function createHttpClient({ axios, runtime, authStorage }) {
  const unauthorizedListeners = new Set()
  const request = axios.create({ baseURL: runtime.getBaseURL(), timeout: 60000 })

  request.interceptors.request.use((config) => {
    const token = authStorage.getAccessToken()
    if (token) {
      config.headers = config.headers || {}
      config.headers.Authorization = `Bearer ${token}`
    }
    return config
  })

  request.interceptors.response.use(
    response => response.data,
    error => {
      if (error.response?.status === 401) {
        for (const listener of unauthorizedListeners) {
          // A UI subscriber must not replace the original transport error.
          try { listener(error) } catch (listenerError) { console.error(listenerError) }
        }
      }
      const message = error.response?.data?.detail || error.message || '请求失败'
      const normalized = new Error(typeof message === 'string' ? message : JSON.stringify(message))
      normalized.status = error.response?.status
      normalized.cause = error
      return Promise.reject(normalized)
    }
  )

  return {
    request,
    onUnauthorized(listener) {
      unauthorizedListeners.add(listener)
      return () => unauthorizedListeners.delete(listener)
    }
  }
}
