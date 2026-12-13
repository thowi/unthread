/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import babel from "@rolldown/plugin-babel";
import react, { reactCompilerPreset } from "@vitejs/plugin-react";

// Dev server proxies /api to the FastAPI backend (uvicorn on :8770) so the SPA
// and API share an origin in development, matching production where server.py
// serves web/dist itself.
export default defineConfig({
  // React Compiler auto-memoizes components/hooks (no manual useMemo/useCallback
  // needed for perf). target '18' emits imports from react-compiler-runtime since
  // this project is on React 18. Keep @babel/core on 7: Compiler 1.0 fails on
  // the Babel 8 AST and quietly skips the component (Conversation in 2026-12).
  plugins: [react(), babel({ presets: [reactCompilerPreset({ target: "18" })] })],
  build: {
    rollupOptions: {
      output: {
        // Dependencies in their own chunk, so a deploy does not re-download
        // them. Everything was one 771KB file (252KB over the wire), and a
        // one-line change to our own code invalidated all of it. Split, a deploy
        // costs the ~73KB of app code that actually changed; the ~180KB of
        // Mantine, React and the router is a cache hit until a dependency moves.
        //
        // ONE vendor chunk rather than one per package: These all load on first
        // paint anyway, so splitting further would only add request waterfalls
        // to fetch the same bytes.
        manualChunks: (id) =>
          id.includes("node_modules") ? "vendor" : undefined,
      },
    },
  },
  // Only the render-count tests (src/**/*.test.tsx). They run through the same
  // React Compiler as the app, which is the point: They check its caching.
  test: { environment: "jsdom" },
  server: {
    proxy: {
      "/api": "http://localhost:8770",
      // /auth (Google login): Needed only when testing the auth wall locally
      // (backend without UNTHREAD_REQUIRE_AUTH=0). Harmless otherwise.
      "/auth": "http://localhost:8770",
    },
  },
});
