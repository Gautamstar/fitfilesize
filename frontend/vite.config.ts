import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

/**
 * A retired page has no address, so nothing in the browser shows its
 * description, guide or questions; only its preset is used. Leaving that text
 * out keeps about half of landing-pages.json from every visitor. The build
 * scripts read the file itself, so forms.json and the rest are unaffected.
 */
function trimRetiredPages(): Plugin {
  return {
    name: 'trim-retired-pages',
    enforce: 'pre',
    transform(code, id) {
      if (!id.split('?')[0].endsWith('/src/lib/landing-pages.json')) return null
      const data = JSON.parse(code)
      for (const page of data.pages) {
        if (!page.retired) continue
        delete page.description
        delete page.guide
        delete page.faq
      }
      return { code: JSON.stringify(data), map: null }
    },
  }
}

// In dev, proxy API calls to the FastAPI backend on :8000 so the browser sees
// one origin and CORS never comes up. In production the frontend is served from
// a different host, so the API base comes from VITE_API_URL instead.
export default defineConfig({
  plugins: [trimRetiredPages(), react()],
  server: {
    // 5173 is taken by edaProj's frontend
    port: 5174,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/health': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
})
