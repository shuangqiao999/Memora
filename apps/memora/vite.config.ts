import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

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
    // 代码分割说明（v0.8.0）：GraphPage 经 React.lazy 动态导入后，
    // three.js / react-force-graph-3d（约 1.7MB）只可达自该动态入口，
    // 打包器自动将其划入懒加载 chunk，无需 manualChunks/codeSplitting
    // 手动分组（实测 Vite 8 的 codeSplitting.groups 反而会把共享的
    // react 误入图谱分包、破坏懒加载，故保持默认分割策略）。
  },
});
