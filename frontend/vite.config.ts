import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [
    react(),
    {
      name: 'admin-entry',
      configureServer(server) {
        server.middlewares.use((req, _res, next) => {
          const request = req as unknown as { url?: string };
          if (request.url === '/admin' || request.url?.startsWith('/admin?')
            || request.url?.startsWith('/admin/')) {
            request.url = '/admin.html';
          }
          next();
        });
      },
    },
  ],
  server: {
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
  build: {
    // Split large, rarely-changing libraries into separate long-cached chunks.
    // lightweight-charts is also lazy-loaded by the chart route (see src/app/App.tsx).
    rollupOptions: {
      input: {
        main: 'index.html',
        admin: 'admin.html',
      },
      output: {
        manualChunks: {
          'react-vendor': ['react', 'react-dom', 'react-router-dom'],
          'chart-vendor': ['lightweight-charts'],
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test-setup.ts'],
    css: true,
  },
});
