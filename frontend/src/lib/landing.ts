/**
 * Search landing pages: /compress-pdf-to-200kb and friends.
 *
 * Every page is the same app with a target preset and its own copy. The data
 * lives in landing-pages.json because scripts/seo-pages.mjs reads it too, to
 * stamp each page's <title>, meta tags and the sitemap at build time.
 */

import type { Resize } from '../types/api'
import { limitLabel } from './format'
import data from './landing-pages.json'

export interface LandingPage {
  slug: string
  kind: 'pdf' | 'image'
  /**
   * Heading for this page's link in the list of all pages. Pages without
   * one are grouped by kind. Set it when the kind alone would list the same
   * size twice, as with "PNG" pages next to the JPG ones.
   */
  group?: string
  /** The limit as a portal states it: 200 for "200 KB", 1000 for "1 MB". */
  targetKb: number
  /** A form's minimum, as it states it ("at least 10 KB"); see pageMinBytes. */
  minKb?: number
  /** Exact pixel size a form requires, for image pages. */
  pixels?: { width: number; height: number }
  /** Link text in the list of all pages when the size alone is not the point. */
  linkLabel?: string
  /** Where a form's requirements come from, shown on the page. */
  source?: { label: string; url: string; checked: string }
  /** Search-phrase heading, used for the page's <title>. */
  heading: string
  /** A form page's own heading, shown in place of `heading`: the form's name. */
  title?: string
  /** A form's requirements, shown small under the title: "JPEG", "200 × 230 pixels". */
  spec?: string[]
  /** Who sets the form's rules, for the "not affiliated" note. */
  org?: string
  /**
   * Left out of search: no sitemap entry and a noindex tag. The page still
   * works for anyone who follows a link to it.
   */
  noindex?: boolean
  /**
   * No page at all: the address answers 404 and nothing links to it. The
   * form's preset stays, in the home page's form search (/?form=slug) and in
   * forms.json, so the rules can still be used.
   */
  retired?: boolean
  /**
   * When this page's own content last changed (YYYY-MM-DD), for its sitemap
   * lastmod. Without it, the file's top-level `updated` is used.
   */
  updated?: string
  description: string
  blurb: string
  /**
   * The page's own questions, shown and marked up in place of the shared
   * FAQ: pages that share most of their text are not all indexed.
   */
  faq?: FaqItem[]
  /** The page's own section: what fits at this size and how to get there. */
  guide: {
    title: string
    paragraphs: string[]
    tips: string[]
  }
}

export interface FaqItem {
  q: string
  a: string
}

// In the browser bundle, retired pages come without the text only their page
// showed (description, guide, faq): see trimRetiredPages in vite.config.ts.
const ALL_PAGES = data.pages as LandingPage[]
/** Pages with their own address. */
export const LANDING_PAGES = ALL_PAGES.filter((p) => !p.retired)
/** Forms whose page was taken down; their presets remain. */
export const RETIRED_FORMS = ALL_PAGES.filter((p) => p.retired)
/** Every page and retired form, for the form search. */
export const SEARCHABLE = ALL_PAGES

/** Where a page or retired form opens: its own address, or the home page with its preset. */
export function pageHref(page: LandingPage): string {
  return page.retired ? `/?form=${page.slug}` : `/${page.slug}`
}

/** The retired form a home page address asks for (?form=slug), if any. */
export function retiredFormFor(search: string): LandingPage | undefined {
  const slug = new URLSearchParams(search).get('form')
  return slug ? RETIRED_FORMS.find((p) => p.slug === slug) : undefined
}
export const FAQ: FaqItem[] = data.faq

/** The questions a page shows: its own when it has them, else the shared ones. */
export function pageFaq(page?: LandingPage): FaqItem[] {
  return page?.faq?.length ? page.faq : FAQ
}

/** The landing page for a URL path, ignoring a trailing slash. */
export function pageForPath(pathname: string): LandingPage | undefined {
  const slug = pathname.replace(/^\/+|\/+$/g, '')
  return LANDING_PAGES.find((p) => p.slug === slug)
}

/**
 * Target in bytes for a page. Portals disagree on whether a KB is 1000 or 1024
 * bytes, so aim under the stricter reading: 200 KB means 200,000 bytes, which
 * passes a check done either way.
 */
export function pageTargetBytes(page: LandingPage): number {
  return page.targetKb * 1000
}

/**
 * A form's minimum in bytes. The opposite of pageTargetBytes: to pass a check
 * done either way, a minimum takes the larger reading, 1024 bytes a KB.
 */
export function pageMinBytes(page: LandingPage): number | null {
  return page.minKb ? page.minKb * 1024 : null
}

/** The exact pixel size a page presets, cropping to fill as forms expect. */
export function pageResize(page: LandingPage): Resize | null {
  return page.pixels ? { ...page.pixels, fit: 'crop' } : null
}

/** Short chip label: "200 KB", "1 MB". */
export function pageSizeLabel(page: LandingPage): string {
  return limitLabel(pageTargetBytes(page))
}

