import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// base: './' —— Electron 生产模式通过 file:// 加载 dist/index.html，资源必须是相对路径。
export default defineConfig({
  base: './',
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 5173,
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
