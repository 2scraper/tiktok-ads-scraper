#!/usr/bin/env python3
"""playwright_scraper.py — TikTok's EU Ad Library.

    python3 playwright_scraper.py --region DE
    python3 playwright_scraper.py --region DE,FR,GB --pages 5 --format both
    python3 playwright_scraper.py --region IT --query nike --days 90

One header gates the whole thing
================================
`library.tiktok.com` is TikTok's advertising transparency library for the
EU/EEA plus GB, CH, NO, IS, LI and TR — 33 regions, taken from the site's
own `/api/v1/support-regions` rather than guessed.

Its search endpoint is a plain POST served to a bare datacentre address
with no key, no account and no cookies. Measured 2026-09-22 from Hetzner,
Helsinki:

    with the browser's headers                         HTTP 200, 12 ads
    the same, minus `x-ccl-str`                        HTTP 421
    content-type + user-agent + referer + x-ccl-str    HTTP 200, 12 ads

So exactly one header gates it, and the page's own JavaScript mints it —
there is no global to read it out of, and a plain `fetch` issued from
inside the page gets 421 too, because the app attaches it in its own HTTP
client.

This engine therefore drives a browser for ONE purpose: open the library,
let it search once, and keep the header it sent. Everything after that is
a cheap POST. `--transport http` is refused with that reason rather than
failing later on a 421 nobody can interpret.

That makes this repo the reverse of tiktok-profile-scraper and
tiktok-video-scraper, whose pages are server-rendered and who treat the browser as a fallback. Gating is
per-ROUTE, and so is the remedy.

`offset` is a decoy
===================
The request body carries an `offset`, the site's own UI increments it, and
it does nothing: offsets 0, 12 and 24 returned the identical twelve ads in
the identical order. Pagination is by `search_id`, a base64 cursor the
response hands back, and the end of the listing is read from that cursor
rather than from `has_more`. `limit` is a decoy too — 12, 50 and 100 all
return twelve.

A run that trusted `offset` would re-collect page one for as long as it
was asked to and report a complete run of duplicates.
"""

import argparse
import json
import logging
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import (sync_playwright, Error as PWError,
                                 TimeoutError as PWTimeout)

from captcha_solver import (detect_recaptcha_v3, detect_recaptcha_in_page,
                            reconcile_detections, solve_recaptcha,
                            CaptchaUnsolvable, INJECT_TOKEN_JS,
                            RECAPTCHA_DISCOVERY_JS, SHAPE_ABSENT,
                            SHAPE_SOLVED, solve_shape_captcha)
from output_writer import (COMPLETE_STOP_REASONS, Advertisement,
                           dedupe_by_key, finish_run,
                           utc_now, EXIT_API_ERROR, EXIT_NO_PRODUCTS,
                           SOURCE_DEFAULT)
import page_flow
from page_flow import SolveBudget
from http_transport import HttpSession, TransportError
import product_parser as parser
from product_parser import (ADS_PER_PAGE, NotAnAdsQuery, STATE_CONTENT,
                            STATE_EMPTY_SUCCESS, STATE_NO_ADS,
                            STATE_SHAPE_CAPTCHA, STATE_TOKEN_REJECTED,
                            STATE_UNKNOWN, TOKEN_HEADER, detect_page_state,
                            library_url, normalise_region, parse_search,
                            search_body, search_url)
from tiktok_payload import PayloadError
from proxy_pool import (from_args as proxy_pool_from_args, to_playwright, mask,
                        ROTATE_MODES, ProxyError, ProxyPool)
import env_config

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("playwright_scraper")

# The one name the shared logic below uses for "the driver failed". Each
# engine binds it to its own library's exception, so everything from
# `_prime_session` downwards is byte-comparable across the three — which is
# what makes "the engines must agree" checkable rather than aspirational.
DriverError = (PWError, PWTimeout)

MODES = ("ads",)
DEFAULT_MODE = "ads"

ENGINE_NAME = "playwright"

# Every remote call is bounded.
REQUEST_TIMEOUT_MS = 30_000
NAVIGATION_TIMEOUT_MS = 60_000

MIN_CARD_MATCHES = page_flow.MIN_CARD_MATCHES


@dataclass
class PageOutcome:
    """One fetch attempt's result, in request order rather than arrival order.

    Merging by arrival order makes the output depend on which
    worker finished first. Workers return these and the caller sorts.
    """
    number: int
    url: str = ""
    rows: List[Any] = field(default_factory=list)
    state: str = STATE_UNKNOWN
    status: Optional[int] = None
    blocked: bool = False
    error: Optional[str] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    attempted: bool = True


def _mask_credentials(text: Any) -> str:
    """Mask every credential in a string, not just the first.

    A masker that handles the first occurrence prints the
    password the other four times and looks like it is working — Playwright
    repeats a CDP endpoint five times in one error, once in the message and
    four more in its call log.
    """
    import re
    out = str(text)
    out = re.sub(r"(?i)\b((?:client)?key|token|api[_-]?key|password)=[^&\s\"']+",
                 r"\1=***", out)
    # The login too, not only the password: a Scraping Browser login is
    # the account and profile id, and a connect failure printed it in
    # full (2026-12-02).
    out = re.sub(r"(wss?://)([^:/@\s]+):([^@\s]+)@", r"\1***:***@", out)
    return out


def _chrome_ua(chromium_version: str) -> str:
    """A user agent built from the Chromium actually installed.

    A hardcoded version drifts from whatever is installed,
    and claiming an older Chrome than the JS engine and TLS handshake
    report is itself a mismatch.
    """
    major = (chromium_version or "").split(".")[0] or "140"
    return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")


def _proxy_failure(exc: Exception) -> str:
    """Name a dead proxy, or "" for anything else.

    Chromium reports a dead proxy as a generic error, not a
    timeout, and the two want opposite responses — a timeout deserves
    another try at the SAME exit, a dead proxy a DIFFERENT one. Catching
    only the timeout type let this escape as a traceback in a sibling repo.
    """
    text = str(exc)
    for marker in ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                   "ERR_PROXY_AUTH_UNSUPPORTED", "ERR_UNEXPECTED_PROXY_AUTH",
                   "ERR_PROXY_CERTIFICATE_INVALID"):
        if marker in text:
            return marker
    return ""


# A `fetch` made from inside the page, for a REMOTE browser.
#
# `context.request` is Playwright's own HTTP client, and it runs where the
# Playwright driver runs — on this machine — with the context's cookies.
# Over `--cdp-endpoint` that is a different address from the Scraping
# Browser's exit, and measured 2026-12-02 it was refused: after the shape
# captcha was solved in the remote page, every search sent through
# `context.request` answered HTTP 421, while the same request from a local
# browser was served. From inside the page it leaves from the exit that
# solved the captcha. A function EXPRESSION, as the other two engines use.
_FETCH_JS = """
async (spec) => {
  const init = {method: spec.method, headers: spec.headers,
                credentials: 'include'};
  if (spec.body) { init.body = spec.body; }
  const response = await fetch(spec.url, init);
  return {status: response.status, text: await response.text(),
          headers: {'bdturing-verify': response.headers.get('bdturing-verify'),
                    'x-vc-bdturing-parameters':
                      response.headers.get('x-vc-bdturing-parameters')}};
}
"""


