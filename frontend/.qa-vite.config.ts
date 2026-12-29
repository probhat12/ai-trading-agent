import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
export default defineConfig({
  plugins: [react(), {
    name: 'qa-admin-entry',
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        const u = req.url || '';
        if (u === '/admin' || u.startsWith('/admin?') || u.startsWith('/admin/')) req.url = '/admin.html';
        next();
      });
    },
  }],
  server: {
    host: '127.0.0.1', port: 5183, strictPort: true,
    proxy: { '/api': { target: 'http://127.0.0.1:8010', changeOrigin: true,
      rewrite: (p) => p.replace(/^\/api/, '') } },
  },
});