/**
 * Glue a number to its unit ("200 KB", "50 dpi") with a no-break space, so a
 * line never ends on the number and starts the next with the unit.
 */
export function keepUnits(text: string): string {
  return text.replace(/(\d) (KB|MB|dpi|pixels)\b/g, '$1\u00a0$2')
}

const KIND_GROUP = { pdf: 'PDF', image: 'Photos and images' }

/** The heading a page's link sits under in the list of all pages. */
export function groupOf(page: LandingPage): string {
  return page.group ?? KIND_GROUP[page.kind]
}

/** Every page by group, in the order the groups first appear in the data. */
export const PAGE_GROUPS = [...new Set(LANDING_PAGES.map(groupOf))].map((title) => ({
  title,
  // Size pages smallest first; form pages keep their order in the data.
  pages: LANDING_PAGES.filter((p) => groupOf(p) === title).sort((a, b) =>
    a.title || b.title ? 0 : a.targetKb - b.targetKb,
  ),
}))

/**
 * Pages worth linking across groups, as pairs: a form and the size page that
 * covers the same limit, or two forms people fill in for the same purpose.
 * Each links to the other. relatedLinks stays inside a group, which left
 * forms without a sibling reachable only from the home page's folded list.
 */
const SEE_ALSO: [string, string][] = [
  ['us-visa-photo-ds160', 'compress-jpg-to-200kb'],
  ['us-visa-photo-ds160', 'indian-evisa-photo'],
  ['us-visa-photo-ds160', 'heic-to-jpg-200kb'],
  ['ircc-document-pdf', 'compress-pdf-to-5mb'],
  ['ircc-document-pdf', 'compress-pdf-to-2mb'],
  ['ircc-document-pdf', 'us-visa-photo-ds160'],
  ['indian-evisa-photo', 'compress-jpg-to-1mb'],
  ['indian-evisa-passport-pdf', 'compress-pdf-to-300kb'],
  ['indian-evisa-passport-pdf', 'compress-pdf-to-200kb'],
  ['rrb-sc-st-certificate-pdf', 'compress-pdf-to-400kb'],
  ['rrb-sc-st-certificate-pdf', 'compress-pdf-to-500kb'],
  ['rrb-signature', 'compress-jpg-to-50kb'],
  ['rrb-signature', 'ibps-signature'],
  ['ibps-photo', 'sbi-photo'],
  ['ibps-photo', 'compress-jpg-to-50kb'],
  ['ibps-signature', 'sbi-signature'],
  ['ibps-signature', 'compress-jpg-to-20kb'],
  ['sbi-handwritten-declaration', 'compress-jpg-to-100kb'],
  ['compress-png-to-100kb', 'compress-jpg-to-100kb'],
  ['compress-png-to-100kb', 'compress-jpg-to-150kb'],
  ['compress-png-to-500kb', 'compress-jpg-to-500kb'],
  ['compress-png-to-500kb', 'compress-jpg-to-300kb'],
  ['heic-to-jpg-100kb', 'compress-jpg-to-100kb'],
  ['heic-to-jpg-1mb', 'compress-jpg-to-1mb'],
]

/** Pages that go with this one and relatedLinks does not list; see SEE_ALSO. */
export function seeAlso(page?: LandingPage): LandingPage[] {
  if (!page) return []
  const listed = relatedLinks(page).pages
  return SEE_ALSO.filter((pair) => pair.includes(page.slug)).flatMap(([a, b]) => {
    const other = a === page.slug ? b : a
    return LANDING_PAGES.filter((p) => p.slug === other && !listed.includes(p))
  })
}

/** "the Union Public Service Commission (UPSC)" -> "UPSC", "the X" -> "X". */
function orgName(org: string): string {
  return org.match(/\(([^)]+)\)$/)?.[1] ?? org.replace(/^the /, '')
}

/**
 * The few links shown open at the foot of a page; the full list stays folded
 * away. A form page lists the other pages for the same organisation. Any
 * other page gets up to four neighbours in its group: the sizes either side
 * of it, or the forms next to it in the data.
 */
export function relatedLinks(page?: LandingPage): {
  title: string
  /** The group the neighbours come from, named over them; none for an organisation's pages. */
  group?: string
  pages: LandingPage[]
} {
  if (!page) return { title: '', pages: [] }
  const siblings = LANDING_PAGES.filter(
    (p) => page.org && p.org === page.org && p.slug !== page.slug,
  )
  if (page.org && siblings.length) {
    return { title: `More for ${orgName(page.org)}`, pages: siblings }
  }
  const group = PAGE_GROUPS.find((g) => g.title === groupOf(page))?.pages ?? []
  const at = group.findIndex((p) => p.slug === page.slug)
  const pages: LandingPage[] = []
  for (let step = 1; pages.length < 4 && step < group.length; step++) {
    for (const p of [group[at - step], group[at + step]]) {
      if (p && pages.length < 4) pages.push(p)
    }
  }
  // Sizes read smallest first; forms keep their order in the data.
  if (!page.title) pages.sort((a, b) => a.targetKb - b.targetKb)
  return { title: 'Related pages', group: groupOf(page), pages }
}
