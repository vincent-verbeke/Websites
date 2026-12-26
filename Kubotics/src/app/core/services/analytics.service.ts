import { Injectable, inject } from '@angular/core';
import { NavigationEnd, Router } from '@angular/router';
import { filter } from 'rxjs';

/**
 * Typed frontend analytics — the Phase 1 AnalyticsService of
 * GTM_MIGRATION_ANALYSIS_2026-11-15.md (deliverables 2 + 3).
 *
 * Pushes CANONICAL GTM objects onto `window.dataLayer`
 * (`{event: "<name>", ...}`) so GTM triggers can bind to stable event names
 * once the container id lands in environment.prod.ts. Until then every push
 * just queues on the dataLayer array that index.html already creates — no
 * tags load, nothing changes (inert-until-GTM rollout, analysis §3).
 *
 * Rules baked in:
 *  - Event names are the spec list, stable, lowercase snake_case.
 *  - NO PII ever enters a push (names, emails, phones, free text).
 *  - `generate_lead` / `schedule_appointment` always carry an idempotent
 *    `event_id` (uuid) so a GTM conversion tag and any future backend
 *    Measurement-Protocol mirror can dedupe (spec §4/§6).
 *  - Exactly ONE page_view per history change: route changes dedupe on URL.
 *  - Consent Mode stays a SINGLE system: the index.html inline gtag consent
 *    default/update + cookie-consent component already ride the dataLayer
 *    (gtag() == dataLayer.push(arguments)) — this service deliberately has
 *    NO consent methods (analysis §4: no second consent system).
 *
 * GA4 vs GTM dual-write (fix 2026-12-26, GA4 issues investigation):
 *  `gtag.js` does NOT read `{event: "x", ...}` dataLayer objects — that is
 *  GTM's language. Everything pushed only to the dataLayer was therefore
 *  invisible to GA4 (verified: `generate_lead` = 0 events all-time while
 *  `qualify_lead` = 10; SPA route `page_view`s never arrived). So `track()`
 *  and `pageView()` now push the canonical object AND forward it to gtag.
 *  index.html configures GA4 with `send_page_view:false`, so `pageView()`
 *  is the single source of page_views (no double count on first load).
 *  `gtagForward()` stays as the explicit bridge for call sites that skip
 *  `track()`.
 *
 * Legacy direct gtag calls in business components stay until Phase 3 evidence
 * (analysis §3/§5 deliverable 6); `gtagForward()` is the one-line bridge for
 * the deferred call-site migration (dual-write: gtag for GA4 today, canonical
 * object for GTM).
 */
export type AnalyticsEventName =
  | 'page_view'
  | 'cta_click'
  | 'form_start'
  | 'generate_lead'
  | 'roi_calculator_interaction'
  | 'roi_result_view'
  | 'outbound_click'
  | 'schedule_appointment';

/** Scalars only — objects/arrays rejected by convention, PII forbidden. */
export type AnalyticsParams = Record<string, string | number | boolean | undefined>;

/** Conversion events (spec §4): must carry event_id for cross-surface dedupe. */
const CONVERSION_EVENTS = new Set<AnalyticsEventName>([
  'generate_lead',
  'schedule_appointment',
]);

/**
 * Google Ads conversion `send_to` for the "Submit lead form" conversion
 * action (Google Ads e-mail 2026-11-20 18:45, conversion ID
 * AW-17955497634 — the matching global site tag config is in index.html).
 */
export const ADS_CONVERSION_SUBMIT_LEAD_FORM =
  'AW-17955497634/JUoDCK_prLwdEKLN7PFC';

/**
 * Meta pixel standard events used as Meta conversion targets (pixel
 * 1520583619920505, live since 21 Nov): `Lead` on every successful lead
 * submission, `Schedule` when a meeting/booking is confirmed. Campaigns
 * optimize against these once they accumulate.
 */
export type MetaStandardEvent = 'Lead' | 'Schedule';

type GWindow = Window & {
  dataLayer?: unknown[];
  gtag?: (...args: unknown[]) => void;
  fbq?: (...args: unknown[]) => void;
};

@Injectable({ providedIn: 'root' })
export class AnalyticsService {
  private readonly router = inject(Router);
  private lastPageViewUrl: string | null = null;
  private routerTrackingOn = false;

