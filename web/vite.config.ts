import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 后端地址。改后端端口只需要改这一处：
// 前端所有请求都走相对路径 `/v1/...`，由这里的 proxy 转发，
// 所以浏览器侧永远不会出现跨域问题。
const BACKEND = 'http://127.0.0.1:8787'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/v1': {
        target: BACKEND,
        changeOrigin: true,
        // 两件事都要做：
        // 1. SSE 不能被中间层攒完再发：显式关掉缓冲。
        // 2. 后端没起时，http-proxy 默认回一个**空 body 的 500**，
        //    前端分不清「后端 500」和「后端根本没起来」。这里给它带上
        //    可识别的错误码，前端据此显示「后端未连接」而不是一句无用的 500。
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyRes) => {
            if (proxyRes.headers['content-type']?.includes('text/event-stream')) {
              proxyRes.headers['x-accel-buffering'] = 'no'
            }
          })
          proxy.on('error', (err, _req, res) => {
            const r = res as { statusCode?: number; writeHead?: Function; end?: Function }
            if (typeof r.writeHead === 'function' && typeof r.end === 'function') {
              r.writeHead(502, { 'Content-Type': 'application/json' })
              r.end(JSON.stringify({ error: `proxy_error: ${err.message}`, code: 'backend_unreachable' }))
            }
          })
        },
      },
    },
  },
  preview: {
    port: 4173,
    proxy: {
      '/v1': { target: BACKEND, changeOrigin: true },
    },
  },
  // 测试配置。
  //
  // 与环境（node）而不是浏览器：被测试的都是纯逻辑（格式化、类型守卫、
  // 布局算法、错误文案），没有一条需要 DOM。跑在 node 里快一个数量级，
  // 也不需要 jsdom 那一层间接。
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts', 'src/**/*.test.tsx'],
    // 覆盖率只统计「有逻辑的文件」—— 组件渲染测不了（没有 DOM），
    // 把它们算进分母只会让数字难看且无意义。
    coverage: {
      provider: 'v8',
      include: ['src/lib/**', 'src/api/**', 'src/components/flow/linkTypes.ts',
                'src/components/flow/layerData.ts', 'src/components/flow/pluginLayout.ts',
                'src/components/flow/useLinkGraph.ts', 'src/hooks/**'],
      reporter: ['text', 'html'],
    },
  },
})
