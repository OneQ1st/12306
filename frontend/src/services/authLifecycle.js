// Application composition: only this layer connects transport events to UI state.
export function installAuthLifecycle({ onUnauthorized, userStore, router, onNavigationError = console.error }) {
  let redirecting = false
  return onUnauthorized(() => {
    userStore.clearAuthSession()
    if (redirecting || router.currentRoute.value.path === '/login') return
    redirecting = true
    Promise.resolve().then(() => router.replace('/login'))
      .catch(onNavigationError)
      .finally(() => { redirecting = false })
  })
}
