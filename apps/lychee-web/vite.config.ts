import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { resolve } from 'node:path';

const dashboard = resolve('../dashboard', process.env.DEMO_DASHBOARD_BUILD_OUT || 'dist');

export default defineConfig({
  plugins: [react()],
  base: '/assets/lychee/',
  build: {
    outDir: resolve(dashboard, 'assets/lychee'),
    emptyOutDir: true,
    target: 'chrome86',
    cssTarget: 'chrome86',
  },
});
