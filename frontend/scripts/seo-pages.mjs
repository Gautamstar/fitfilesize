/**
 * Post-build: pre-render every page to real HTML, plus 404, sitemap and robots.
 *
 * Each page runs the same bundle. What differs is its <head> (title,
 * description, canonical, social tags) and its content, which is rendered
 * here by the SSR build of src/entry-server.tsx and put inside #root. Crawlers
 * that do not run JavaScript, and every link preview, then see the page's
 * actual text; in the browser, main.tsx hydrates it.
 *
 * VITE_SITE_URL (e.g. https://fitfilesize.com) makes the canonical, og:url,
 * og:image and sitemap URLs absolute. Without it the pages are still written,
 * but those are skipped, since relative ones are invalid there.
 */

import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { loadEnv } from 'vite'
import { formsFromPages } from './forms.mjs'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const dist = join(root, 'dist')
const ssrDir = join(root, 'dist-ssr')

// loadEnv reads the same .env files Vite does, and real env vars (Vercel's)
// take precedence, so local builds and deploys agree.
const env = loadEnv('production', root, 'VITE_')
const siteUrl = (env.VITE_SITE_URL ?? '').trim().replace(/\/+$/, '')

const { updated, pages: allPages, faq } = JSON.parse(
  readFileSync(join(root, 'src/lib/landing-pages.json'), 'utf8'),
)
// A retired page gets no HTML, so its address is a plain 404, and no sitemap,
// 404-page or llms.txt entry. Its form still goes into forms.json.
const pages = allPages.filter((p) => !p.retired)
const base = readFileSync(join(dist, 'index.html'), 'utf8')
const siteName =
  base.match(/<meta\s+name="application-name"\s+content="([^"]*)"/)?.[1] ?? 'FitFileSize'
const homeTitle = base.match(/<title>([^<]*)<\/title>/)?.[1] ?? siteName
const homeDescription = base.match(/<meta\s+name="description"\s+content="([^"]*)"/)?.[1] ?? ''

const { render } = await import(pathToFileURL(join(ssrDir, 'entry-server.js')).href)

const escapeHtml = (s) =>
  s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')

// "</" inside inline JSON would end the script tag early.
const jsonLd = (obj) =>
  `<script type="application/ld+json">${JSON.stringify(obj).replace(/</g, '\\u003c')}</script>`

// The Latin subset of the body font is needed for the first paint of every
// page. Preloading it lets the download start with the HTML instead of after
// the CSS has been fetched and parsed.
const fontFile = readdirSync(join(dist, 'assets')).find((f) =>
  /^ibm-plex-sans-latin-wght-normal-.*\.woff2$/.test(f),
)
const fontPreload = fontFile
  ? `<link rel="preload" href="/assets/${fontFile}" as="font" type="font/woff2" crossorigin />`
  : ''

function setHead(html, { title, description, extra = [] }) {
  const out = html
    .replace(/<title>[^<]*<\/title>/, `<title>${escapeHtml(title)}</title>`)
    .replace(
      /<meta\s+name="description"\s+content="[^"]*"\s*\/>/,
      `<meta name="description" content="${escapeHtml(description)}" />`,
    )
    .replace('</head>', `    ${[fontPreload, ...extra].filter(Boolean).join('\n    ')}\n  </head>`)
  if (!out.includes(`<title>${escapeHtml(title)}</title>`)) {
    throw new Error(`could not set <title> to "${title}"; did index.html change shape?`)
  }
  return out
}

// Structured data that only makes sense with absolute URLs. On the home page:
// who runs the site, and the site itself. On a landing page: where it sits
// under the home page.
function siteGraph(path, heading) {
  if (!siteUrl) return []
  if (path === '/') {
    return [
      jsonLd({
        '@context': 'https://schema.org',
        '@type': 'Organization',
        name: siteName,
        url: `${siteUrl}/`,
        logo: `${siteUrl}/favicon.svg`,
        sameAs: ['https://github.com/Gautamstar/fitfilesize'],
      }),
      jsonLd({
        '@context': 'https://schema.org',
        '@type': 'WebSite',
        name: siteName,
        url: `${siteUrl}/`,
      }),
    ]
  }
  return [
    jsonLd({
      '@context': 'https://schema.org',
      '@type': 'BreadcrumbList',
      itemListElement: [
        { '@type': 'ListItem', position: 1, name: siteName, item: `${siteUrl}/` },
        { '@type': 'ListItem', position: 2, name: heading, item: siteUrl + path },
      ],
    }),
  ]
}

