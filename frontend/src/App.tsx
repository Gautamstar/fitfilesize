/**
 * Top-level state machine.
 *
 * A single `phase` value decides what is on screen, and each phase renders
 * exactly one component. Two panels can never show at once, because `phase`
 * cannot hold two values.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { Analytics } from '@vercel/analytics/react'
import { SpeedInsights } from '@vercel/speed-insights/react'
import { fadeUp } from './anim'
import { Dropzone } from './components/Dropzone'
import { FormFinder } from './components/FormFinder'
import { FormSet } from './components/FormSet'
import { ErrorPanel } from './components/ErrorPanel'
import { ExtensionNote } from './components/ExtensionNote'
import { Landing } from './components/Landing'
import { LimitChips } from './components/LimitChips'
import { Logo } from './components/Logo'
import { ProgressPanel } from './components/ProgressPanel'
import { ResultPanel } from './components/ResultPanel'
import { ReadingPanel } from './components/ReadingPanel'
import { TargetPicker } from './components/TargetPicker'
import { ThemeToggle } from './components/ThemeToggle'
import { TipLink } from './components/TipLink'
import { useCountdown } from './hooks/useCountdown'
import { useProgressStream } from './hooks/useProgressStream'
import { analyzeJob, deleteJob, getJob, startCompress, uploadFile } from './lib/api'
import { fileProblem, readImageSize } from './lib/fileCheck'
import { describeSource, isAcceptedFile } from './lib/format'
import {
  keepUnits,
  pageForPath,
  pageMinBytes,
  pageResize,
  pageTargetBytes,
  retiredFormFor,
  type LandingPage,
} from './lib/landing'
import { needsOriginal, shrinkForUpload, type Shrunk } from './lib/shrink'
import type { MediaKind, Resize } from './types/api'

type Phase = 'drop' | 'analyzing' | 'target' | 'progress' | 'result' | 'error'

/**
 * How long an upload may take before we say why. A free-tier backend that has
 * been idle takes up to a minute to wake, and without a word that looks hung.
 */
const SLOW_UPLOAD_MS = 5000
/** How often the page asks whether its analysis is waiting its turn. */
const QUEUE_POLL_MS = 1500

/**
 * Analyze, and meanwhile tell the visitor if the analysis is queued behind
 * other uploads (the server analyzes two at a time). Asking is best effort:
 * a failed poll changes nothing, and the answer never delays the result.
 */
async function analyzeUntilDone(jobId: string, setQueued: (queued: boolean) => void) {
  const poll = window.setInterval(() => {
    getJob(jobId)
      .then((st) => setQueued(st.waiting === 'analysis'))
      .catch(() => {})
  }, QUEUE_POLL_MS)
  try {
    return await analyzeJob(jobId)
  } finally {
    window.clearInterval(poll)
    setQueued(false)
  }
}

/** Everything we learn about the file from /upload and /analyze. */
interface JobInfo {
  jobId: string
  filename: string
  kind: MediaKind
  originalBytes: number
  /** "2.4 MB, 3 pages" or "2.4 MB, 3000 x 2000", built once at upload. */
  meta: string
  pages: number
  floor: number
}

interface AppProps {
  /**
   * The URL path. Passed in rather than read from window.location so the same
   * component renders at build time (scripts/seo-pages.mjs pre-renders every
   * page to HTML) and in the browser, where main.tsx hydrates that HTML.
   */
  path: string
}

