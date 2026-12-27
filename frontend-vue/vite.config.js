import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

// Point development at the existing Docker gateway or the standalone Python API.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, 'CAITONG_DEV_')
  const target = env.CAITONG_DEV_PROXY || 'http://127.0.0.1:8001'
  return {
    plugins: [vue()],
    server: {
      port: 5173,
      proxy: {
        // Preserve Host so the API can verify same-origin writes through Vite.
        '/api': { target, changeOrigin: false },
        '/health': { target, changeOrigin: false },
      },
    },
  }
})
