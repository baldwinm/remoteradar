/// <reference types="vitest/config" />
import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { brotliCompress, constants, gzip } from 'node:zlib';
import react from '@vitejs/plugin-react';
import { defineConfig, type Plugin } from 'vite';

const brotli = promisify(brotliCompress);
const gz = promisify(gzip);

/**
 * Writes .br and .gz copies of the built JS and CSS next to the originals. The backend sends
 * those instead of compressing the same file again on every request (mapbox-gl alone took
 * ~90 ms of CPU each time), and Brotli is about 20% smaller than gzip.
 */
function precompressAssets(): Plugin {
  let outDir = 'build';
  return {
    name: 'precompress-assets',
    apply: 'build',
    configResolved(config) {
      outDir = config.build.outDir;
    },
    async closeBundle() {
      const assets = join(outDir, 'assets');
      const files = (await readdir(assets)).filter((name) => /\.(js|css)$/.test(name));
      await Promise.all(
        files.map(async (name) => {
          const data = await readFile(join(assets, name));
          if (data.length < 1024) return;
          const [br, gzipped] = await Promise.all([
            brotli(data, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }),
            gz(data, { level: 9 }),
          ]);
          await Promise.all([
            writeFile(join(assets, `${name}.br`), br),
            writeFile(join(assets, `${name}.gz`), gzipped),
          ]);
        }),
      );
    },
  };
}

export default defineConfig({
  plugins: [react(), precompressAssets()],
  build: {
    // "build" (not Vite's default "dist"): the backend serves the site from frontend/build.
    outDir: 'build',
    sourcemap: false,
    // mapbox-gl is ~1.8 MB on its own; it is loaded lazily, only on city pages.
    chunkSizeWarningLimit: 2000,
  },
  server: {
    port: 3000,
    // In development the API runs separately (uvicorn on :8000); proxy it so the app
    // can always call same-origin /api/... URLs, exactly like in production.
    proxy: {
      '/api': 'http://localhost:8000',
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    css: false,
  },
});
