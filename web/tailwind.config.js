/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        bg: '#0a0a0c',
        panel: '#121216',
        panel2: '#17171c',
        line: 'rgba(255,255,255,0.06)',
        line2: 'rgba(255,255,255,0.10)',
        ink: '#e4e4e7',
        dim: '#71717a',
        accent: '#f59e0b',
        ok: '#34d399',
        warn: '#fbbf24',
        err: '#f87171',
      },
      fontFamily: {
        sans: [
          'Inter',
          'ui-sans-serif',
          'system-ui',
          '-apple-system',
          '"Segoe UI"',
          '"PingFang SC"',
          '"Microsoft YaHei"',
          'sans-serif',
        ],
        mono: [
          '"JetBrains Mono"',
          'ui-monospace',
          'SFMono-Regular',
          'Menlo',
          'Consolas',
          'monospace',
        ],
      },
    },
  },
  plugins: [],
}
