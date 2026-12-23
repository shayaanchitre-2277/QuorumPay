import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      '/cockpit-api': 'http://localhost:8100',
      '/rules': 'http://localhost:8100',
      '/schedule': 'http://localhost:8100',
      '/events': 'http://localhost:8100',
      '/bench-results': 'http://localhost:8100',
      '/bench-charts': 'http://localhost:8100',
      '/health': 'http://localhost:8100'
    }
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true
  }
});
