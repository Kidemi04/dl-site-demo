import { resolve } from 'node:path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 多页面：FastAPI 直接托管 ../static（构建产物提交进 git，服务器不需要 Node）
export default defineConfig({
  plugins: [
    react(),
    {
      // 入口脚本阻塞首帧：跨页 View Transition 拍新页面快照时 React 已经渲染好（Vite 会丢掉 HTML 里手写的 blocking 属性）
      name: 'render-blocking-entry',
      enforce: 'post',
      transformIndexHtml: (html) => html.replace('<script type="module" crossorigin', '<script type="module" blocking="render" crossorigin'),
    },
  ],
  build: {
    outDir: '../static',
    emptyOutDir: true,
    assetsInlineLimit: 0,          // 字体等一律走文件，不内联成 data: URI
    modulePreload: { polyfill: false },
    rollupOptions: {
      input: {
        index: resolve(import.meta.dirname, 'index.html'),
        login: resolve(import.meta.dirname, 'login.html'),
        settings: resolve(import.meta.dirname, 'settings.html'),
        admin: resolve(import.meta.dirname, 'admin.html'),
        live: resolve(import.meta.dirname, 'live.html'),
      },
    },
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/vrc': 'http://127.0.0.1:8000',
    },
  },
});
