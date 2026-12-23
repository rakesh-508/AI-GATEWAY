import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// Dev: `npm run dev` on :5173 forwards API calls to the control plane on :8001 (same-origin for the browser).
// Prod: `npm run build` → dist/, which the control plane serves itself. So there's never any CORS.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { '/api': 'http://localhost:8001', '/healthz': 'http://localhost:8001' },
  },
})
