import { defineConfig } from 'vite';

export default defineConfig({
  // Prevent vite from obscuring rust errors
  clearScreen: false,
  // Tauri expects a fixed port, fail if that port is not available
  server: {
    port: 1420,
    strictPort: true,
    watch: {
      // Watch the src-tauri directory for hot reload
      ignored: ["**/src-tauri/**"],
    },
  },
  // Set envPrefix to expose env variables to the client
  envPrefix: ['VITE_', 'TAURI_'],
  base:'./',
  build: {
    outDir:'dist/host',
    // Tauri uses Chromium on Windows and WebKit on macOS/Linux
    target: process.env.TAURI_PLATFORM == 'windows' ? 'chrome105' : 'safari16',
    // Don't minify for debug builds
    minify: !process.env.TAURI_DEBUG ? 'esbuild' : false,
    // Produce sourcemaps for debug builds
    sourcemap: !!process.env.TAURI_DEBUG,
  },
});