class _BrowserSession:
    """A browser, a context on tiktok.com, and the request API bound to it.

    A rotation is a FRESH BROWSER: cookies a bot manager
    issued against exit A and replayed from exit B are a stronger signal
    than either address alone. So this object is torn down and rebuilt
    rather than having its proxy swapped underneath it.
    """

    def __init__(self, browser, context, page, proxy_url: Optional[str],
                 client_version: str, user_agent: Optional[str],
                 owns_context: bool = True, fetch_in_page: bool = False):
        self.browser = browser
        # True over `--cdp-endpoint`: requests go out from inside the
        # remote page (see `_FETCH_JS`), not from this machine.
        self.fetch_in_page = fetch_in_page
        self.context = context
        self.page = page
        self.proxy_url = proxy_url
        self.client_version = client_version
        self.user_agent = user_agent
        # False when we adopted the remote browser's existing context
        # instead of creating one. Closing a context we did not create
        # ends a session somebody else's run may still be using.
        self.owns_context = owns_context

    # -- transport ---------------------------------------------------------
    #
    # Two primitives, and the engines' only real difference from each
    # other. Playwright gets an APIRequestContext for free off the browser
    # context; pyppeteer and Selenium have to reach for their own
    # mechanisms. Everything above this line is shared logic.

    def get_text(self, url: str) -> Tuple[Optional[int], Optional[str]]:
        try:
            response = self.context.request.get(
                url, timeout=REQUEST_TIMEOUT_MS)
            return response.status, response.text()
        except PWError as exc:
            raise _TransportError(_mask_credentials(exc)) from exc

    def post_json(self, url: str, headers: Dict[str, str],
                  body: Dict[str, Any]) -> Tuple[Optional[int], Any]:
        self.last_headers = {}
        if self.fetch_in_page:
            return self._post_in_page(url, headers, body)
        try:
            response = self.context.request.post(
                url, headers=headers, data=body, timeout=REQUEST_TIMEOUT_MS)
        except PWError as exc:
            raise _TransportError(_mask_credentials(exc)) from exc
        status = response.status
        # The captcha is announced in a HEADER on an empty 200, so the
        # classifier needs the headers as well as the body.
        self.last_headers = dict(response.headers or {})
        try:
            return status, response.json()
        except Exception:
            # A refusal is not JSON. Hand the body back as text so the
            # classifier can name it rather than the run dying on a decode.
            try:
                return status, response.text()
            except Exception:
                return status, None

    def _post_in_page(self, url: str, headers: Dict[str, str],
                      body: Dict[str, Any]) -> Tuple[Optional[int], Any]:
        spec = {"url": url, "method": "POST", "headers": headers,
                "body": json.dumps(body)}
        try:
            result = self.page.evaluate(_FETCH_JS, spec) or {}
        except DriverError as exc:
            raise _TransportError(_mask_credentials(exc)) from exc
        self.last_headers = {k: v for k, v in
                             (result.get("headers") or {}).items() if v}
        status, text = result.get("status"), result.get("text")
        try:
            return status, json.loads(text) if text else text
        except (TypeError, ValueError):
            # A refusal is not JSON. Hand the body back as text so the
            # classifier can name it rather than the run dying on a decode.
            return status, text

    def goto(self, url: str) -> Optional[int]:
        response = self.page.goto(url, timeout=NAVIGATION_TIMEOUT_MS,
                                  wait_until="domcontentloaded")
        return response.status if response else None

    def content(self) -> str:
        try:
            return self.page.content()
        except PWError:
            return ""

    def count_selector(self, selector: str) -> int:
        try:
            return len(self.page.query_selector_all(selector))
        except PWError:
            return 0

    def evaluate(self, js: str, arg: Any = None) -> Any:
        """Run a function EXPRESSION in the page.

        A function object, never an evaluated string.

        Not because TikTok forbids the alternative — measured 2026-09-22,
        its `content-security-policy` header on a profile page (the sibling
        tiktok-profile-scraper's route) DOES carry
        `'unsafe-eval'`, so a string-eval would work here today. The
        comment inherited with this core claimed the opposite about this
        site, which is the general rule: a copied file's certainty is
        about the repo it came from.

        It stays a function object anyway, for two reasons that do not
        depend on today's header. A CSP is a per-route header a site can
        tighten without telling anyone, and a sibling
        repo recorded a readiness wait died with `EvalError` on the site's
        most obvious URL when exactly that happened. And Selenium's
        `execute_script` takes a function BODY while Playwright and
        pyppeteer take `() => expr`, so an evaluated string is also the
        one thing the three engines cannot spell the same way.
        """
        try:
            return (self.page.evaluate(js, arg) if arg is not None
                    else self.page.evaluate(js))
        except DriverError:
            return None

    @property
    def url(self) -> str:
        try:
            return self.page.url
        except Exception:
            return ""

    def open_search(self, url: str, path_fragment: str,
                    header: str) -> Dict[str, Any]:
        """Open the library with a search in its address; report the page's
        own search: the token it sent and how TikTok answered.

        Playwright's dialect. The OPERATION is named in the shared runner
        and only the spelling lives here, because a shared module that
        carried a snippet would acquire one driver's dialect.

        Returns {"nav_status", "token", "request", "status", "headers"}; a
        key is absent when that part never happened.
        """
        seen: Dict[str, Any] = {}

        def on_request(request):
            if path_fragment in request.url and "token" not in seen:
                value = request.headers.get(header)
                if value:
                    seen["token"] = value
                    seen["request"] = {"url": request.url,
                                       "body": request.post_data}

        def on_response(response):
            if path_fragment in response.url and "status" not in seen:
                seen["status"] = response.status
                seen["headers"] = dict(response.headers or {})

        self.page.on("request", on_request)
        self.page.on("response", on_response)
        try:
            try:
                seen["nav_status"] = self.goto(url)
            except DriverError as exc:
                if _proxy_failure(exc):
                    raise
                seen["nav_error"] = _mask_credentials(exc)
                logger.warning("Could not open %s (%s)", url, seen["nav_error"])
                if page_flow.navigation_interrupted(seen["nav_error"]):
                    # Cut short by the page's own navigation: the caller opens
                    # it again rather than waiting for a search that never left.
                    return seen
            self._wait_until(lambda: "status" in seen, 25)
            if "token" not in seen:
                # The page did not search by itself: press its Search.
                page_flow.wait_for_count(
                    self.count_selector, page_flow.ready_selector(),
                    page_flow.min_matches(),
                    timeout_ms=page_flow.content_timeout_ms())
                self._click_search()
                self._wait_until(lambda: "status" in seen, 20)
        finally:
            for event, handler in (("request", on_request),
                                   ("response", on_response)):
                try:
                    self.page.remove_listener(event, handler)
                except Exception:                          # noqa: BLE001
                    pass
        return seen

    def _wait_until(self, done, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline and not done():
            try:
                self.page.wait_for_timeout(500)
            except DriverError as exc:
                # Only a page or browser that has gone away fails a
                # plain wait (measured 2026-11-27: TargetClosedError
                # once Chromium was killed). A transport failure, not
                # a crash.
                raise _TransportError(_mask_credentials(exc)) from exc

    def click_at(self, x: float, y: float) -> None:
        """A real mouse click at viewport coordinates."""
        try:
            self.page.mouse.click(x, y)
        except DriverError as exc:
            raise _TransportError(_mask_credentials(exc)) from exc

    def _click_search(self):
        """Press the library's own Search button, however it is labelled."""
        try:
            self.page.wait_for_timeout(6000)
            for button in self.page.locator("button").all():
                try:
                    if "search" in (button.inner_text() or "").strip().lower():
                        button.click(timeout=5000)
                        return True
                except DriverError:
                    continue
        except DriverError:
            pass
        return False

    def close(self):
        """Close what this session created, and nothing else.

        `browser.close()` on a `connect_over_cdp` browser disconnects
        rather than shutting the remote one down, so it is safe either
        way. The CONTEXT is not: over CDP we adopt the one the remote
        browser already has, and closing it ends a session that is not
        ours to end.
        """
        if self.owns_context:
            try:
                self.context.close()
            except Exception:
                pass
        try:
            self.browser.close()
        except Exception:
            pass


class _TransportError(RuntimeError):
    """A transport-level failure, already masked."""


class _CaptchaBlocked(_TransportError):
    """TikTok's shape captcha stands in the way and was not solved.

    A subclass, so every caller that already survives a failed mint
    survives this too; the ones that can say "blocked" (exit 3) rather than
    "not obtained" (exit 5) catch it first.
    """


# ---------------------------------------------------------------------------
# Launching
# ---------------------------------------------------------------------------


def _launch_local(pw, args, pool: Optional[ProxyPool]) -> _BrowserSession:
    """A local Chromium, optionally behind one exit from the pool."""
    proxy_url = pool.current if pool else (args.proxy or None)
    launch_kwargs: Dict[str, Any] = {"headless": args.headless}
    proxy_conf = to_playwright(proxy_url)
    if proxy_conf:
        # Credentials go through Playwright's own fields, never onto the
        # command line: `--proxy-server=` becomes part of the browser's
        # argv, readable by anything that can run `ps`.
        launch_kwargs["proxy"] = proxy_conf
    browser = pw.chromium.launch(**launch_kwargs)

    context_kwargs: Dict[str, Any] = {
        "locale": "en-US",
        "viewport": {"width": 1366, "height": 900},
    }
    user_agent = None
    fingerprint = None
    if args.fingerprint:
        from fingerprint_client import (get_fingerprint, fingerprint_user_agent,
                                        playwright_context_kwargs,
                                        playwright_init_script)
        fingerprint = get_fingerprint(args.twocaptcha_key, tags=args.fp_tags,
                                      country=args.fp_country)
        context_kwargs.update(playwright_context_kwargs(fingerprint))
        user_agent = fingerprint_user_agent(fingerprint)
    if not user_agent:
        user_agent = _chrome_ua(browser.version)
    context_kwargs["user_agent"] = user_agent

    context = browser.new_context(**context_kwargs)
    context.set_default_timeout(REQUEST_TIMEOUT_MS)
    if fingerprint is not None:
        context.add_init_script(playwright_init_script(fingerprint))
    page = context.new_page()
    if fingerprint is not None:
        _apply_fingerprint(context, page, fingerprint, user_agent)
    # The `client_version` slot is part of the shared session interface.
    # The Ad Library takes no such parameter — its one gate is the
    # `x-ccl-str` header — so it stays empty rather than carrying a
    # constant nothing reads.
    return _BrowserSession(browser, context, page, proxy_url,
                           "", user_agent)


def _apply_fingerprint(context, page, fingerprint, user_agent) -> None:
    """Give the identity everything the fingerprint states, not just a UA.

    Named the same as its twins in the other two engines, and that is not
    cosmetic: it was `_apply_client_hints` here and `_apply_fingerprint`
    there — one job under two names, which is exactly the drift the
    cross-engine surface check exists to catch. It did not catch it,
    because the check only compared engines that IMPORTED, and a supported
    virtualenv holds one. A third-party audit found it by installing all
    three, which the README tells people not to do.

    `user_agent=` on a context sets `navigator.userAgent` and leaves
    `navigator.userAgentData` reporting the REAL browser. Measured
    2026-09-21 by reading both back out of a live page: the UA said
    `Chrome/150` while the brands said `HeadlessChrome/153`. That is a
    contradiction rather than cover, and it is the half-identity that was
    measured being refused where a complete one was served.

    Applied TOGETHER with the user agent and never alone, for the same
    reason: a bare override is the thing that failed there.

    The parameters differ from the twins' because the drivers do — this
    one takes the context that owns the CDP session, pyppeteer takes its
    event loop, Selenium takes the driver. The NAME is what has to match,
    so a reader looking for "where does this engine apply a fingerprint"
    finds the same word in all three.

    Best effort. If the protocol call is refused, the run continues with
    the identity it has and says so — a fingerprint is cover, and no run
    should die because cover was imperfect.
    """
    from fingerprint_client import user_agent_metadata, accept_language

    metadata = user_agent_metadata(fingerprint)
    if not metadata:
        logger.warning("The fingerprint carried no brand list, so its client "
                       "hints are left alone: a HALF identity is worse than "
                       "none.")
        return
    payload = {"userAgent": user_agent, "userAgentMetadata": metadata}
    language = accept_language(fingerprint)
    if language:
        payload["acceptLanguage"] = language
    platform = metadata.get("platform")
    if platform:
        payload["platform"] = (fingerprint.get("navigator") or {}).get(
            "platform") or platform
    try:
        session = context.new_cdp_session(page)
        session.send("Network.setUserAgentOverride", payload)
        # NOT detached, and that is the whole of it. Detaching the session
        # REVERTS the override: measured 2026-09-21, a run that detached
        # reported `HeadlessChrome/153` in the brands while one that kept
        # the session reported the fingerprint's `Google Chrome/150`. The
        # call succeeded either way, so this failed silently in exactly the
        # way copied code tends to — the tool doing less than it says
        # while reporting success. The session is parked on the page so it
        # lives as long as the browser does.
        page._2captcha_cdp_session = session
    except PWError as exc:
        logger.warning("Could not apply the fingerprint's client hints (%s) — "
                       "the run continues, but navigator.userAgentData will "
                       "disagree with the user agent.",
                       _mask_credentials(exc))


def _connect_remote(pw, args) -> _BrowserSession:
    """Connect to the 2Captcha Scraping Browser API over CDP.

    Never sets a user agent, a fingerprint or a proxy on top: the remote
    browser brings its own, and stacking a second creates a contradiction
    rather than better cover. The engine refuses those
    combinations in `parse_args` rather than quietly dropping them.
    """
    # The upgrade is RETRIED, because a rejection here is usually the
    # service rather than the request. Measured 2026-09-21 against a live
    # Scraping Browser endpoint: three raw WebSocket upgrades seconds
    # apart gave `HTTP 500` instantly on the first and connected on the
    # other two. Un-retried, that is exit 5 on roughly a third of runs for
    # a condition that clears by itself — and it is a known shape: a
    # managed browser answering 500 on the upgrade is the SERVICE failing
    # to raise its own exit, not this code.
    #
    # Deliberately NOT the same thing as a dead proxy. There is no
    # other exit to move to here, so the right response is to ask the same
    # endpoint again after a moment rather than to rotate.
    browser = None
    attempts = max(1, int(getattr(args, "retries", 2)) + 1)
    for attempt in range(1, attempts + 1):
        try:
            browser = pw.chromium.connect_over_cdp(
                args.cdp_endpoint, timeout=NAVIGATION_TIMEOUT_MS)
            break
        except PWError as exc:
            text = _mask_credentials(exc)
            if attempt >= attempts or "profile_locked" in text:
                # `profile_locked` is not transient: another run holds
                # this pid, and asking again cannot help.
                raise PWError(f"could not connect to --cdp-endpoint: "
                              f"{text}") from exc
            logger.warning("Scraping Browser refused the WebSocket upgrade "
                           "(%s) — attempt %d/%d, retrying in %.1fs. This is "
                           "usually the service, not the request.",
                           text.strip()[:120], attempt, attempts,
                           args.retry_delay)
            time.sleep(args.retry_delay)
    adopted = bool(browser.contexts)
    context = browser.contexts[0] if adopted else browser.new_context()
    page = context.pages[0] if context.pages else context.new_page()
    return _BrowserSession(browser, context, page, None,
                           "", None,
                           owns_context=not adopted, fetch_in_page=True)


def _open_http(args, pool: Optional[ProxyPool]) -> HttpSession:
    """Refused, and the reason is the whole architecture of this repo.

    The search endpoint answers HTTP 421 to any request without a valid
    `x-ccl-str`, and that header is generated by the page's own
    JavaScript — there is no global to read it from, and a plain `fetch`
    issued from inside the page gets 421 too, because the app attaches it
    in its own HTTP client. Measured 2026-09-22.

    So a browser is a PREREQUISITE here, not a fallback. The profile and
    video repos are the other way round: their pages are server-rendered and the
    browser is what `--transport auto` reaches for when the site
    challenges. Saying which way round it is, per route, is the point.
    """
    raise NotAnAdsQuery(
        "--transport http cannot work against TikTok's Ad Library: the "
        "search endpoint answers HTTP 421 without an `x-ccl-str` header "
        "that only the page's own JavaScript can mint. Use the default "
        "(--transport browser); the browser mints one token and the "
        "requests after it are cheap.")


def _open_session(pw, args, pool: Optional[ProxyPool]):
    if getattr(args, "transport", "browser") == "http":
        return _open_http(args, pool)
    session = (_connect_remote(pw, args) if args.cdp_endpoint
               else _launch_local(pw, args, pool))
    if args.proxy_rotate == "per-run" or not pool:
        logger.info("Browser up%s", f" via {mask(session.proxy_url)}"
                    if session.proxy_url else "")
    return session


# ---------------------------------------------------------------------------
# Minting the one header that gates the endpoint
# ---------------------------------------------------------------------------


def _prime_session(session, args, url: str,
                   budget: Optional[SolveBudget] = None) -> Optional[int]:
    """Open the Ad Library, let it search once, and keep its token.

    This is the whole reason a browser is here. The app attaches
    `x-ccl-str` to its own requests from inside its HTTP client, so the
    only way to get one is to let the app make a request and watch.

    `url` carries the whole search (`product_parser.library_url`): since
    2026-12-02 that is the only way the page searches by itself.

    The token is REUSABLE — verified by replaying a captured one through
    curl and getting HTTP 200 with twelve ads — so one mint serves a whole
    run, and a 421 later in the run means it went stale, which is its own
    state (`token_rejected`) and is cured by minting another rather than
    by rotating an exit.

    When TikTok answers the page's search with its 3D shape captcha, the
    dialog is solved in the page (each image bought through `budget`) and
    the search is OPENED AGAIN: after "Verification complete" the page's
    own retried search got HTTP 421 and its form reset, while opening the
    same address again was served (measured 2026-12-02). Not solved — no
    key, `--solve-captcha never`, the budget spent, every answer refused —
    raises `_CaptchaBlocked`.
    """
    if budget is None:
        budget = SolveBudget(run=page_flow.run_budget(args))
    status = None
    rounds = reopens = 0
    while True:
        seen = session.open_search(url, parser.SEARCH_PATH, TOKEN_HEADER)
        status = seen.get("nav_status", status)
        state = (detect_page_state(b"", seen.get("status"), url,
                                   seen.get("headers"))
                 if "status" in seen else None)
        if state == STATE_SHAPE_CAPTCHA:
            logger.warning("TikTok answered the library's own search with "
                           "its 3D shape captcha (\"Select 2 objects that "
                           "are the same shape\").")
            # Each captcha round either buys a solve or ends the loop, so
            # the budget bounds it; the +1 bounds a dialog never shown.
            rounds += 1
            if rounds > budget.limit + 1:
                raise _CaptchaBlocked("TikTok's 3D shape captcha kept "
                                      "coming back; the run is blocked.")
            session.shape_captcha = True
            # Third call site, same budget.
            if handle_captcha_if_present(session, args, budget):
                # The page resets itself after "Verification complete";
                # opening the search during that navigation was aborted
                # (net::ERR_ABORTED, 2026-12-02). Let it settle first.
                time.sleep(page_flow.SETTLE_AFTER_SOLVE_S)
                continue
            raise _CaptchaBlocked(
                "TikTok's 3D shape captcha was not solved, so no search "
                "can be made: the run is blocked.")
        token = seen.get("token")
        if (not token and reopens < page_flow.REOPEN_RETRIES
                and page_flow.navigation_interrupted(seen.get("nav_error"))):
            # Transient: open it again. Never a solve.
            reopens += 1
            logger.warning("Opening the search was interrupted by the "
                           "page's own navigation; opening it again "
                           "(%d/%d).", reopens, page_flow.REOPEN_RETRIES)
            time.sleep(page_flow.REOPEN_DELAY_S)
            continue
        if not token:
            raise _TransportError(
                f"could not mint an `{TOKEN_HEADER}` token from {url}. The Ad "
                "Library's own search has to run once for the app to produce "
                "one; if the page did not load or its Search button moved, "
                "that is what to look at. Re-run with --dump-html to see what "
                "arrived.")
        session.search_token = token
        session.search_request = seen.get("request")
        logger.info("Minted an %s token (%d chars) — the run reuses it.",
                    TOKEN_HEADER, len(token))
        return status


def handle_captcha_if_present(session, args, budget: SolveBudget) -> bool:
    """Route to the browser handler, or say why there is nothing to do.

    The annotation on this used to promise a `_BrowserSession`, which
    stopped being true the moment a transport without a page existed. On
    the HTTP transport there is no document to inject a token into and no
    DOM to detect a widget in, so this returns False and says so ONCE per
    run rather than per page — a warning repeated forty times is a warning
    nobody reads.
    """
    if isinstance(session, HttpSession):
        if args.solve_captcha != "never" and not getattr(
                args, "_http_solve_warned", False):
            args._http_solve_warned = True
            logger.warning("A challenge cannot be solved on the HTTP "
                           "transport: there is no page to inject a token "
                           "into. --transport auto (the default) starts a "
                           "browser when the site refuses.")
        return False
    return _handle_captcha_in_browser(session, args, budget)


def _handle_captcha_in_browser(session, args,
                               budget: SolveBudget) -> bool:
    """Detect and, if it is worth paying for, solve a challenge.

    Both call sites — before classification and after — go through the same
    `SolveBudget`, which is the fix: `SOLVES_PER_PAGE` read
    like an enforced limit in every repo in this family and was not one,
    because only the second of the two calls was counted. One page bought
    three solves on a site where a challenge rendered on every fetch.

    A missing key or a solver error is a WARNING and the run continues:
    detection is not the same as blocking, and a run that
    already has data must not die because a solve failed.
    """
    shape = bool(getattr(session, "shape_captcha", False))
    session.shape_captcha = False
    if args.solve_captcha == "never":
        if shape:
            logger.error("TikTok's 3D shape captcha is in the way and "
                         "--solve-captcha is never: not solving it, so the "
                         "run reports it as blocked (exit 3).")
        return False
    if shape:
        return _solve_shape_in_browser(session, args, budget)
    html = session.content()
    if not html:
        return False
    static = detect_recaptcha_v3(html, session.url)
    live = None
    try:
        live = detect_recaptcha_in_page(session.evaluate, session.url)
    except Exception:                              # noqa: BLE001
        live = None
    challenge = reconcile_detections(static, live)
    if challenge is None:
        return False
    if not budget.may_spend():
        logger.warning("A challenge is present and this page's solve budget "
                       "(%d) is already spent — not paying twice for one "
                       "page.", budget.limit)
        return False
    if not args.twocaptcha_key:
        logger.warning("A captcha is present and no --twocaptcha-key was "
                       "given; continuing unsolved. The run reports exit 3 "
                       "if it really was blocked.")
        return False
    if not budget.spend():
        return False
    if args.cdp_endpoint:
        # The token is MINTED over plain HTTPS from this machine and then
        # installed into a browser that is somewhere else entirely. A
        # Scraping Browser endpoint carries a `country-` segment, so the
        # solve can be issued on one continent and replayed from another —
        # and a token a challenge issuer binds to the solving address is
        # then worthless on arrival. Said out loud rather than left to be
        # discovered from a bill: nothing here can fix it, and the remedy
        # is the endpoint's own auto-solve (`Captcha.setAutoSolve`), which
        # runs where the browser is.
        logger.warning("Solving over --cdp-endpoint mints the token from "
                       "THIS machine and installs it into a remote browser, "
                       "so it may be issued on a different exit than the one "
                       "that will use it. If the token is refused, that is "
                       "the likeliest reason.")
    try:
        token = solve_recaptcha(challenge, args.twocaptcha_key,
                                min_score=args.min_score,
                                api_version=args.captcha_api)
    except CaptchaUnsolvable as exc:
        logger.warning("Captcha not solved: %s", _mask_credentials(exc))
        return False
    except Exception as exc:                      # noqa: BLE001
        logger.warning("Captcha solver failed: %s", _mask_credentials(exc))
        return False
    if session.evaluate(INJECT_TOKEN_JS, token) is None:
        logger.warning("Could not inject the solved token into the page.")
        return False
    logger.info("Captcha solved and token injected.")
    return True


def _solve_shape_in_browser(session, args, budget: SolveBudget) -> bool:
    """TikTok's 3D shape dialog, answered in the page through 2Captcha.

    Every image bought goes through `budget.spend()` inside
    `solve_shape_captcha`; the budget draws on the run's `--max-solves`.
    """
    if not args.twocaptcha_key:
        logger.error("TikTok's 3D shape captcha (\"Select 2 objects that are "
                     "the same shape\") is in the way and no 2Captcha key is "
                     "configured (--twocaptcha-key or TWOCAPTCHA_KEY), so it "
                     "cannot be solved. The run reports it as blocked "
                     "(exit 3).")
        return False
    if not budget.may_spend():
        logger.error("TikTok's 3D shape captcha is in the way and the solve "
                     "budget is spent (%d this page, --max-solves %d this "
                     "run): not buying another.", budget.limit,
                     page_flow.run_budget(args).limit)
        return False
    outcome = solve_shape_captcha(session.evaluate, session.click_at,
                                  args.twocaptcha_key, budget)
    if outcome == SHAPE_SOLVED:
        return True
    if outcome == SHAPE_ABSENT:
        logger.warning("The search announced the shape captcha, but no "
                       "dialog appeared on the page; nothing was bought.")
    else:
        logger.error("TikTok's 3D shape captcha was not solved (%s).",
                     outcome)
    return False


# ---------------------------------------------------------------------------
# One page fetch, with the family's retry / block policy around it
# ---------------------------------------------------------------------------


def _dump(args, name: str, payload: Any) -> None:
    """Write the exact bytes a call returned.

    On SUCCESS too, not only on failure: a run can return
    the right count with a field silently unpopulated, and then the exact
    payload is the only way to tell a parsing bug from a too-early
    snapshot.
    """
    if not args.dump_html:
        return
    path = f"{args.out}_{name}.json"
    try:
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, (dict, list)):
                json.dump(payload, handle, ensure_ascii=False)
            else:
                handle.write(str(payload))
        logger.info("Wrote %s", path)
    except OSError as exc:
        logger.warning("Could not write %s: %s", path, exc)

