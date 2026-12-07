import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The console is a static SPA. In development it proxies /api to the FastAPI
// service so the browser sees a single origin, exactly as it does on Vercel
// where /api is rewritten to the Python function.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ""),
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
});
