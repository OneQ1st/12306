import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import { createRuntimeConfig } from '../src/config/runtime.js'
import { createAuthStorage } from '../src/services/authStorage.js'
import { createHttpClient } from '../src/services/httpClient.js'
import { installAuthLifecycle } from '../src/services/authLifecycle.js'

function storageFixture() {
  const values = new Map()
  const storage = { getItem: k => values.get(k) ?? null,
    setItem: (k, v) => values.set(k, String(v)), removeItem: k => values.delete(k) }
  return { values, authStorage: createAuthStorage(() => storage) }
}
function transportFixture() {
  const { authStorage, values } = storageFixture()
  const handlers = {}
  const request = {
    interceptors: {
      request: { use: handler => { handlers.send = handler } },
      response: { use: (ok, fail) => { handlers.ok = ok; handlers.fail = fail } }
    }
  }
  const axios = { create(options) { request.defaults = options; return request } }
  const transport = createHttpClient({ axios, runtime: createRuntimeConfig(), authStorage })
  return { ...transport, handlers, authStorage, values }
}
const source = path => readFileSync(new URL(path, import.meta.url), 'utf8')

test('runtime preserves browser/dev/Electron API and WebSocket addressing', () => {
  const browser = createRuntimeConfig({ windowObject: { location: { protocol: 'https:', host: 'rail.example:8443' } } })
  assert.equal(browser.getBaseURL(), '/api/v1')
  assert.equal(browser.getTerminalLogsWsUrl('a+b/?'), 'wss://rail.example:8443/api/v1/logs/ws/terminal?token=a%2Bb%2F%3F')
  const windowObject = { electronAPI: { getBackendUrl: () => 'http://127.0.0.1:9123/api/v1' }, location: { protocol: 'http:', host: 'localhost:5173' } }
  const electron = createRuntimeConfig({ windowObject })
  assert.equal(electron.getBaseURL(), 'http://127.0.0.1:9123/api/v1')
  assert.equal(electron.getTerminalLogsWsUrl(), 'ws://127.0.0.1:9123/api/v1/logs/ws/terminal')
  assert.equal(createRuntimeConfig({ windowObject, dev: true }).getTerminalLogsWsUrl(), 'ws://localhost:5173/api/v1/logs/ws/terminal')
  assert.equal(createRuntimeConfig({ windowObject: { electronAPI: {} } }).getBaseURL(), 'http://127.0.0.1:8000/api/v1')
  assert.equal(createRuntimeConfig({ windowObject: { electronAPI: { getBackendUrl: () => 'https://api.example/api/v1' } } }).getTerminalLogsWsUrl(), 'wss://api.example/api/v1/logs/ws/terminal')
})

test('auth persistence keeps legacy keys and clears persisted user cache', () => {
  const { authStorage: auth, values } = storageFixture()
  auth.setAccessToken('secret'); auth.saveUser({ id: 7 }); auth.saveLoginStatus(7, { is_logged_in: true })
  assert.equal(values.get('accessToken'), 'secret')
  assert.equal(values.get('currentUserId'), '7')
  assert.equal(auth.getAccessToken(), 'secret')
  auth.clearAccessToken(); auth.clearUser()
  assert.equal(values.size, 0)
  const headless = createAuthStorage(() => undefined)
  assert.equal(headless.getAccessToken(), '')
  headless.setAccessToken('x'); headless.clearUser()
})

test('HTTP injects latest token, unwraps once and keeps errors with status', async () => {
  const { handlers, request, authStorage } = transportFixture()
  assert.equal(request.defaults.timeout, 60000)
  authStorage.setAccessToken('first')
  assert.equal(handlers.send({}).headers.Authorization, 'Bearer first')
  authStorage.setAccessToken('second')
  assert.equal(handlers.send({ headers: { Accept: 'application/json' } }).headers.Authorization, 'Bearer second')
  const body = { success: true, trains: [] }
  assert.equal(handlers.ok({ data: body }), body)
  const original = { response: { status: 503, data: { detail: 'unavailable' } } }
  await assert.rejects(handlers.fail(original), e => e.message === 'unavailable' && e.status === 503 && e.cause === original)
})

test('only 401 emits; HTTP alone never mutates auth, Store or navigation', async () => {
  const { handlers, onUnauthorized, authStorage } = transportFixture()
  authStorage.setAccessToken('preserved')
  let events = 0
  const unsubscribe = onUnauthorized(() => { events++ })
  for (const error of [{ message: 'network' }, { message: 'timeout', code: 'ECONNABORTED' }, { code: 'ERR_CANCELED' }, { response: { status: 403 } }, { response: { status: 500 } }]) {
    await assert.rejects(handlers.fail(error))
  }
  assert.equal(events, 0)
  await assert.rejects(handlers.fail({ response: { status: 401 } }))
  assert.equal(events, 1)
  assert.equal(authStorage.getAccessToken(), 'preserved')
  unsubscribe()
  await assert.rejects(handlers.fail({ response: { status: 401 } }))
  assert.equal(events, 1)
})

