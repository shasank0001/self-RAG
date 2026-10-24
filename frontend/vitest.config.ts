import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  define: { "import.meta.env.CHAT_STREAM_RETRY_BASE_MS": JSON.stringify("1") },
  test: { environment: "jsdom", include: ["tests/**/*.test.tsx"] },
});
