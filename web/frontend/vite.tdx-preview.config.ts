import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'node:path'

export default defineConfig({
    plugins: [vue()],
    base: '/preview/ui/',
    build: { outDir: 'dist-tdx-preview', rollupOptions: { input: resolve(__dirname, 'tdx-preview.html') } },
})
