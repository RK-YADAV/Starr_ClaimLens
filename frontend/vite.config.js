import { defineConfig } from 'vite';

export default defineConfig({
  server: {
    port: 5173,
    proxy: {
      '/backend': {
        target: process.env.CLAIMLENS_API_URL || 'http://127.0.0.1:8000',
        changeOrigin: false,
        rewrite: path => path.replace(/^\/backend/, '')
      }
    }
  }
});
