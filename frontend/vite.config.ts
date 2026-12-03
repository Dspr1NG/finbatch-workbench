import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import tailwind from '@tailwindcss/vite'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'FINBATCH_')
  const target = env.FINBATCH_API_TARGET || `http://127.0.0.1:${mode === 'fixture' ? 8011 : 8000}`
  return {
    plugins: [react(), tailwind()],
    server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy: { '/api': { target } } },
    preview: { host: '127.0.0.1', proxy: { '/api': { target } } },
  }
})
