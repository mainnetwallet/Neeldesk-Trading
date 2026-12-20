/// <reference types="vitest" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from 'tailwindcss';
import autoprefixer from 'autoprefixer';

// NEELDESK frontend build.
//
// `VITE_MOCK_API=1` (or the `?mock=1` query parameter) switches the API/WS layer
// to `src/api/mockFixtures.ts` so the Playwright suite runs deterministically
// without the Python backend. The flag is injected at build time by Vite and read
// at runtime by `src/api/mock.ts`.
const mockApi = process.env.VITE_MOCK_API === '1' ? '1' : '0';

export default defineConfig({
  plugins: [react()],
  define: {
    __NEELDESK_MOCK__: JSON.stringify(mockApi),
  },
  css: {
    postcss: {
      plugins: [tailwindcss(), autoprefixer()],
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8420', changeOrigin: true },
      '/ws': { target: 'ws://127.0.0.1:8420', ws: true },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./tests/setup.ts'],
    include: ['tests/unit/**/*.test.{ts,tsx}'],
    css: false,
    restoreMocks: true,
    pool: 'threads',
    poolOptions: { threads: { singleThread: false } },
  },
});