function renderPage({ path, title, description, pageFaq, noindex, heading }) {
  const url = siteUrl ? siteUrl + path : ''
  const image = siteUrl ? `${siteUrl}/og.png` : ''
  const extra = [
    // Kept for visitors who follow a link, left out of search.
    noindex && '<meta name="robots" content="noindex, follow" />',
    url && `<link rel="canonical" href="${url}" />`,
    `<meta property="og:type" content="website" />`,
    `<meta property="og:site_name" content="${escapeHtml(siteName)}" />`,
    `<meta property="og:title" content="${escapeHtml(title)}" />`,
    `<meta property="og:description" content="${escapeHtml(description)}" />`,
    url && `<meta property="og:url" content="${url}" />`,
    image && `<meta property="og:image" content="${image}" />`,
    image && `<meta property="og:image:width" content="1200" />`,
    image && `<meta property="og:image:height" content="630" />`,
    image &&
      `<meta property="og:image:alt" content="${escapeHtml(siteName)}: make any file fit the upload limit" />`,
    `<meta name="twitter:card" content="${image ? 'summary_large_image' : 'summary'}" />`,
    jsonLd({
      '@context': 'https://schema.org',
      '@type': 'WebApplication',
      name: siteName,
      ...(url && { url }),
      ...(image && { image }),
      description,
      applicationCategory: 'UtilitiesApplication',
      operatingSystem: 'Any',
      offers: { '@type': 'Offer', price: '0', priceCurrency: 'USD' },
    }),
    // Mirrors the FAQ the page renders; search engines only honour FAQ
    // markup that matches visible content.
    jsonLd({
      '@context': 'https://schema.org',
      '@type': 'FAQPage',
      mainEntity: (pageFaq?.length ? pageFaq : faq).map(({ q, a }) => ({
        '@type': 'Question',
        name: q,
        acceptedAnswer: { '@type': 'Answer', text: a },
      })),
    }),
    ...siteGraph(path, heading),
  ]

  const body = render(path)
  const html = setHead(base, { title, description, extra }).replace(
    '<div id="root"></div>',
    `<div id="root">${body}</div>`,
  )
  if (!html.includes(body)) throw new Error(`could not fill #root for ${path}`)
  return html
}

writeFileSync(
  join(dist, 'index.html'),
  renderPage({ path: '/', title: homeTitle, description: homeDescription }),
)

// Size pages open with the words people search for ("compress pdf to 2 mb"),
// so the article goes; form pages are searched by the form's name, which
// their heading already starts with.
// Kept short enough (about 60 characters) that results show it whole: a
// cut-off title loses the "free" that sets it apart. A form page's heading
// carries the rules people search for ("140 x 60 pixels, 10 KB to 20 KB"), so
// when heading and brand will not both fit, the brand goes: Google shows the
// site's name next to the result anyway.
function pageTitle(page) {
  if (!page.source) {
    return `${page.heading.replace(/^Compress an? /, 'Compress ')}, free online | ${siteName}`
  }
  const branded = `${page.heading} | ${siteName}`
  return branded.length > 60 ? page.heading : branded
}

// Search results cut titles past about 60 characters and descriptions outside
// about 120 to 160. Not a rule Google publishes, so it warns rather than fails.
const lengthWarnings = pages.flatMap((page) => {
  const title = pageTitle(page)
  const d = page.description.length
  return [
    title.length > 60 && `title ${title.length} chars: ${page.slug}`,
    (d < 120 || d > 160) && `description ${d} chars: ${page.slug}`,
  ].filter(Boolean)
})
if (lengthWarnings.length) {
  console.warn(`seo-pages: ${lengthWarnings.length} length warnings\n  ${lengthWarnings.join('\n  ')}`)
}

for (const page of pages) {
  const dir = join(dist, page.slug)
  mkdirSync(dir, { recursive: true })
  writeFileSync(
    join(dir, 'index.html'),
    renderPage({
      path: `/${page.slug}`,
      title: pageTitle(page),
      description: page.description,
      pageFaq: page.faq,
      noindex: page.noindex,
      heading: page.heading,
    }),
  )
}

// A real 404, served by Vercel with a 404 status for any unknown path. Plain
// HTML with the app's stylesheet and no app script: nothing here needs React,
// and hydrating would render the home page over it. noindex keeps it out of
// search results.
const sizeLinks = pages
  .map(
    (p) =>
      `<li><a href="/${p.slug}">${escapeHtml(p.heading.replace(/^Compress an? /, ''))}</a></li>`,
  )
  .join('')
const notFound = setHead(base.replace(/\s*<script type="module"[^>]*><\/script>/g, ''), {
  title: `Page not found | ${siteName}`,
  description: `This page does not exist. ${siteName} compresses a PDF or image to fit any upload limit.`,
  extra: ['<meta name="robots" content="noindex" />'],
}).replace(
  '<div id="root"></div>',
  `<div id="root"><div class="shell">
      <header class="topbar"><a class="brand" href="/"><img src="/favicon.svg" width="28" height="28" alt="" /><span class="brand-name">${escapeHtml(siteName)}</span></a></header>
      <section class="hero"><h1>Page not found</h1><p class="tagline">That address does not exist here. You can compress a file from the <a href="/">home page</a>, or jump to a common size limit:</p></section>
      <ul class="notfound-links">${sizeLinks}</ul>
    </div></div>`,
)
writeFileSync(join(dist, '404.html'), notFound)

// The plain pages in public/ say when they last changed ("Last updated 19
// November 2026"); that date is their lastmod.
function staticDate(name) {
  const html = readFileSync(join(dist, `${name}.html`), 'utf8')
  const m = html.match(/Last updated (\d{1,2} [A-Z][a-z]+ \d{4})/)
  if (!m) return updated
  const d = new Date(`${m[1]} UTC`)
  return Number.isNaN(d.getTime()) ? updated : d.toISOString().slice(0, 10)
}