def _call(session, args, url: str, body: Dict[str, Any], budget: SolveBudget,
          label: str) -> Tuple[Optional[int], Any, str]:
    """One search POST, with the minted token, and classify the answer."""
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/plain, */*",
        "referer": parser.UI_URL,
        TOKEN_HEADER: getattr(session, "search_token", "") or "",
    }
    # The page's own client parameters ride along: without them the
    # endpoint answered 421 after a solved captcha (2026-12-02).
    url = parser.with_client_params(url, getattr(session, "search_request",
                                                 None))
    status, payload = session.post_json(url, headers, body)
    state = detect_page_state(payload, status, url,
                              getattr(session, "last_headers", None))
    logger.debug("%s -> http %s, state %s", label, status, state)
    return status, payload, state


def _fetch_with_policy(session_box: Dict[str, Any], pw, args,
                       pool: Optional[ProxyPool], url: str,
                       body: Dict[str, Any], label: str
                       ) -> Tuple[Optional[int], Any, str, bool]:
    """One call plus the retry / rotate / solve policy around it.

    `session_box` holds the live session so a rotation can replace it: a
    rotation is a fresh browser, never a proxy swapped under a live
    session.
    """
    budget = SolveBudget(run=page_flow.run_budget(args))
    attempts = max(1, int(args.retries) + 1)
    blocked_seen = False
    status = payload = None
    state = STATE_UNKNOWN

    # A while rather than a for: switching transport below grants
    # one more attempt, and range() is fixed when the loop starts.
    attempt = 0
    while attempt < attempts:
        attempt += 1
        session = session_box["session"]
        # First of the two solve call sites: clear a challenge BEFORE the
        # answer is judged, so a gated page is not classified on its
        # interstitial.
        if args.solve_captcha == "always":
            handle_captcha_if_present(session, args, budget)
        try:
            status, payload, state = _call(session, args, url, body,
                                           budget, label)
        except (_TransportError, TransportError) as exc:
            state = parser.STATE_ERROR
            payload = str(exc)
            status = None
            exit_failed = _proxy_failure(exc)
            if exit_failed:
                # A dead proxy is NOT a timeout, and the two want opposite
                # responses: a timeout deserves another try at the SAME
                # exit, a dead proxy a DIFFERENT one. Chromium reports it
                # as a generic error rather than as a timeout, which is how
                # this escaped as a traceback in a sibling repo.
                logger.warning("%s failed at the EXIT, not at the site: %s "
                               "via %s. Rotating rather than retrying the "
                               "same address.", label, exit_failed,
                               mask(session.proxy_url))
                if pool:
                    pool.advance(exit_failed)
                    session_box["session"].close()
                    session_box["session"] = _open_session(pw, args, pool)
                    _prime_session(session_box["session"], args,
                                   session_box["prime_url"])
            else:
                logger.warning("%s failed after %d attempt(s): %s",
                               label, attempt, exc)

        if state == STATE_TOKEN_REJECTED:
            # HTTP 421. The remedy is a fresh token, not a fresh exit —
            # so the session is re-primed in place rather than rotated,
            # and this is NOT counted as a block.
            logger.info("%s: the %s token was rejected; minting another.",
                        label, TOKEN_HEADER)
            try:
                _prime_session(session_box["session"], args,
                               session_box["prime_url"])
            except Exception as exc:                       # noqa: BLE001
                logger.error("could not mint a fresh token: %s",
                             _mask_credentials(exc))
                break

        if state == STATE_SHAPE_CAPTCHA:
            # The captcha is answered in the page, where its dialog is: the
            # library's own search is opened again, solved there, and the
            # token re-minted. Our own request carries no dialog to answer.
            blocked_seen = True
            logger.warning("%s: TikTok answered with its 3D shape captcha; "
                           "opening the library's search to solve it.", label)
            spent = budget.spent
            try:
                _prime_session(session_box["session"], args,
                               session_box["prime_url"], budget)
            except _TransportError as exc:
                logger.error("%s: %s", label, _mask_credentials(exc))
                break
            if budget.spent > spent:
                # A solve is not a retry: the page is asked again, and the
                # budget, not --retries, bounds how often that happens.
                attempts += 1
                continue

        if page_flow.counts_as_blocked(state):
            blocked_seen = True
            # `auto` means HTTP until the site says otherwise, and this is
            # otherwise. An HTTP client has nowhere to put a solved token,
            # no cookie jar a challenge issuer will accept and no DOM to
            # find a widget in, so the only useful response to a refusal is
            # to stop being an HTTP client.
            #
            # Once per run, and then never again: a site that challenged
            # once will challenge again, and flapping between transports
            # would pay the browser's start-up cost on every page while
            # looking like it was trying something new.
            if (getattr(args, "transport", "auto") == "auto"
                    and isinstance(session_box["session"], HttpSession)):
                logger.warning("%s was refused over plain HTTP (%s) — "
                               "starting a browser and retrying. This is "
                               "what --transport auto is for, and it happens "
                               "once per run.", label, state)
                session_box["session"].close()
                args.transport = "browser"
                session_box["session"] = _open_session(pw, args, pool)
                _prime_session(session_box["session"], args,
                               session_box["prime_url"])
                # The switch is not a retry: it is the same page asked
                # through the transport that can answer it. Without the
                # extra attempt, `--retries 0` started a browser and
                # never asked it for the page (audit 2026-09-29).
                attempts += 1
                continue
            # Second call site, same budget.
            if page_flow.should_solve(state):
                handle_captcha_if_present(session, args, budget)

        if not page_flow.should_retry(state) or attempt >= attempts:
            break
        if page_flow.counts_as_blocked(state):
            if not page_flow.RETRY_ON_BLOCKED:
                break
            budget_left = (args.proxy_block_retries if pool
                           else page_flow.BLOCK_RETRIES_WITHOUT_POOL)
            if attempt > budget_left:
                break
            if pool and pool.rotates_per_page():
                pool.advance(f"state {state}")
                logger.info("Rotating exit and rebuilding the browser — a "
                            "rotation is a fresh browser, never a proxy "
                            "swapped under a live session.")
                session_box["session"].close()
                session_box["session"] = _open_session(pw, args, pool)
                _prime_session(session_box["session"], args,
                               session_box["prime_url"])
        logger.info("%s: state %s, retrying (%d/%d) in %.1fs",
                    label, state, attempt, attempts - 1, args.retry_delay)
        time.sleep(args.retry_delay)

    # `blocked` means the page ENDED refused, not that a refusal was met
    # on the way: a retry that got the content is a recovered page.
    # Reporting it as blocked turned a complete run into exit 6 /
    # stop_reason blocked with pages_failed [] — measured live on
    # 2026-09-29, pyppeteer, @nasa: one empty HTTP 200, then the
    # profile, then "partial".
    return (status, payload, state,
            blocked_seen and not page_flow.should_parse(state))


# ---------------------------------------------------------------------------
# The retry / rotate policy, shared by every fetch
# ---------------------------------------------------------------------------


def _rotate_if_per_page(session_box, pw, args, pool, why: str) -> bool:
    """Take a new exit between pages, when `--proxy-rotate per-page` asked.

    This is what that mode NAMES and, before this, not what it did:
    `pool.advance()` was reached only from a dead exit or a refusal, so a
    run whose pages all succeeded stayed on one address for its whole
    life. The flag read like a traffic-spreading control and was a
    recovery control — a setting that looks configurable and is not
    (the same defect as a `.env` value that silently does nothing).

    A rotation is a FRESH BROWSER: cookies a bot manager
    issued against exit A and replayed from exit B are a stronger signal
    than either address alone, so the session is torn down and rebuilt
    rather than having its proxy swapped underneath it.

    On this route a run IS a chain — page N's `search_id` cursor arrives
    inside page N-1's response — and whether a cursor survives a change of
    exit has not been measured here. The rebuilt session mints a fresh
    `x-ccl-str` token by re-priming, which is measured to be what a stale
    token needs.
    """
    if not pool or not pool.rotates_per_page() or len(pool) < 2:
        return False
    pool.advance(why)
    session_box["session"].close()
    session_box["session"] = _open_session(pw, args, pool)
    _prime_session(session_box["session"], args, session_box["prime_url"])
    return True

def _worker_pool(pool: Optional[ProxyPool], worker_index: int):
    """A private ProxyPool for one worker, starting at a different exit.

    Each worker gets its OWN pool object holding the same exits rotated to
    a different offset, so workers start on distinct addresses and no
    thread needs a lock — the concurrency is safe by construction rather
    than by discipline.
    """
    if not pool:
        return None
    proxies = pool.proxies
    offset = worker_index % len(proxies)
    return ProxyPool(proxies[offset:] + proxies[:offset], rotate="per-run")


# ---------------------------------------------------------------------------
# Targets: regions
# ---------------------------------------------------------------------------




def _targets(args) -> List[str]:
    """`--url` (or `--region`) to a list of region codes, refusing bad ones."""
    raw = str(args.region or args.url or "")
    out, seen = [], set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        code = normalise_region(part)
        if code in seen:
            logger.info("Region %s named twice; fetching it once.", code)
            continue
        seen.add(code)
        out.append(code)
    if not out:
        raise NotAnAdsQuery("--region named no regions")
    return out


def _window(args) -> Tuple[int, int]:
    """The start/end window, in unix seconds.

    Defaults to the last 30 days, which is what the library's own UI
    defaults to. Stated rather than left implicit because the window is
    part of the QUESTION: two runs over different windows are different
    samples, not a change.
    """
    cached = getattr(args, "_window_cache", None)
    if cached:
        return cached
    end = int(time.time())
    start = end - int(args.days) * 86400
    # Computed once per run: the page opened to mint the token and every
    # request after it then ask about the same window.
    args._window_cache = (start, end)
    return start, end


def _run_ads(session_box, pw, args, pool) -> Tuple[List[Any], Dict[str, Any]]:
    regions = _targets(args)
    start_time, end_time = _window(args)
    scraped_at = utc_now()

    rows: List[Any] = []
    seen: set = set()
    failed: List[int] = []
    blocked = False
    pages_fetched = 0
    # Adjacent cursor pages DO overlap on this endpoint: a three-page run
    # of one region returned 36 ads of which 33 were distinct, measured
    # 2026-09-22. The listing is a live feed ordered by creation time, so
    # an ad created between two requests shifts the window — the same
    # reason a sibling repo logs its dedupe drops rather than absorbing
    # them silently. Counted here so a reader can see it.
    overlap = 0
    per_region: Dict[str, int] = {}
    totals: Dict[str, Optional[int]] = {}
    empty: List[str] = []
    stopped_early: Dict[str, str] = {}
    # Pages that served less than a full page while the response's own
    # total said more remained. Each makes the run incomplete (see
    # `parser.page_is_short`); they are recorded rather than retried,
    # because the next cursor page is what the server said does not exist.
    short_pages: List[Dict[str, Any]] = []

    for index, region in enumerate(regions, start=1):
        if index > 1 and args.delay:
            time.sleep(args.delay)
        if index > 1 and pool and pool.rotates_per_page():
            try:
                _rotate_if_per_page(session_box, pw, args, pool,
                                    f"before {region}")
            except _TransportError as exc:
                # The new exit could not mint a token. The region's own
                # request still runs: a 421 mints again, and a session that
                # is gone fails that page as a transport failure.
                logger.warning("%s: no token on the new exit (%s)", region,
                               exc)

        url = search_url(region, start_time, end_time, args.ad_type)
        cursor = ""
        got_here = 0
        served_here = 0
        last_cursor_position = -1

        # Through the shared policy rather than recomputed here. The
        # library states no page count of its own — it states a TOTAL,
        # which at twelve per request is not a page count anyone should
        # divide — so `pages_available` is None and the cap is simply
        # what the caller asked for.
        planned = page_flow.pages_to_plan(int(args.pages), None)
        for page in range(1, planned + 1):
            if page > 1 and args.delay:
                time.sleep(args.delay)
            body = search_body(args.query, cursor)
            try:
                status, payload, state, was_blocked = _fetch_with_policy(
                    session_box, pw, args, pool, url, body,
                    f"{region} page {page}")
            except _CaptchaBlocked as exc:
                logger.error("%s page %d: %s", region, page, exc)
                blocked = True
                failed.append(index)
                stopped_early[region] = STATE_SHAPE_CAPTCHA
                break
            except _TransportError as exc:
                # A rotation or transport switch inside the policy starts a
                # new session and mints its token again; a failed mint
                # there is this page's transport failure. It used to escape
                # as a crash (exit 1) and take the rows gathered so far
                # with it.
                logger.error("%s page %d: %s", region, page, exc)
                failed.append(index)
                stopped_early[region] = parser.STATE_ERROR
                break
            blocked = blocked or was_blocked
            _dump(args, f"ads_{region}_p{page}", payload)

            if not page_flow.should_parse(state):
                if state == parser.STATE_NO_ADS:
                    # A real answer: the query matched nothing.
                    stopped_early[region] = "no_ads"
                    break
                if state == parser.STATE_TOKEN_REJECTED:
                    logger.error("%s page %d: HTTP 421 — the %s token was "
                                 "missing or stale. A retry mints a fresh "
                                 "one; rotating exits will not help.",
                                 region, page, TOKEN_HEADER)
                failed.append(index)
                stopped_early[region] = state
                break

            try:
                page_rows, diag = parse_search(payload, region, scraped_at,
                                               page, Advertisement)
            except PayloadError as exc:
                logger.error("%s page %d was served and did not parse: %s",
                             region, page, exc)
                failed.append(index)
                stopped_early[region] = "parse_error"
                break

            totals.setdefault(region, diag.get("total"))
            if not page_rows:
                if parser.envelope_states_rows(payload):
                    # Zero rows from a response whose own `total` or
                    # `has_more` says ads exist: the content was not
                    # obtained, so this is not an empty region.
                    logger.error("%s page %d: the response states ads exist "
                                 "(total=%s, has_more=%s) but carried none.",
                                 region, page, diag.get("total"),
                                 diag.get("has_more"))
                    failed.append(index)
                    stopped_early[region] = "parse_error"
                    break
                stopped_early[region] = "no_ads"
                break

            # On `row_key`, not `sku`: the same ad id legitimately
            # appears under several regions, and deduping across them
            # collapsed France's twelve ads to two in testing.
            served = diag.get("served")
            short = parser.page_is_short(served, served_here,
                                         diag.get("total"))
            served_here += served or 0
            if short:
                logger.warning("%s page %d served %d of the %d ads a page "
                               "holds while the response states %s exist: "
                               "the listing was cut short, so this run is "
                               "incomplete.", region, page, served,
                               parser.ADS_PER_PAGE, diag.get("total"))
                short_pages.append({"region": region, "page": page,
                                    "served": served,
                                    "total": diag.get("total"),
                                    "has_more": diag.get("has_more")})

            fresh = dedupe_by_key(page_rows, seen, key="row_key")
            overlap += len(page_rows) - len(fresh)
            pages_fetched += 1
            rows.extend(fresh)
            got_here += len(fresh)

            # The END OF LISTING is read from the site's own cursor, never
            # from `has_more` alone and never from the row count.
            # On three sites now, the response has
            # stated what it actually served, and that statement is the
            # only unambiguous signal.
            cursor = diag.get("cursor") or ""
            decoded = diag.get("cursor_decoded") or {}
            position = decoded.get("next_cursor")
            if short and not diag.get("has_more"):
                # The server ended the listing on a short page: the end of
                # what it would serve, not the end of what it counts.
                stopped_early[region] = "short_page"
                break
            if not cursor:
                stopped_early[region] = "cursor_exhausted"
                break
            if isinstance(position, int):
                if position <= last_cursor_position:
                    # The cursor stopped advancing while `has_more` still
                    # says True. That is the listing ending, and trusting
                    # `has_more` here would loop on one page forever.
                    logger.info("%s: the cursor stopped advancing at %d — "
                                "end of listing, whatever has_more says.",
                                region, position)
                    stopped_early[region] = "cursor_stalled"
                    break
                last_cursor_position = position
            if not diag.get("has_more"):
                stopped_early[region] = "has_more_false"
                break

        per_region[region] = got_here
        # `failed` holds region NUMBERS (they become `pages_failed`), so the
        # old `region not in failed` compared a string against ints and
        # listed every failed region as one that simply had no ads.
        if got_here == 0 and index not in failed:
            empty.append(region)

    if blocked:
        stop_reason = "blocked"
    elif failed:
        stop_reason = "page_failed"
    elif short_pages:
        # Not a COMPLETE reason, so the run ends partial (exit 6).
        stop_reason = "short_page"
    elif rows:
        stop_reason = "completed"
    else:
        stop_reason = "no_ads_found"

    meta = {
        "stop_reason": stop_reason,
        # A "page" on this route is one CURSOR PAGE, not one region — a
        # run of three regions at three pages each asks for nine.
        "pages_completed": pages_fetched,
        "pages_failed": failed or None,
        "blocked": blocked,
        "regions_requested": regions,
        # The QUESTION, recorded so diff_runs.py can refuse to compare two
        # runs that asked different ones: a different keyword, ad type or
        # window is a different sample, not a change on the site.
        "query": args.query or None,
        "query_type": search_body(args.query).get("query_type") or None,
        "ad_type": args.ad_type,
        "window_days": int(args.days),
        "pages_per_region_requested": int(args.pages),
        "ads_seen_twice": overlap or None,
        "regions_without_ads": empty or None,
        "ads_per_region": per_region or None,
        "why_each_region_stopped": stopped_early or None,
        "short_pages": short_pages or None,
        # "complete" and "exhaustive" are different words,
        # and here the gap is enormous — the library reports millions of
        # ads per region and serves twelve at a time. A run that says only
        # "complete" is lying by omission.
        "site_total_per_region": totals or None,
        "ads_per_page": parser.ADS_PER_PAGE,
        "window_days": int(args.days),
        "window_start": start_time,
        "window_end": end_time,
        "sample_share_pct": {
            r: page_flow.sample_share(per_region.get(r, 0), totals.get(r))
            for r in regions if totals.get(r)
        } or None,
    }
    return rows, meta


_RUNNERS = {"ads": _run_ads}


class _driver_context:
    """The driver's own lifetime, as a context manager.

    Playwright needs one (`sync_playwright()`); the other two engines do
    not, and theirs is a no-op holding the same shape. Keeping it here means
    `scrape()` and the worker loop are identical in all three files.
    """

    def __enter__(self):
        self._pw = sync_playwright()
        return self._pw.__enter__()

    def __exit__(self, *exc):
        return self._pw.__exit__(*exc)

def scrape(args) -> int:
    pool = proxy_pool_from_args(args)
    regions = _targets(args)
    prime_region = regions[0]
    if args.concurrency > 1:
        # The decision is the shared policy's, not this engine's: it
        # answers False for this route because the cursor for page 2
        # arrives inside page 1's response.
        if not page_flow.pagination_is_addressable(prime_region, args.mode):
            logger.info("--concurrency is 1 on this route: the Ad Library "
                        "paginates by a cursor the previous response hands "
                        "back, so page N is unknowable until page N-1 has "
                        "been read.")
        args.concurrency = page_flow.concurrency_for_mode(args.mode,
                                                          args.concurrency)
    limit = page_flow.concurrency_limit(args.cdp_endpoint)
    if limit and args.concurrency > limit:
        args.concurrency = limit

    prime_region = regions[0]
    window_start, window_end = _window(args)
    prime_url = library_url(prime_region, window_start, window_end)

    rows: List[Any] = []
    meta: Dict[str, Any] = {}
    with _driver_context() as pw:
        try:
            session_box = {"session": _open_session(pw, args, pool),
                           "prime_url": prime_url}
        except PWError as exc:
            # A browser that never started, or a remote one that refused
            # the connection (`profile_locked`, a 500 on the upgrade), is the
            # content not obtained (exit 5). It ended the run as an uncaught
            # exception (exit 1), printing the endpoint (2026-12-02).
            logger.error("%s", _mask_credentials(exc))
            session_box = None
            meta = {"stop_reason": "browser_start_failed",
                    "pages_completed": 0,
                    "pages_failed": list(range(1, len(regions) + 1)),
                    "regions_requested": regions}
        if session_box is not None:
            try:
                try:
                    _prime_session(session_box["session"], args, prime_url)
                except _CaptchaBlocked as exc:
                    # Blocked, not "not obtained": exit 3, with the reason
                    # already logged by the handler (no key, the budget,
                    # refused answers).
                    logger.error("%s", exc)
                    meta = {"stop_reason": "blocked", "blocked": True,
                            "pages_completed": 0,
                            "pages_failed": list(range(1, len(regions) + 1)),
                            "regions_requested": regions,
                            "why_each_region_stopped": {
                                r: STATE_SHAPE_CAPTCHA for r in regions}}
                except _TransportError as exc:
                    # No token means no page of the library can be asked for:
                    # the content was not obtained (exit 5). It used to end the
                    # run as an uncaught exception (exit 1).
                    logger.error("%s", exc)
                    meta = {"stop_reason": "token_not_minted",
                            "pages_completed": 0,
                            "pages_failed": list(range(1, len(regions) + 1)),
                            "regions_requested": regions}
                else:
                    rows, meta = _RUNNERS[args.mode](session_box, pw, args, pool)
            finally:
                session_box["session"].close()

    extra = {k: v for k, v in meta.items()
             if k not in ("stop_reason", "pages_completed", "pages_failed",
                          "blocked")}
    extra["engine"] = ENGINE_NAME
    extra["category"] = args.category
    # Paid captcha solves this run bought, and the cap they were held to.
    extra["solves_spent"] = page_flow.run_budget(args).spent
    extra["max_solves"] = page_flow.run_budget(args).limit

    # Complete and exhaustive are different words, and on
    # this route the gap is the largest in the family. The library reports
    # millions of ads per region and serves twelve at a time.
    totals = meta.get("site_total_per_region") or {}
    shares = meta.get("sample_share_pct") or {}
    for region, total in totals.items():
        got = (meta.get("ads_per_region") or {}).get(region, 0)
        share = shares.get(region)
        logger.info("%s: collected %s of the %s ads the library reports "
                    "(%s%%). A run that fetched every page it asked for is "
                    "COMPLETE; it is not exhaustive.",
                    region, f"{got:,}", f"{total:,}",
                    f"{share:.6f}" if share is not None else "?")

    overlap = meta.get("ads_seen_twice")
    if overlap:
        logger.info("%d ad(s) arrived on more than one cursor page and were "
                    "kept once. The library is a live feed ordered by when "
                    "an ad was last shown, so an ad shown between two "
                    "requests shifts the window — this is the site working, not a fault.",
                    overlap)

    stopped = meta.get("why_each_region_stopped") or {}
    if stopped:
        logger.info("why each region stopped: %s", stopped)

    return finish_run(
        rows, args.out, args.format, args.allow_empty,
        blocked=bool(meta.get("blocked")),
        stop_reason=meta.get("stop_reason", "completed"),
        pages_requested=len(regions) * int(args.pages),
        pages_completed=int(meta.get("pages_completed") or 0),
        pages_failed=meta.get("pages_failed") or None,
        start_url=prime_url, final_url=prime_url,
        mode=args.mode, source=SOURCE_DEFAULT, extra=extra)


def parse_args(argv: Optional[List[str]] = None):
    p = argparse.ArgumentParser(
        description="Scrape TikTok's EU Ad Library — advertisers, creatives "
                    "and the dates an ad ran, from the transparency "
                    "endpoint TikTok serves without an account. Since "
                    "2026-11-23 its search is behind a 3D shape captcha, "
                    "solved with a 2Captcha key (TWOCAPTCHA_KEY).")
    p.add_argument("--url", default=None,
                   help="A region code, or a comma-separated list of them. "
                        "Kept under the family's flag name; --region is the "
                        "same thing and reads better. Falls back to "
                        "TIKTOK_URL.")
    p.add_argument("--region", default=None,
                   help="One of the 33 regions the library serves: "
                        + ", ".join(parser.KNOWN_REGIONS) + ". The library "
                        "is an EU/EEA transparency obligation, so US, BR "
                        "and the rest of the world are not covered and are "
                        "refused with that reason rather than returning "
                        "nothing.")
    p.add_argument("--mode", choices=MODES, default=DEFAULT_MODE,
                   help="ads (default, and the only one).")
    p.add_argument("--query", default="",
                   help="Free-text advertiser search. Empty (the default) "
                        "returns everything in the window, newest first.")
    p.add_argument("--days", type=int, default=30,
                   help="How far back the window reaches, in days. Default "
                        "30, which is what the library's own UI defaults "
                        "to. The window is part of the QUESTION: two runs "
                        "over different windows are different samples, not "
                        "a change, so it is recorded in the sidecar.")
    p.add_argument("--ad-type", type=int, default=1,
                   help="TikTok's own `type` parameter. Measured 2026-09-22: "
                        "1, 2 and 3 all return ads and all return the same "
                        "total, so this is passed through rather than "
                        "mapped to words this repo would have to invent.")
    p.add_argument("--pages", type=int, default=3,
                   help="Cursor pages per region, %d ads each (a measured "
                        "ceiling — asking for 50 or 100 still returns %d)."
                        % (parser.ADS_PER_PAGE, parser.ADS_PER_PAGE))
    p.add_argument("--category", default=None,
                   help="Label to tag the run with in the sidecar. Defaults "
                        "to the first region.")
    p.add_argument("--locale", default="en",
                   help="Kept for the family's flag contract. The library's "
                        "API returns advertiser names as the advertiser "
                        "wrote them; this does not translate a row.")
    p.add_argument("--format", choices=("json", "csv", "both"), default="json")
    p.add_argument("--out", default="tiktok_ads", help="Output file prefix.")
    p.add_argument("--delay", type=page_flow.non_negative_float, default=0.0,
                   help="Seconds between requests.")
    p.add_argument("--retries", type=page_flow.non_negative_int, default=2,
                   help="EXTRA attempts after the first, per page (default "
                        "2). 0 fetches each page once.")
    p.add_argument("--retry-delay", type=page_flow.non_negative_float,
                   default=2.0, help="Seconds to wait before a retry.")
    p.add_argument("--concurrency", type=int, default=1,
                   help="Forced to 1. The library paginates by a cursor the "
                        "previous response hands back, so a second worker "
                        "would have no request to make.")
    p.add_argument("--proxy", default=None,
                   help="One proxy URL. Credentials go through the driver's "
                        "own fields, never onto a command line.")
    p.add_argument("--proxy-file", default=None)
    p.add_argument("--proxy-rotate", choices=ROTATE_MODES, default="per-run")
    p.add_argument("--proxy-shuffle", action="store_true")
    p.add_argument("--proxy-block-retries", type=page_flow.non_negative_int,
                   default=2)
    p.add_argument("--twocaptcha-key", default=None,
                   help="2Captcha API key. Also read from TWOCAPTCHA_KEY. "
                        "Since 2026-11-23 the library answers its search "
                        "with a 3D shape captcha; with a key it is solved "
                        "(2Captcha CoordinatesTask), without one the run "
                        "exits 3.")
    p.add_argument("--captcha-api", choices=("v1", "v2"), default="v2")
    p.add_argument("--solve-captcha", choices=("never", "when-blocked", "always"),
                   default="when-blocked",
                   help="when-blocked (default) solves the library's 3D "
                        "shape captcha when its search is answered with "
                        "one; never reports that as blocked (exit 3).")
    p.add_argument("--max-solves", type=page_flow.non_negative_int,
                   default=page_flow.DEFAULT_MAX_SOLVES,
                   help="Paid captcha solves for the whole run (default "
                        "%d). Each captcha image is one solve; a refused "
                        "answer loads a new image, which is another. 0 "
                        "solves nothing." % page_flow.DEFAULT_MAX_SOLVES)
    p.add_argument("--min-score", type=float, default=0.3)
    p.add_argument("--transport", choices=("auto", "http", "browser"),
                   default="browser",
                   help="browser (the default, and effectively the only "
                        "one). The search endpoint answers HTTP 421 without "
                        "an `x-ccl-str` header that only the page's own "
                        "JavaScript mints, so `http` is refused with that "
                        "reason rather than failing later with a 421 nobody "
                        "can interpret. This is the reverse of the sibling "
                        "repos, whose pages are server-rendered.")
    p.add_argument("--cdp-endpoint", default=None,
                   help="ws:// endpoint of the 2Captcha Scraping Browser API. "
                        "Also read from TIKTOK_CDP_ENDPOINT.")
    p.add_argument("--fingerprint", action="store_true")
    p.add_argument("--fp-country", default=None)
    p.add_argument("--fp-tags", default="Windows",
                   help="ONE OS-family tag. The API rejects a list, and "
                        "rejects 'Chrome' and 'Desktop' — measured.")
    p.add_argument("--dump-html", action="store_true",
                   help="Write the exact payloads a run received, on success "
                        "too.")
    p.add_argument("--allow-empty", action="store_true")
    headless = p.add_mutually_exclusive_group()
    headless.add_argument("--headless", dest="headless", action="store_true",
                          default=True)
    headless.add_argument("--headful", dest="headless", action="store_false")

    args = p.parse_args(argv)
    env_config.apply(args)

    if not (args.region or args.url):
        p.error("no --region given, and TIKTOK_URL is not set in the "
                "environment or .env.")
    try:
        regions = _targets(args)
    except NotAnAdsQuery as exc:
        p.error(str(exc))

    if args.transport == "http":
        p.error("--transport http cannot work here: the search endpoint "
                "answers HTTP 421 without an `x-ccl-str` header that only "
                "the page's own JavaScript can mint. Use the default.")
    if args.pages < 1:
        p.error("--pages must be at least 1.")
    if args.days < 1:
        p.error("--days must be at least 1.")
    if args.cdp_endpoint and (args.proxy or args.proxy_file):
        p.error("--cdp-endpoint already proxies; attaching --proxy stacks a "
                "second exit and creates a mismatch rather than better cover.")
    if args.category is None:
        args.category = regions[0]
    return args


if __name__ == "__main__":
    args = parse_args()
    if args.fingerprint and not args.twocaptcha_key:
        logger.error("--fingerprint needs --twocaptcha-key (the Fingerprint "
                     "API uses the same key, though it is a separate "
                     "subscription from solving).")
        sys.exit(2)
    try:
        sys.exit(scrape(args))
    except NotAnAdsQuery as exc:
        logger.error("%s", exc)
        sys.exit(2)
    except ProxyError as exc:
        logger.error("%s", exc)
        sys.exit(2)
