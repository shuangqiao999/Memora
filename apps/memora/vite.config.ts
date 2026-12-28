import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { resolve } from "node:path";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": "http://127.0.0.1:8700",
    },
  },
  build: {
    outDir: "dist",
    // v0.17.0：多页构建——index.html 为主应用；pet.html 为桌面宠物
    // 独立窗口入口（Tauri 壳以 WebviewUrl::App("pet.html") 加载，
    // dev 模式自动解析为 devUrl/pet.html）；whisper.html 为耳语小窗
    // 入口（生产由后端 GET /whisper 注入 token 承载，dev 走 vite）。
    // 宠物/耳语页只打包自身依赖，不触及主应用 chunk。
    rollupOptions: {
      input: {
        index: resolve(import.meta.dirname, "index.html"),
        pet: resolve(import.meta.dirname, "pet.html"),
        whisper: resolve(import.meta.dirname, "whisper.html"),
      },
    },
    // 代码分割说明（v0.8.0）：GraphPage 经 React.lazy 动态导入后，
    // three.js / react-force-graph-3d（约 1.7MB）只可达自该动态入口，
    // 打包器自动将其划入懒加载 chunk，无需 manualChunks/codeSplitting
    // 手动分组（实测 Vite 8 的 codeSplitting.groups 反而会把共享的
    // react 误入图谱分包、破坏懒加载，故保持默认分割策略）。
  },
});