function App({ path }: AppProps) {
  // Set on a search landing page such as /compress-pdf-to-200kb.
  const pathPage = pageForPath(path)
  // A form whose page was retired, picked in the form search: the home page
  // with ?form=slug. Read after hydration, since the pre-rendered home page
  // cannot know the query.
  const [preset, setPreset] = useState<LandingPage | undefined>(undefined)
  const landing = pathPage ?? preset
  // A form page's own rules: exact pixels and a minimum size, besides its limit.
  const formResize = useMemo(() => (landing ? pageResize(landing) : null), [landing])
  const formMin = landing ? pageMinBytes(landing) : null
  // A form page names its form and lists what the form asks for.
  const form = landing?.spec && landing.title ? { name: landing.title, spec: landing.spec } : null
  // At an exact pixel size a PNG or WebP keeps its format (a see-through
  // emoji stays see-through), except for a form whose rules say JPEG.
  const keepFormat = !landing?.spec?.includes('JPEG')
  const [phase, setPhase] = useState<Phase>('drop')
  const [job, setJob] = useState<JobInfo | null>(null)
  const [targetBytes, setTargetBytes] = useState(0)
  // The exact pixel size of the last run, kept so "Try another size" does not
  // make the visitor type it again.
  const [resize, setResize] = useState<Resize | null>(formResize)
  // The minimum sent with the last run, for an automatic restart to reuse.
  const [minBytes, setMinBytes] = useState<number | null>(null)
  const [dropError, setDropError] = useState<string | null>(null)
  // Said after "Delete now", which otherwise just puts the page back.
  const [notice, setNotice] = useState<string | null>(null)
  const [targetWarning, setTargetWarning] = useState<string | null>(null)
  const [fatalError, setFatalError] = useState<string | null>(null)
  const [slowUpload, setSlowUpload] = useState(false)
  const [analysisQueued, setAnalysisQueued] = useState(false)
  // Upload progress, 0 to 1, while the file is being sent; null after.
  const [uploaded, setUploaded] = useState<number | null>(null)
  const [fileBytes, setFileBytes] = useState(0)
  // The dropped image, read locally for the crop box. Released when replaced.
  const [preview, setPreview] = useState<string | null>(null)
  useEffect(
    () => () => {
      if (preview) URL.revokeObjectURL(preview)
    },
    [preview],
  )
  // The limit picked before upload. A landing page preselects its own; null
  // means "Other", and the picker then suggests a size from the file.
  const [limit, setLimit] = useState<number | null>(landing ? pageTargetBytes(landing) : 1_000_000)
  // Whether that limit is one the visitor chose: a landing page's size (they
  // searched for it) or a chip they clicked. The home page's 1 MB default is
  // only a suggestion, so it gets no head-start run.
  const [limitChosen, setLimitChosen] = useState(landing !== undefined)

  // The URL is outside React; its preset applies once, as if the form had a page.
  useEffect(() => {
    if (pathPage) return
    const form = retiredFormFor(window.location.search)
    if (!form) return
    setPreset(form)
    setLimit(pageTargetBytes(form))
    setLimitChosen(true)
    setResize(pageResize(form))
  }, [pathPage])

  const streaming = phase === 'progress' || phase === 'result'
  const stream = useProgressStream(job?.jobId ?? null, streaming)

  const reset = useCallback(
    (message?: string) => {
      setPhase('drop')
      setJob(null)
      setTargetBytes(0)
      setResize(formResize)
      setPreview(null)
      setTargetWarning(null)
      setFatalError(null)
      setDropError(message ?? null)
    },
    [formResize],
  )

  const secondsLeft = useCountdown(phase === 'result' ? stream.expiresAt : null, () =>
    reset('We deleted that file. Upload it again if you still need it.'),
  )

  // Move the machine forward when the stream reaches a terminal event.
  useEffect(() => {
    if (stream.result) setPhase('result')
  }, [stream.result])

  // The file the visitor dropped, kept so a run the server lost (a restart,
  // a deploy, Redis forgetting the job) can start again without them.
  const fileRef = useRef<File | null>(null)
  // What was actually sent: the file itself, or the smaller copy made for a
  // small limit (lib/shrink.ts), with its size, while that copy is in use.
  const sentRef = useRef<File | null>(null)
  const shrunkRef = useRef<Shrunk | null>(null)
  const autoRestarted = useRef(false)
  const [restarting, setRestarting] = useState(false)
  // What a restart needs, read when an error arrives. Through a ref so the
  // effect below runs for a new error, not for every change in these.
  const runRef = useRef({ job, targetBytes, resize, minBytes, keepFormat })
  useEffect(() => {
    runRef.current = { job, targetBytes, resize, minBytes, keepFormat }
  }, [job, targetBytes, resize, minBytes, keepFormat])

  useEffect(() => {
    if (!stream.error) return
    const file = sentRef.current
    const { job, targetBytes, resize, minBytes, keepFormat } = runRef.current
    const lostByServer = /server restarted|lost track/i.test(stream.error)
    if (!lostByServer || !file || !job || autoRestarted.current) {
      setFatalError(stream.error)
      setPhase('error')
      return
    }
    // Once per file: a server that keeps losing runs is really down, and
    // looping would only spend the visitor's upload budget.
    autoRestarted.current = true
    const lostMessage = stream.error
    setRestarting(true)
    setFileBytes(file.size)
    setUploaded(0)
    setPhase('analyzing')
    ;(async () => {
      try {
        const up = await uploadFile(file, undefined, setUploaded)
        setUploaded(null)
        await startCompress(up.job_id, targetBytes, resize, undefined, false, minBytes, keepFormat)
        setJob({ ...job, jobId: up.job_id })
        setPhase('progress')
      } catch {
        setFatalError(lostMessage)
        setPhase('error')
      } finally {
        setRestarting(false)
        setUploaded(null)
      }
    })()
    // The job id too: a second loss with the same message is still a new
    // error. The stream never reports one job's error under another's id.
  }, [stream.error, job?.jobId])

  // Upload, then analyze, then show the picker.
  const handleFile = async (file: File) => {
    setDropError(null)
    setNotice(null)

    if (!isAcceptedFile(file)) {
      setDropError(
        `We take PDF, JPEG, PNG, GIF, WebP, TIFF, BMP and HEIC files, and ${file.name} is none of these.`,
      )
      return
    }
    // What the server would refuse, said now instead of after the upload.
    const problem = await fileProblem(file)
    if (problem) {
      setDropError(problem)
      return
    }

    fileRef.current = file
    autoRestarted.current = false
    setFileBytes(file.size)
    setUploaded(0)
    setPhase('analyzing')
    // For a limit far below a big photo, a smaller copy that gets the same
    // answer; null sends the file as it is.
    const shrunk = await shrinkForUpload(file, limit)
    const sent = shrunk?.file ?? file
    shrunkRef.current = shrunk
    sentRef.current = sent
    setFileBytes(sent.size)
    const slowTimer = window.setTimeout(() => setSlowUpload(true), SLOW_UPLOAD_MS)
    try {
      let up
      try {
        up = await uploadFile(sent, undefined, setUploaded)
      } finally {
        window.clearTimeout(slowTimer)
        setSlowUpload(false)
        setUploaded(null)
      }
      const an = await analyzeUntilDone(up.job_id, setAnalysisQueued)
      // The visitor's own file, not the copy: its size is what "before" and
      // the picker's range mean, and its pixels are what they know it by.
      const own = shrunk ? await readImageSize(file).catch(() => null) : null
      const ownBytes = shrunk ? file.size : up.size_bytes
      setJob({
        jobId: up.job_id,
        filename: up.filename,
        kind: up.kind,
        originalBytes: ownBytes,
        meta: describeSource(
          up.kind,
          ownBytes,
          up.pages,
          own?.width ?? up.width,
          own?.height ?? up.height,
        ),
        pages: up.pages,
        floor: an.floor_estimate,
      })
      setPreview(up.kind === 'image' ? URL.createObjectURL(file) : null)
      setPhase('target')
      // Head-start: a size the visitor chose before upload (a landing page's,
      // or a chip they clicked) is what they usually go on to compress with,
      // so start that run now, while they look at the picker. Their Compress
      // adopts it when the settings match and replaces it when not. Best
      // effort: if this fails, Compress starts the run as it always did.
      // On a form page, with the form's pixel size and minimum too, which is
      // what the picker opens with.
      const headResize = up.kind === 'image' ? resize : null
      const copyServes = !shrunk || (limit !== null && !needsOriginal(shrunk, limit, headResize))
      if (limitChosen && limit !== null && copyServes && (limit < up.size_bytes || headResize)) {
        startCompress(
          up.job_id,
          limit,
          headResize,
          undefined,
          true,
          minFor(limit),
          keepFormat,
        ).catch(() => {})
      }
    } catch (err) {
      setDropError(err instanceof Error ? err.message : 'upload failed')
      setPhase('drop')
    }
  }

  // A form page's minimum, for any limit above it. (Below it the two cannot
  // both hold, and the visitor's own choice wins.)
  const minFor = (target: number) => (formMin !== null && target > formMin ? formMin : null)

  // Queue the run and switch to the live progress view.
  const handleCompress = async (target: number, nextResize: Resize | null) => {
    if (!job) return
    setTargetWarning(null)
    setTargetBytes(target)
    setResize(nextResize)
    const min = minFor(target)
    setMinBytes(min)
    let jobId = job.jobId
    const original = fileRef.current
    if (shrunkRef.current && original && needsOriginal(shrunkRef.current, target, nextResize)) {
      // A limit or pixel size the smaller copy cannot serve: send the file
      // itself, and let the copy's upload go.
      setFileBytes(original.size)
      setUploaded(0)
      setPhase('analyzing')
      try {
        jobId = (await uploadFile(original, undefined, setUploaded)).job_id
      } catch (err) {
        setTargetWarning(err instanceof Error ? err.message : 'upload failed')
        setPhase('target')
        return
      } finally {
        setUploaded(null)
      }
      deleteJob(job.jobId).catch(() => {})
      shrunkRef.current = null
      sentRef.current = original
      setJob({ ...job, jobId })
    }
    try {
      await startCompress(jobId, target, nextResize, undefined, false, min, keepFormat)
      setPhase('progress')
    } catch (err) {
      setTargetWarning(err instanceof Error ? err.message : 'could not start compression')
      setPhase('target')
    }
  }

  const handleDelete = async () => {
    if (job) {
      try {
        await deleteJob(job.jobId)
      } catch {
        // Already gone is fine.
      }
    }
    reset()
    setNotice('Your files were deleted.')
  }

  // A form page names the files its form takes; other pages take anything.
  const dropFormats =
    landing?.group === 'Discord'
      ? 'GIF, PNG, JPG or WebP'
      : landing?.group === 'GIF'
        ? 'GIF'
        : form
          ? landing?.kind === 'pdf'
            ? 'PDF'
            : 'JPG, PNG, HEIC or another photo'
          : undefined

  // One panel per phase. Pulled out so the animation wrapper below stays
  // readable and so `phase` is the single thing deciding what is on screen.
  const panel = () => {
    switch (phase) {
      case 'drop': {
        const chips = (
          <LimitChips
            value={limit}
            onChange={(next) => {
              setLimit(next)
              setLimitChosen(true)
            }}
            extra={landing ? pageTargetBytes(landing) : undefined}
          />
        )
        return (
          <Dropzone onFile={handleFile} error={dropError} formats={dropFormats} notice={notice}>
            {form ? <FormSet name={form.name}>{chips}</FormSet> : chips}
          </Dropzone>
        )
      }

      case 'analyzing':
        return (
          <ReadingPanel
            uploaded={uploaded}
            fileBytes={fileBytes}
            slow={slowUpload}
            restarting={restarting}
            queued={analysisQueued}
          />
        )

      case 'target':
        return job ? (
          <TargetPicker
            filename={job.filename}
            meta={job.meta}
            originalBytes={job.originalBytes}
            floor={job.floor}
            kind={job.kind}
            warning={targetWarning}
            onCompress={handleCompress}
            onCancel={() => {
              // Delete the upload rather than leave it waiting, which also
              // stops a head-start run working on a file nobody wants.
              deleteJob(job.jobId).catch(() => {})
              reset()
            }}
            initialTarget={limit ?? undefined}
            minBytes={formMin}
            initialResize={resize}
            preview={preview}
            // Only while the form's own limit is the one in use: after a
            // different chip, "Set for" would no longer be true.
            form={form && landing && limit === pageTargetBytes(landing) ? form : null}
            keepFormat={keepFormat}
          />
        ) : null

      case 'progress':
        return job ? (
          <ProgressPanel
            filename={job.filename}
            targetBytes={targetBytes}
            search={stream.search}
            queued={stream.queued}
          />
        ) : null

      case 'result':
        return job && stream.result ? (
          <ResultPanel
            jobId={job.jobId}
            // The visitor's own file size, even when a smaller copy was sent.
            result={{ ...stream.result, original_bytes: job.originalBytes }}
            secondsLeft={secondsLeft}
            onRetry={() => setPhase('target')}
            onDelete={handleDelete}
            search={stream.search}
            filename={job.filename}
            kind={job.kind}
            resize={job.kind === 'image' ? resize : null}
            minBytes={minBytes}
            keepFormat={keepFormat}
            pages={job.pages}
            formName={
              form && landing && targetBytes === pageTargetBytes(landing) ? form.name : null
            }
          />
        ) : null

      case 'error':
        return <ErrorPanel message={fatalError ?? 'compression failed'} onRestart={() => reset()} />
    }
  }

  return (
    <div className="shell">
      <a className="skip-link" href="#main">
        Skip to the upload
      </a>
      <header className="topbar">
        <a className="brand" href="/" aria-label="FitFileSize home">
          <Logo />
          <span className="brand-name">FitFileSize</span>
        </a>
        <div className="topbar-end">
          <ThemeToggle />
        </div>
      </header>

      {/* No entrance animation: this is the page's largest content, and an
          element that starts at opacity 0 does not count as painted until it
          has faded in, which is what Google's LCP measures. */}
      {/* Once a file is in, the page is about that file: the heading shrinks
          and the pitch goes, so the controls start near the top of a phone. */}
      <section className={phase === 'drop' ? 'hero' : 'hero hero-compact'}>
        {/* On a landing page the H1 is the search phrase itself, since that is
            what the visitor typed and what the page should rank for. */}
        <h1>{landing?.title ?? landing?.heading ?? 'Make any file fit the upload limit'}</h1>
        {landing?.spec ? (
          // The form's requirements, as it states them, under its name.
          <p className="hero-spec">
            {landing.spec.map((item) => (
              <span key={item}>{item}</span>
            ))}
          </p>
        ) : null}
        {phase === 'drop' ? (
          <p className="tagline">
            {(landing && keepUnits(landing.blurb)) ??
              'Compress a PDF or image to the exact size a form asks for. Free, no sign-up, and your file is deleted within minutes.'}
          </p>
        ) : null}
        {/* A form page is already the answer; everywhere else, find one. */}
        {phase === 'drop' && !form ? <FormFinder /> : null}
        {landing?.org ? (
          // A page named for a form must not pass for the form's own site.
          <p className="hero-note">Independent tool, not affiliated with {landing.org}.</p>
        ) : null}
      </section>

      <main id="main" tabIndex={-1}>
        {/* mode="wait" lets the outgoing panel finish before the next rises in,
            so the two never overlap mid-transition. */}
        {/* initial={false}: the first panel is part of the pre-rendered page
            and shows at once; only later phase changes animate. */}
        <AnimatePresence mode="wait" initial={false}>
          <motion.div
            key={phase}
            variants={fadeUp}
            initial="hidden"
            animate="show"
            exit={{ opacity: 0, y: -8, transition: { duration: 0.18 } }}
          >
            {panel()}
          </motion.div>
        </AnimatePresence>

        {phase === 'drop' ? (
          <ul className="trust">
            <li>
              <TrustIcon d="M12 3 5 6v5c0 4.4 3 8.3 7 9.5 4-1.2 7-5.1 7-9.5V6l-7-3z" />
              Deleted automatically
            </li>
            <li>
              <TrustIcon d="M20 6 9 17l-5-5" />
              Free, no watermark
            </li>
            <li>
              <TrustIcon d="M4 12a8 8 0 1 0 16 0 8 8 0 0 0-16 0zm8-4v4l3 2" />
              Gentlest setting that fits
            </li>
          </ul>
        ) : null}

        {/* Pitch belongs on a fresh page only. Once a file is in flight the
            page should be about that file. */}
        {phase === 'drop' ? <Landing page={pathPage} /> : null}
      </main>

      <footer className="site-foot">
        <a className="brand brand-small" href="/">
          <Logo size={20} />
          <span className="brand-name">FitFileSize</span>
        </a>
        <p>
          Files are deleted automatically: your original 5 minutes after compression, the result
          after 10. Anything you upload but don't compress is gone within 30 minutes.
        </p>
        {/* Added after hydration in a desktop Chromium browser. The footer is
            the page's end, so appearing late moves nothing. The result panel
            has its own line, so not twice. */}
        {phase === 'result' ? null : <ExtensionNote where="page" />}
        <nav className="foot-links" aria-label="Site">
          <a href="/about.html">About</a>
          <a href="/privacy.html">Privacy</a>
          <a href="/terms.html">Terms</a>
          <a href="/claude.html">Use from Claude</a>
          <a href="https://api.fitfilesize.com/docs">API</a>
          <TipLink>Support FitFileSize</TipLink>
        </nav>
      </footer>

      {/* Both are cookieless and record no per-visitor identity, which keeps the
          page consistent with what it promises about the files themselves.
          Analytics gives traffic and referrers; SpeedInsights reports Core Web
          Vitals measured on real visits rather than a synthetic run. */}
      <Analytics />
      <SpeedInsights />
    </div>
  )
}

/** A small line icon for the trust row. Decorative: the text says it all. */
function TrustIcon({ d }: { d: string }) {
  return (
    <svg className="trust-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <path
        d={d}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

export default App
