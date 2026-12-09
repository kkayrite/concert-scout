import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react';

// Dev-server proxy target for the backend API. The frontend calls the relative
// path /api, so no address is baked into the bundle. Override BACKEND_URL when
// the API runs on another host or port (test environments, separate machines);
// the default matches the local backend started by the Windows scripts.
const backend = process.env.BACKEND_URL || 'http://127.0.0.1:8000';

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': {
        target: backend,
        changeOrigin: true,
      },
    },
  },
});
