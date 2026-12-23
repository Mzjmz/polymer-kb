import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const BACKEND_TARGET = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: BACKEND_TARGET, changeOrigin: false },
      "/mcp": { target: BACKEND_TARGET, changeOrigin: false },
      "/healthz": { target: BACKEND_TARGET, changeOrigin: false },
      "/readyz": { target: BACKEND_TARGET, changeOrigin: false },
      "/v1": { target: BACKEND_TARGET, changeOrigin: false },
      "/docs": { target: BACKEND_TARGET, changeOrigin: false },
      "/redoc": { target: BACKEND_TARGET, changeOrigin: false },
      "/openapi.json": { target: BACKEND_TARGET, changeOrigin: false },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
  },
});
