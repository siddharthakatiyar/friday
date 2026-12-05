/// <reference types="vitest" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The app is served by the bot's portal under /ui/; the build lands in friday/web/static (committed, so the bot needs no node).
export default defineConfig({
  base: "/ui/",
  plugins: [react()],
  build: { outDir: "../friday/web/static", emptyOutDir: true, assetsDir: "assets", sourcemap: false, target: "es2022" },
  server: { port: 5173, proxy: { "/api": "http://127.0.0.1:47821" } },
  test: { environment: "node", include: ["src/**/*.test.{ts,tsx}"] },
});