  /**
   * Push one canonical event: `{event, ...params}` (+ `event_id` for
   * conversion events when the caller did not supply one) AND forward the
   * same payload to gtag so GA4 actually receives it (see dual-write note
   * in the class doc — dataLayer objects alone never reach GA4).
   */
  track(name: AnalyticsEventName, params?: AnalyticsParams): void {
    if (typeof window === 'undefined') return; // SSR/prerender: no-op
    const payload: Record<string, unknown> = { event: name, ...params };
    if (CONVERSION_EVENTS.has(name) && payload['event_id'] === undefined) {
      payload['event_id'] = newEventId();
    }
    this.push(payload);
    const { event: _event, ...gtagParams } = payload;
    this.gtagForward(name, gtagParams);
  }

  /**
   * SPA page_view. Exactly one push per URL: consecutive NavigationEnds with
   * the same target (guards, redirects back) dedupe on URL.
   *
   * Sends to GA4 as well as the dataLayer: index.html sets
   * `gtag('config', …, {send_page_view:false})`, so this is the ONLY
   * page_view sender — first load and every client-side route change alike.
   */
  pageView(url?: string, title?: string): void {
    if (typeof window === 'undefined') return;
    const win = window as GWindow;
    const path = url ?? (win.location.pathname + win.location.search);
    if (path === this.lastPageViewUrl) return;
    this.lastPageViewUrl = path;
    const location = path.startsWith('http')
      ? path
      : win.location.origin + path;
    const pageTitle = title ?? document.title;
    this.push({
      event: 'page_view',
      page_location: location,
      page_title: pageTitle,
    });
    this.gtagForward('page_view', {
      page_location: location,
      page_title: pageTitle,
    });
  }

  /**
   * Subscribe to NavigationEnd -> pageView (browser only, once). Called from
   * the app initializer in app.config.ts. Also emits the current URL once so
   * the initial navigation is covered regardless of subscribe timing.
   */
  initRouterTracking(): void {
    if (typeof window === 'undefined' || this.routerTrackingOn) return;
    this.routerTrackingOn = true;
    this.pageView();
    this.router.events
      .pipe(filter((e): e is NavigationEnd => e instanceof NavigationEnd))
      .subscribe((e) => this.pageView(e.urlAfterRedirects));
  }

  /**
   * Legacy direct GA4 call, for the deferred call-site migration (dual-write
   * bridge — components switch from `(window).gtag(...)` to
   * `analytics.track(...) + analytics.gtagForward(...)`; gtag itself is only
   * removed after Phase 3 evidence, analysis §3 Phase 4).
   * Keeps today's behavior byte-for-byte: same event name, same params.
   */
  gtagForward(name: string, params?: Record<string, unknown>): void {
    if (typeof window === 'undefined') return;
    const win = window as GWindow;
    if (typeof win.gtag === 'function') win.gtag('event', name, params);
  }

  /**
   * Google Ads conversion event snippet (Google Ads e-mail 2026-11-20 18:45):
   * `gtag('event', 'conversion', {send_to: …})` — exactly what Google asks to
   * place on the conversion page. In this SPA "conversion page" = the moment a
   * lead form submit succeeds, so callers fire it from their success handler
   * (once per completed submission). Needs the `AW-17955497634` config in
   * index.html; Consent Mode v2 from index.html governs it like every tag.
   */
  trackAdsConversion(
    sendTo: string = ADS_CONVERSION_SUBMIT_LEAD_FORM,
  ): void {
    if (typeof window === 'undefined') return;
    const win = window as GWindow;
    if (typeof win.gtag === 'function') win.gtag('event', 'conversion', { send_to: sendTo });
  }

  /**
   * Meta pixel standard-event conversion (`fbq('track', …)`). Consent stays
   * centralized: index.html inits the pixel with `fbq('consent','revoke')`
   * and the cookie-consent component grants/revokes, so Meta's own gating
   * drops this call while consent is not granted. Callers fire it from their
   * success handler (once per completed action).
   */
  trackMetaEvent(event: MetaStandardEvent): void {
    if (typeof window === 'undefined') return;
    const win = window as GWindow;
    if (typeof win.fbq === 'function') win.fbq('track', event);
  }

  private push(entry: Record<string, unknown>): void {
    const win = window as GWindow;
    // index.html creates dataLayer; ||= keeps tests/prerender order-safe.
    (win.dataLayer ??= []).push(entry);
  }
}

function newEventId(): string {
  const c = globalThis.crypto as Crypto | undefined;
  if (typeof c?.randomUUID === 'function') return c.randomUUID();
  // Fallback (non-secure contexts): RFC4122-shaped v4 via Math.random.
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0;
    const v = ch === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}