test('initialization coordinates Store cleanup and deduplicated router replacement', async () => {
  const fixture = transportFixture()
  fixture.authStorage.setAccessToken('expired')
  fixture.authStorage.saveUser({ id: 9 })
  let clears = 0; let redirects = 0
  const dispose = installAuthLifecycle({ onUnauthorized: fixture.onUnauthorized,
    userStore: { clearAuthSession() { clears++; fixture.authStorage.clearAccessToken(); fixture.authStorage.clearUser() } },
    router: { currentRoute: { value: { path: '/create-task' } }, replace(path) { assert.equal(path, '/login'); redirects++ } } })
  await Promise.all([401, 401].map(status => assert.rejects(fixture.handlers.fail({ response: { status } }))))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(clears, 2); assert.equal(redirects, 1); assert.equal(fixture.values.size, 0)
  dispose()
})

test('compatibility facade forwards monitor timeout/signal and query response untouched', async () => {
  const fixture = transportFixture()
  let last
  fixture.request.get = async (path, options) => {
    last = { path, options }
    return fixture.handlers.ok({ data: { success: true, trains: [{ train_code: 'G1' }] } })
  }
  const context = { axios: { create: () => fixture.request }, runtimeConfig: createRuntimeConfig(), authStorage: fixture.authStorage, createHttpClient }
  vm.createContext(context)
  const code = source('../src/api/index.js').replace(/^import .*\n/gm, '').replace('export { onUnauthorized }', '').replace('export default', 'globalThis.api =')
  vm.runInContext(code, context)
  const controller = new AbortController()
  await context.api.getSessionMonitor({ signal: controller.signal })
  assert.equal(last.path, '/auth/session-monitor'); assert.equal(last.options.timeout, 15000); assert.equal(last.options.signal, controller.signal)
  const result = await context.api.queryTickets({ train_date: '2027-01-03' })
  assert.equal(last.path, '/trains/query'); assert.equal(result.trains[0].train_code, 'G1')
  fixture.authStorage.setAccessToken('keep-monitor-auth')
  let unauthorized = 0
  vm.runInContext('onUnauthorized', context)(() => { unauthorized++ })
  for (const status of ['invalid', 'pending', 'unknown']) {
    fixture.request.get = async () => fixture.handlers.ok({ data: { success: true, data: { status } } })
    assert.equal((await context.api.getSessionMonitor()).data.status, status)
  }
  for (const status of [403, 500, 503]) {
    fixture.request.get = () => fixture.handlers.fail({ response: { status } })
    await assert.rejects(context.api.getSessionMonitor())
  }
  assert.equal(unauthorized, 0)
  assert.equal(fixture.authStorage.getAccessToken(), 'keep-monitor-auth')
  fixture.request.get = () => fixture.handlers.fail({ response: { status: 401 } })
  await assert.rejects(context.api.getSessionMonitor())
  assert.equal(unauthorized, 1)
})

test('task Store exposes updateTask and updates matching task', async () => {
  const updated = { id: 1, name: 'updated' }
  const context = { defineStore: (_name, setup) => setup, ref: value => ({ value }), api: { updateTask: async () => ({ success: true, data: updated }) } }
  vm.createContext(context)
  vm.runInContext(source('../src/stores/task.js').replace(/^import .*\n/gm, '').replace('export const useTaskStore', 'globalThis.useTaskStore'), context)
  const store = context.useTaskStore()
  store.tasks.value = [{ id: 1, name: 'old' }]
  assert.equal(await store.updateTask(1, { name: 'updated' }), updated)
  assert.equal(store.tasks.value[0], updated)
})

test('CreateTask query consumes trains rather than nonexistent data wrapper', async () => {
  const code = source('../src/views/CreateTask.vue').split('const queryTrainCodes = async () => {')[1].split('\nconst openPassengerDialog')[0]
  const context = { form: { from_station: 'BJP', to_station: 'SHH', train_date: '2027-01-03' },
    ElMessage: { success() {}, warning() {}, error(message) { throw new Error(message) } },
    loadingTrains: { value: false }, availableTrainCodes: { value: [] },
    api: { queryTickets: async () => ({ success: true, trains: [{ train_code: 'G2' }] }) } }
  vm.createContext(context)
  await vm.runInContext(`(async () => {${code})()`, context)
  assert.equal(context.availableTrainCodes.value[0], 'G2')
  assert.equal(context.loadingTrains.value, false)
})