// The plain pages are copied from public/ as they are; give them the canonical
// and social tags the generated pages have.
const staticPages = ['about', 'claude', 'privacy', 'terms']
if (siteUrl) {
  for (const name of staticPages) {
    const file = join(dist, `${name}.html`)
    const html = readFileSync(file, 'utf8')
    // Taken from the file, so already escaped.
    const title = html.match(/<title>([^<]*)<\/title>/)?.[1]
    const description = html.match(/<meta\s+name="description"\s+content="([^"]*)"/)?.[1]
    if (!title || !description) throw new Error(`${name}.html has no title or description`)
    const url = `${siteUrl}/${name}.html`
    const tags = [
      `<link rel="canonical" href="${url}" />`,
      `<meta property="og:type" content="website" />`,
      `<meta property="og:site_name" content="${escapeHtml(siteName)}" />`,
      `<meta property="og:title" content="${title}" />`,
      `<meta property="og:description" content="${description}" />`,
      `<meta property="og:url" content="${url}" />`,
      `<meta property="og:image" content="${siteUrl}/og.png" />`,
      `<meta name="twitter:card" content="summary_large_image" />`,
    ]
    writeFileSync(file, html.replace('</head>', () => `  ${tags.join('\n    ')}\n  </head>`))
  }
}

// Which commit this build is, so indexnow.mjs can tell when it is live.
// Vercel sets the variable; a local build has none and skips the file.
if (process.env.VERCEL_GIT_COMMIT_SHA) {
  writeFileSync(join(dist, 'build.txt'), `${process.env.VERCEL_GIT_COMMIT_SHA}\n`)
}

// A page's own `updated` date, when it has one, is its lastmod; otherwise the
// date the page data as a whole last changed.
const entries = [
  ['/', updated],
  ...pages.filter((p) => !p.noindex).map((p) => [`/${p.slug}`, p.updated ?? updated]),
  ...staticPages.map((name) => [`/${name}.html`, staticDate(name)]),
]
if (siteUrl) {
  const urls = entries
    .map(([p, d]) => `  <url><loc>${siteUrl}${p}</loc><lastmod>${d}</lastmod></url>`)
    .join('\n')
  writeFileSync(
    join(dist, 'sitemap.xml'),
    `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${urls}\n</urlset>\n`,
  )
}
// Everyone may crawl. The AI search and answer crawlers are named on purpose,
// so a later blanket rule cannot shut them out by accident: they are how the
// site gets cited in ChatGPT, Claude and Perplexity answers. Content-Signal
// (contentsignals.org) states the same for AI use: search, answers and
// training are all allowed, since a free tool gains from being known.
const answerBots = ['OAI-SearchBot', 'ChatGPT-User', 'Claude-SearchBot', 'Claude-User', 'PerplexityBot']
const signal = 'Content-Signal: search=yes, ai-input=yes, ai-train=yes'
writeFileSync(
  join(dist, 'robots.txt'),
  [
    // A crawler obeys only the group that names it, so this one needs the
    // signal as well: the line under * does not reach it.
    `${answerBots.map((bot) => `User-agent: ${bot}`).join('\n')}\n${signal}\nAllow: /\n`,
    `User-agent: *\n${signal}\nAllow: /\n`,
    siteUrl && `Sitemap: ${siteUrl}/sitemap.xml\n`,
  ]
    .filter(Boolean)
    .join('\n'),
)

// llms.txt (public/) describes the service and API for AI agents; its list of
// size pages is appended here from the same data, so it cannot go stale.
const llmsPath = join(dist, 'llms.txt')
if (existsSync(llmsPath)) {
  const base = siteUrl || ''
  const list = pages
    .map((p) => `- [${p.heading}](${base}/${p.slug}): ${p.description}`)
    .join('\n')
  const optional = [
    `- [About](${base}/about.html): who runs ${siteName} and how it works`,
    `- [Privacy](${base}/privacy.html): what happens to uploaded files`,
    `- [Terms](${base}/terms.html): terms of use`,
  ].join('\n')
  writeFileSync(
    llmsPath,
    `${readFileSync(llmsPath, 'utf8').trimEnd()}\n\n## Common limits\n\n${list}\n\n## Optional\n\n${optional}\n`,
  )
}

// forms.json: each form's rules as data, read by the MCP package
// (fitfilesize-mcp) so a new form page reaches it without a new release.
writeFileSync(
  join(dist, 'forms.json'),
  `${JSON.stringify({ updated, forms: formsFromPages(allPages, siteUrl || 'https://fitfilesize.com') }, null, 2)}\n`,
)

// The SSR bundle is only a build tool; nothing serves it.
if (existsSync(ssrDir)) rmSync(ssrDir, { recursive: true })

console.log(
  `seo-pages: pre-rendered home + ${pages.length} landing pages, 404` +
    (siteUrl ? `, sitemap for ${siteUrl}` : ' (VITE_SITE_URL unset: no canonical URLs or sitemap)'),
)
