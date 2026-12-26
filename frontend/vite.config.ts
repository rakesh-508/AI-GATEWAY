import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// Dev: `npm run dev` on :5173 forwards API calls to the control plane on :8001 and /v1 to the gateway
// on :8000, as Caddy does in production (same-origin for the browser).
// Prod: `npm run build` → dist/, which the control plane serves itself. So there's never any CORS.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:8001', '/healthz': 'http://127.0.0.1:8001', '/v1': 'http://127.0.0.1:8000' },
  },
})
