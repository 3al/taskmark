import { createHash } from 'node:crypto'
import { readFileSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { basename } from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react(), {
    name: 'taskboard-build',
    // Rollup уже записал все файлы. При переносе в другую папку порядок
    // произвольный, поэтому вместе с версией сохраняем ожидаемые размеры.
    writeBundle({ dir }, bundle) {
      const index = join(dir, 'index.html')
      const html = readFileSync(index, 'utf8')
      const version = createHash('sha256').update(html).digest('hex')
      const files = Object.fromEntries(Object.keys(bundle)
        .filter(name => name !== 'index.html')
        .map(name => [name, statSync(join(dir, name)).size]))
      writeFileSync(index, html.replace('</head>',
        `<meta name="taskboard-build" content="${version}">\n  </head>`)
        + `<!-- build-files ${JSON.stringify(files)} -->\n`)
    },
  }],
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8765',
    },
  },
  build: {
    outDir: 'dist',
    // Окно «О проекте» открывается без запроса за QR-кодом.
    assetsInlineLimit: (filePath) => basename(filePath) === 'cloudtips-qr.png' ? true : undefined,
  },
  // Тесты компонентов: `npm test`, из общего прогона их зовёт
  // taskboard/tests/test_frontend_components.py. VITEST_FIXTURES=1 — вместо
  // них заведомо падающий тест: им проверяется, что падение доходит до прогона
  test: {
    environment: 'jsdom',
    include: process.env.VITEST_FIXTURES ? ['test-fixtures/*.test.js'] : ['src/**/*.test.{js,jsx}'],
  },
})
