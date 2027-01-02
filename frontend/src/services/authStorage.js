export const ACCESS_TOKEN_KEY = 'accessToken'

// Resolve lazily so importing modules also works outside a browser.
export function createAuthStorage(getStorage = () => globalThis.window?.localStorage) {
  const getAccessToken = () => getStorage()?.getItem(ACCESS_TOKEN_KEY) || ''
  const setAccessToken = (token) => {
    if (token) getStorage()?.setItem(ACCESS_TOKEN_KEY, token)
    else getStorage()?.removeItem(ACCESS_TOKEN_KEY)
  }
  const clearUser = (userId) => {
    const storage = getStorage()
    const id = userId ?? storage?.getItem('currentUserId')
    if (id != null) storage?.removeItem(`loginStatus_${id}`)
    storage?.removeItem('currentUserId')
    storage?.removeItem('currentUser')
  }
  const saveUser = (user) => {
    if (!user) return clearUser()
    getStorage()?.setItem('currentUserId', String(user.id))
    getStorage()?.setItem('currentUser', JSON.stringify(user))
  }
  const saveLoginStatus = (userId, status) => {
    getStorage()?.setItem(`loginStatus_${userId}`, JSON.stringify(status))
  }
  return { getAccessToken, setAccessToken, clearAccessToken: () => setAccessToken(''),
    saveUser, saveLoginStatus, clearUser }
}

export const authStorage = createAuthStorage()
