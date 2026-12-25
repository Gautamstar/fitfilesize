import { describe, expect, it } from 'vitest'
import { presetToSlider, sliderToBytes } from './format'
import {
  LANDING_PAGES,
  RETIRED_FORMS,
  pageHref,
  retiredFormFor,
  keepUnits,
  pageForPath,
  pageMinBytes,
  pageSizeLabel,
  pageTargetBytes,
  relatedLinks,
  seeAlso,
} from './landing'

describe('pageForPath', () => {
  it('finds a landing page with or without a trailing slash', () => {
    expect(pageForPath('/compress-pdf-to-200kb')?.targetKb).toBe(200)
    expect(pageForPath('/compress-pdf-to-200kb/')?.targetKb).toBe(200)
  })

  it('returns nothing for the home page and unknown paths', () => {
    expect(pageForPath('/')).toBeUndefined()
    expect(pageForPath('/nope')).toBeUndefined()
  })
})

describe('landing page data', () => {
  it('has descriptions that search results show whole', () => {
    // About 120 to 160 characters: shorter wastes the snippet, longer is cut.
    for (const page of LANDING_PAGES) {
      expect(page.description.length, page.slug).toBeGreaterThanOrEqual(120)
      expect(page.description.length, page.slug).toBeLessThanOrEqual(160)
    }
  })

  it('does not end descriptions with one stock sentence', () => {
    // The same closing line on every page reads as generated.
    const endings = new Map<string, number>()
    for (const { description } of LANDING_PAGES) {
      const ending = description.split(/(?<=\.) /).at(-1) ?? ''
      endings.set(ending, (endings.get(ending) ?? 0) + 1)
    }
    for (const [ending, count] of endings) expect(count, ending).toBeLessThanOrEqual(5)
  })

  it('gives lastmod dates as YYYY-MM-DD', () => {
    for (const page of LANDING_PAGES.filter((p) => p.updated)) {
      expect(page.updated, page.slug).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    }
  })

  it('has unique slugs that name their own size', () => {
    const slugs = LANDING_PAGES.map((p) => p.slug)
    expect(new Set(slugs).size).toBe(slugs.length)
    for (const page of LANDING_PAGES.filter((p) => !p.source)) {
      // The URL and the preset must agree: /…-to-200kb targets 200 KB.
      // (Form pages are named for their form instead, and a page that names
      // no size, like /heic-to-jpg, is about something else.)
      if (!/\d/.test(page.slug)) continue
      const label = pageSizeLabel(page).replace(' ', '').toLowerCase()
      expect(page.slug.endsWith(label)).toBe(true)
    }
  })

  it('gives every form page a source, a name and rules that can all hold', () => {
    const forms = LANDING_PAGES.filter((p) => p.source || p.linkLabel || p.minKb || p.pixels)
    expect(forms.length).toBeGreaterThan(0)
    for (const page of forms) {
      expect(page.source?.url).toMatch(/^https:\/\//)
      expect(page.source?.checked).toMatch(/^\d{4}-\d{2}-\d{2}$/)
      expect(page.linkLabel).toBeTruthy()
      expect(page.title && page.org && page.spec?.length).toBeTruthy()
      // The minimum (read as 1024-byte KB) must sit under the limit (1000-byte KB).
      const min = pageMinBytes(page)
      if (min !== null) expect(min).toBeLessThan(pageTargetBytes(page))
      // Pixels only make sense for images; PDFs cannot be padded up to a minimum.
      if (page.pixels) expect(page.kind).toBe('image')
      if (page.minKb) expect(page.kind).toBe('image')
    }
  })

  it('never lists the same size twice under one link group', () => {
    const seen = new Set<string>()
    // Size pages are listed by size; form pages by name, so sizes may repeat.
    for (const page of LANDING_PAGES.filter((p) => !p.linkLabel)) {
      const key = `${page.group ?? page.kind} ${page.targetKb}`
      expect(seen.has(key)).toBe(false)
      seen.add(key)
    }
  })

  it('aims under the stricter kilobyte', () => {
    const page = pageForPath('/compress-pdf-to-200kb')!
    expect(pageTargetBytes(page)).toBe(200_000)
  })
})

describe('presetToSlider', () => {
  it('never lands above the limit, for every page and a range of files', () => {
    for (const page of LANDING_PAGES) {
      const limit = pageTargetBytes(page)
      for (const [lo, hi] of [
        [1024, 50 * 1024 * 1024],
        [Math.floor(limit * 0.4), limit * 3],
        [limit, limit * 1.01],
      ]) {
        const bytes = sliderToBytes(presetToSlider(limit, lo, hi), lo, hi)
        expect(bytes).toBeLessThanOrEqual(limit)
        // And not needlessly far under it: within one slider step.
        expect(bytes).toBeGreaterThan(limit * 0.98)
      }
    }
  })
})

describe('keepUnits', () => {
  it('glues sizes to their units and leaves other spaces alone', () => {
    expect(keepUnits('under 200 KB at 50 dpi, 1 MB or 800 pixels')).toBe(
      'under 200\u00a0KB at 50\u00a0dpi, 1\u00a0MB or 800\u00a0pixels',
    )
  })
})

describe('landing page guides', () => {
  it('gives every page its own guide, so the pages are not near-duplicates', () => {
    const bodies = LANDING_PAGES.map((p) => [...p.guide.paragraphs, ...p.guide.tips].join(' '))
    expect(new Set(bodies).size).toBe(LANDING_PAGES.length)
    for (const page of LANDING_PAGES) {
      expect(page.guide.paragraphs.length).toBeGreaterThan(0)
      expect(page.guide.tips.length).toBeGreaterThan(0)
    }
  })
})

describe('pages in search', () => {
  // The site was visible in search with the pages it had in late September;
  // the batches added in October were followed by it dropping out. Those are
  // retired: no page, no sitemap entry, a plain 404. Their presets remain.
  it('keeps only the September pages, all offered to search', () => {
    expect(LANDING_PAGES).toHaveLength(37)
    expect(LANDING_PAGES.filter((p) => p.noindex)).toEqual([])
  })

  it('gives a retired form no page, but keeps its preset', () => {
    expect(RETIRED_FORMS.length).toBeGreaterThan(0)
    for (const form of RETIRED_FORMS) {
      expect(pageForPath(`/${form.slug}`), form.slug).toBeUndefined()
      expect(pageHref(form)).toBe(`/?form=${form.slug}`)
      expect(retiredFormFor(`?form=${form.slug}`)).toBe(form)
    }
    expect(retiredFormFor('?form=ibps-photo')).toBeUndefined()
    expect(pageHref(pageForPath('ibps-photo')!)).toBe('/ibps-photo')
  })

  it('never links a live page to a retired one', () => {
    for (const page of LANDING_PAGES) {
      for (const p of relatedLinks(page).pages) expect(p.retired, `${page.slug} -> ${p.slug}`).toBeFalsy()
    }
  })
})

describe('page questions', () => {
  // Each landing page carries its own questions in place of the shared FAQ,
  // so that pages do not share most of their text.
  it('gives every page at least two of its own', () => {
    for (const page of LANDING_PAGES) {
      expect(page.faq?.length ?? 0, page.slug).toBeGreaterThanOrEqual(2)
    }
  })

  it('never repeats a question on another page', () => {
    const questions = LANDING_PAGES.flatMap((p) => p.faq?.map((f) => f.q) ?? [])
    expect(new Set(questions).size).toBe(questions.length)
  })
})

describe('links between pages', () => {
  it('reaches every page from at least three others', () => {
    // The home page lists every page; the rest come from related links.
    const inbound = new Map(LANDING_PAGES.map((p) => [p.slug, 1]))
    for (const page of LANDING_PAGES) {
      const linked = new Set([...relatedLinks(page).pages, ...seeAlso(page)].map((p) => p.slug))
      for (const slug of linked) inbound.set(slug, (inbound.get(slug) ?? 0) + 1)
    }
    for (const [slug, count] of inbound) expect(count, slug).toBeGreaterThanOrEqual(3)
  })

  it('goes both ways, and never repeats a link', () => {
    for (const page of LANDING_PAGES) {
      const also = seeAlso(page)
      expect(new Set(also).size, page.slug).toBe(also.length)
      expect(also).not.toContain(page)
      for (const other of also) {
        expect([...relatedLinks(other).pages, ...seeAlso(other)]).toContain(page)
        expect(relatedLinks(page).pages, page.slug).not.toContain(other)
      }
    }
  })
})

describe('relatedLinks', () => {
  const slugs = (slug: string) => relatedLinks(pageForPath(slug)).pages.map((p) => p.slug)

  it('lists the other pages for the same organisation', () => {
    expect(relatedLinks(pageForPath('ibps-photo')).title).toBe('More for IBPS')
    expect(slugs('ibps-photo')).toEqual(['ibps-signature'])
  })

  it('gives a page without siblings the sizes either side of it', () => {
    expect(relatedLinks(pageForPath('compress-pdf-to-200kb')).title).toBe('Related pages')
    expect(slugs('compress-pdf-to-200kb')).toEqual([
      'compress-pdf-to-100kb',
      'compress-pdf-to-150kb',
      'compress-pdf-to-300kb',
      'compress-pdf-to-400kb',
    ])
    expect(relatedLinks(pageForPath('compress-pdf-to-200kb')).group).toBe('PDF')
    expect(slugs('compress-pdf-to-50kb')).toHaveLength(4)
  })

  it('never lists the page itself, and nothing on the home page', () => {
    for (const page of LANDING_PAGES) {
      const { pages } = relatedLinks(page)
      expect(pages.length).toBeGreaterThan(0)
      expect(pages).not.toContain(page)
    }
    expect(relatedLinks(undefined).pages).toEqual([])
  })
})
