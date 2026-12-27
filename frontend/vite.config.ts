import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1', port: 5185,
    proxy: {
      '/api': 'http://127.0.0.1:8185',
      '/_AMapService': 'http://127.0.0.1:8185',
    },
  },
})
