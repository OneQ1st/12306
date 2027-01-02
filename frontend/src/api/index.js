import axios from 'axios'
import { runtimeConfig } from '../config/runtime.js'
import { authStorage } from '../services/authStorage.js'
import { createHttpClient } from '../services/httpClient.js'

// Compatibility facade: existing endpoint methods and unwrapped responses stay intact.
const { request, onUnauthorized } = createHttpClient({ axios, runtime: runtimeConfig, authStorage })
export { onUnauthorized }

export default {
  setAccessToken(token) {
    authStorage.setAccessToken(token)
  },

  clearAccessToken() {
    authStorage.clearAccessToken()
  },

  getAccessToken() {
    return authStorage.getAccessToken()
  },

  // ========== 用户相关 ==========

  getCurrentUser() {
    return request.get('/auth/me')
  },

  // Only an HTTP 401 emits an auth event; cached invalid/unknown status is display-only.
  getSessionMonitor({ signal } = {}) {
    return request.get('/auth/session-monitor', { timeout: 15000, signal })
  },

  createLoginQRCode() {
    return request.post('/auth/login/qrcode')
  },

  checkLoginQRCodeStatus(challengeId) {
    return request.get(`/auth/login/qrcode/${challengeId}/status`)
  },
  
  logout() {
    return request.post('/auth/logout')
  },
  
  getPassengers() {
    return request.get('/users/me/passengers')
  },
  
  // ========== 查票相关 ==========
  queryTickets(params) {
    return request.get('/trains/query', { params })
  },
  
  searchStations(keyword) {
    return request.get('/trains/stations/search', { params: { keyword } })
  },
  
  // ========== 任务相关 ==========
  getTasks(params) {
    return request.get('/tasks', { params })
  },
  
  getTask(taskId) {
    return request.get(`/tasks/${taskId}`)
  },
  
  createTask(data) {
    return request.post('/tasks', data)
  },
  
  updateTask(taskId, data) {
    return request.put(`/tasks/${taskId}`, data)
  },
  
  deleteTask(taskId) {
    return request.delete(`/tasks/${taskId}`)
  },
  
  startTask(taskId) {
    return request.post(`/tasks/${taskId}/start`)
  },
  
  stopTask(taskId) {
    return request.post(`/tasks/${taskId}/stop`)
  },
  
  cancelTask(taskId) {
    return request.post(`/tasks/${taskId}/cancel`)
  },
  
  getTaskLogs(taskId, params) {
    return request.get(`/tasks/${taskId}/logs`, { params })
  },

  // ========== 通知配置 ==========
  getNotificationConfig() {
    return request.get('/config/notification')
  },

  updateNotificationConfig(data) {
    return request.post('/config/notification', data)
  },

  testNotification(data) {
    return request.post('/config/notification/test', data)
  },

  getTerminalLogsWsUrl() {
    return runtimeConfig.getTerminalLogsWsUrl(authStorage.getAccessToken())
  }
}
