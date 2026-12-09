import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: {
      '/api': {
        target: 'http://localhost:8001',
        changeOrigin: true,
      }
    }
  },
  build: {
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        // 函数形式：按需引入（echarts/core + 所选模块）后仍把残留的 echarts/zrender
        // 模块单独归入 echarts chunk，避免被打进首屏 index chunk；其余归类保持不变
        manualChunks(id) {
          if (id.includes('node_modules/echarts') || id.includes('node_modules/zrender')) return 'echarts'
          if (id.includes('node_modules/element-plus') || id.includes('node_modules/@element-plus/icons-vue')) return 'element-plus'
          if (/node_modules\/(vue|vue-router|pinia)\//.test(id) || id.includes('node_modules/@vue/')) return 'vue-vendor'
        }
      }
    }
  }
})
