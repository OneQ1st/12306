import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'

import App from './App.vue'
import router from './router'
import { useUserStore } from './stores/user'
import { onUnauthorized } from './api'
import { installAuthLifecycle } from './services/authLifecycle.js'

const app = createApp(App)

// 注册所有图标
for (const [key, component] of Object.entries(ElementPlusIconsVue)) {
  app.component(key, component)
}

const pinia = createPinia()
app.use(pinia)
const disposeAuthLifecycle = installAuthLifecycle({
  onUnauthorized, userStore: useUserStore(pinia), router
})
if (import.meta.hot) import.meta.hot.dispose(disposeAuthLifecycle)
app.use(router)
app.use(ElementPlus, { locale: 'zh-cn' })

app.mount('#app')
