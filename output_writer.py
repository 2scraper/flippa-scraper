"""
output_writer.py
-----------------
Shared row model + JSON/CSV writers + the run-status/exit-code mapping used by
every engine in this repo.

Family core. The only per-site parts are the `source` constant
and the site-specific columns at the END of `Product` — the family prefix
(source, scraped_at, url, sku, title, price, currency, original_price,
discount_pct, category, price_source) keeps its names and its order so one
consumer can read every repo in the family.

Three family columns are deliberately ABSENT, each with the measurement that
justifies removing it rather than shipping a column that is null on every row
of every run:

  brand         Flippa sells businesses, not branded goods. 0 of 25 rows on
                the 2026-08-27 capture and 0 of 25 on each 2026-09-19 capture
                carry anything brand-shaped.
  rating        A listing card shows no rating (none on the 2026-10-14 cards;
                before the site's 2026-09-29 rebuild, 1 of 25 rows carried an
                App Store rating for an iOS listing, not a rating OF the
                listing).
  in_stock      Not a concept here; `status` and `sale_method` carry what the
                marketplace actually says about availability.
"""

import csv
import json
import os
import re
import tempfile
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import Callable, Iterable, List, Optional, Set, Tuple

SOURCE = "flippa.com"


@dataclass
class Product:
    # --- family prefix: same names, same order, across the whole family ----
    source: str = SOURCE
    scraped_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    url: str = ""
    sku: Optional[str] = None          # Flippa's numeric listing id
    title: Optional[str] = None        # the card's heading: "SaaS | Health and Beauty"
    price: Optional[float] = None
    # No guessed default: a row whose currency could not be established says
    # so (None) rather than silently claiming USD.
    currency: Optional[str] = None
    original_price: Optional[float] = None
    discount_pct: Optional[float] = None
    category: Optional[str] = None     # the --category label for this run
    # Where the row came from. Since Flippa's 2026-09-29 rebuild every row is
    #   "dom"       — read off the listing card in the served HTML.
    # Runs from before that read the listing JSON the site embedded then, and
    # carry "state" or "state+dom" ("state" cross-checked against the card);
    # diff_runs.py reports a price difference that comes with a different
    # price_source as source_changed rather than as a price change.
    price_source: Optional[str] = None
    # Which page of the listing this row came from, and its 1-based position
    # within that page. `position` restarts at 1 on every page, so the pair is
    # what is unique — see smoke_test.py, which asserts exactly that.
    page: Optional[int] = None
    position: Optional[int] = None

    # --- site-specific, at the end -----------------------------------------
    description: Optional[str] = None      # the seller's own one-line summary
    asset_type: Optional[str] = None       # "SaaS", "Ecommerce", "Domain", ...
    industry: Optional[str] = None         # "Health and Beauty", "Business", ...
    # Not on the card since 2026-09-29; null on every row read since.
    monetization: Optional[str] = None
    # Net profit per month, may be negative. Both monthly figures are printed
    # ABBREVIATED on the card ("USD $51.7K"), so they carry three significant
    # figures, not the exact amount.
    monthly_profit: Optional[float] = None
    monthly_revenue: Optional[float] = None
    profit_multiple: Optional[float] = None   # as the site prints it: "4.1x"
    revenue_multiple: Optional[float] = None  # not on the card since 2026-09-29
    age_text: Optional[str] = None         # as Flippa writes it: "3 years"
    country: Optional[str] = None          # as Flippa writes it: "MI, United States"
    # status, sale_method, sponsored, editors_choice, confidential,
    # verified_listing and image_url are not on the card since 2026-09-29 and
    # are null on every row read since. Kept so a consumer's schema does not
    # change; removing them is a separate decision.
    status: Optional[str] = None
    sale_method: Optional[str] = None
    bid_count: Optional[int] = None        # "21 bids" on an auction card; else null
    broker_name: Optional[str] = None      # the broker named on the card, if any
    managed_by_flippa: Optional[bool] = None  # "Brokered by Flippa"
    sponsored: Optional[bool] = None
    editors_choice: Optional[bool] = None
    confidential: Optional[bool] = None
    verified_listing: Optional[bool] = None
    image_url: Optional[str] = None


def dedupe_by_sku(products: List[Product], seen: Set[str]) -> List[Product]:
    """Drop products whose sku already appeared earlier in this same run.

    `seen` is mutated in place, so callers thread the same set across pages —
    a repeating page then re-parses without duplicating its rows into the
    final output. A product with no sku is always kept: there is nothing to
    key a duplicate check on, and dropping it would be a silent data loss
    rather than a duplicate removal.
    """
    fresh = []
    for p in products:
        if p.sku is None or p.sku not in seen:
            if p.sku is not None:
                seen.add(p.sku)
            fresh.append(p)
    return fresh


def _current_umask() -> int:
    """The process umask. os.umask can only be read by setting it, so it is
    set and immediately restored."""
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _atomic_write(path: str, write: Callable) -> None:
    """Write `path` through a temporary file in the same directory, then rename.

    Writing straight to the final path means a crash, a full disk or a second
    run against the same --out leaves a HALF-written file behind, and no
    consumer can tell a truncated JSON from a short run. os.replace is atomic
    within a filesystem, so a reader sees either the previous complete file or
    the new complete one and never a mixture of the two.

    The file's MODE is the one a plain open() would have given it: mkstemp
    creates its temporary at 0600, and os.replace keeps that, so without the
    chmod every output and sidecar came out readable by its owner only. A new
    file gets 0o666 minus the umask; an existing file keeps the mode it had,
    so a file someone made group-readable stays that way. Never a flat 0644,
    which would narrow 0664 under umask 002.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o666 & ~_current_umask()
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-",
                               suffix=f"-{os.path.basename(path)}")
    try:
        # newline="" for the csv writer's sake; json does not care.
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            write(f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# A leading one of these makes a spreadsheet treat the cell as a formula
# rather than as text. \t, \r and \n are here because spreadsheet apps strip
# leading whitespace of that kind and then read what follows.
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_safe(value):
    """Neutralise a spreadsheet formula in a scraped string.

    Every text column in a row here is written by whoever listed the business:
    a title of `=HYPERLINK("http://...","Click")` is an active formula the
    moment the CSV is opened in Excel, Sheets or LibreOffice, and the CSV is
    exactly what this project tells people to open there.

    Only `str` values are touched. The numeric columns keep their type and
    their sign — monthly_profit is legitimately negative, and prefixing a
    number would corrupt the column to fix an injection that a number cannot
    carry in the first place.
    """
    if isinstance(value, str) and value[:1] in _FORMULA_LEAD:
        return "'" + value
    return value


@dataclass
class MergeStats:
    """What merging the pages of one run had to drop, and from where."""
    rows_before_dedupe: int = 0
    duplicate_skus_across_pages: int = 0
    duplicate_pages: List[int] = field(default_factory=list)


def merge_pages(pages: Iterable[Tuple[int, List[Product]]]
                ) -> Tuple[List[Product], MergeStats]:
    """Merge per-page rows in PAGE order, dropping SKUs seen on an earlier page.

    Shared by every engine so the merge cannot drift between them, and it
    returns what it dropped rather than only the survivors.

    The counts are the point. Offset pagination over a catalogue that is being
    edited underneath the run behaves in two opposite ways, and only one of
    them is visible here:

      an insertion ahead of the cursor shifts the window down, so one listing
      arrives twice. Nothing is lost. It shows up as a duplicate, and it is
      RECORDED rather than treated as a failure — failing on it would turn
      every insertion into a false partial;

      a deletion ahead of the cursor shifts the window up, so one listing is
      stepped over and never fetched. It produces NO duplicate at all, which
      is why a duplicate count can never be the detector for it. What catches
      that one is Flippa's own total_results, compared between the run's first
      and last page (see finish_run's `catalog_mutated`).
    """
    merged: List[Product] = []
    seen: Set[str] = set()
    stats = MergeStats()
    for page_num, products in sorted(pages, key=lambda item: item[0]):
        stats.rows_before_dedupe += len(products)
        fresh = dedupe_by_sku(products, seen)
        dropped = len(products) - len(fresh)
        if dropped:
            stats.duplicate_skus_across_pages += dropped
            stats.duplicate_pages.append(page_num)
        merged.extend(fresh)
    return merged, stats


def write_json(products: List[Product], path: str) -> None:
    _atomic_write(path, lambda f: json.dump(
        [asdict(p) for p in products], f, ensure_ascii=False, indent=2))


def write_csv(products: List[Product], path: str) -> int:
    """Write the CSV; return how many cells csv_safe() had to escape.

    The count goes into the run's sidecar as `csv_cells_escaped`, so that the
    CSV and the JSON (which carries the site's bytes unchanged) differing is
    declared rather than discovered.
    """
    # An empty result still gets the header row. A zero-byte file makes a
    # consumer fail on read (no columns to parse) instead of reading a valid
    # table with zero rows.
    if not products:
        _atomic_write(path, lambda f: csv.DictWriter(
            f, fieldnames=list(asdict(Product()).keys())).writeheader())
        return 0
    fieldnames = list(asdict(products[0]).keys())
    escaped = 0

    def _write(f):
        nonlocal escaped
        escaped = 0
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for p in products:
            row = {}
            for k, v in asdict(p).items():
                safe = csv_safe(v)
                if safe is not v:
                    escaped += 1
                row[k] = safe
            writer.writerow(row)

    _atomic_write(path, _write)
    return escaped


# Exit code used when a run completes but produced nothing. Distinct from 1
# (crash) so a caller can tell "ran, found nothing" from "blew up".
EXIT_NO_PRODUCTS = 4

# Exit code for a run that holds nothing because the CONTENT WAS NEVER
# OBTAINED: a remote API error, a navigation timeout, a dead proxy, or a page
# full of listings this parser could not read. Distinct from 4, which claims
# the listing itself is empty — a claim nothing in such a run supports.
EXIT_CONTENT_NOT_OBTAINED = 5
EXIT_API_ERROR = EXIT_CONTENT_NOT_OBTAINED

# Exit code for a run blocked by a bot-check/challenge page before parsing
# even started — distinct from EXIT_NO_PRODUCTS so a caller can tell "the
# search genuinely matched nothing" from "something stood between us and the
# content". See page_flow.classify.
EXIT_BLOCKED = 3

# What each engine raises once the browser behind it is gone, measured
# 2026-11-27 by killing a local Chromium under each driver. Over CDP,
# Playwright still reported page.is_closed() False and browser.is_connected()
# True afterwards, so the exception is the only reliable sign. A page that is
# merely navigating raises something else ("page is navigating", "Execution
# context was destroyed") and stays a quiet retry.
_BROWSER_GONE_TYPES = ("TargetClosedError", "InvalidSessionIdException",
                       "BrowserClosed")
_BROWSER_GONE_RE = re.compile(
    r"Target page, context or browser has been closed"        # Playwright
    r"|Session closed\. Most likely the page has been closed"  # pyppeteer
    r"|Protocol error [\w.]+: Target closed"                   # pyppeteer, call in flight
    r"|invalid session id")                                    # Selenium


class BrowserClosed(RuntimeError):
    """The browser went away mid-run, told by something other than the
    exception text (pyppeteer: its CDP connection dropped)."""


def browser_gone(exc: BaseException) -> bool:
    """True when `exc` means the browser itself is gone, not a busy page.

    A closed browser is a transport failure: the page in hand is recorded as
    failed, and the rows of the pages before it are kept (exit 6) — or, with
    none yet, the run is exit 5. Before this, the driver's exception escaped
    the page loop as a crash (exit 1) and threw those rows away.
    """
    return (type(exc).__name__ in _BROWSER_GONE_TYPES
            or bool(_BROWSER_GONE_RE.search(str(exc))))


def failure_stop_reason(outcome) -> str:
    """Why this page yielded no data, as a `stop_reason`.

    One mapping for every engine: the ternary this replaces was copied into
    four files, and a reason added in one of them stayed missing from the
    other three.
    """
    if getattr(outcome, "lost", False):
        return "worker_lost_page"
    if getattr(outcome, "parse_failed", False):
        # Two different failures reach here and a reader needs to tell them
        # apart: a page that never painted is an infrastructure problem, a
        # page full of listings this code could not read is a schema problem.
        # Neither is the end of the listing, which is what both used to look
        # like.
        # Imported here rather than at module level: page_flow reaches
        # product_parser, which imports Product from this module, and a
        # top-level import would close that loop.
        import page_flow
        state = getattr(outcome, "state", None)
        painted = state is not None and state.state != page_flow.UNPAINTED
        return "content_unparsed" if painted else "page_never_painted"
    if getattr(outcome, "browser_closed", False):
        return "browser_closed"
    if getattr(outcome, "load_failed", False):
        return "page_load_timeout"
    state = getattr(outcome, "state", None)
    return f"blocked_{(state.vendor if state else None) or 'unknown'}"


# Exit code for a run that gathered SOME listings and then stopped early — a
# page-load timeout, or a challenge, on page 3 of 10. The output file is still
# written (throwing away two good pages would be worse), but it is not a
# complete picture, and a consumer that cannot tell the difference will read
# the pages that were never fetched as listings that were delisted.
EXIT_PARTIAL = 6


def write_run_meta(out_prefix: str, meta: dict) -> str:
    """Write a run-metadata sidecar next to the output, return its path.

    Deliberately a separate `<out>.meta.json` rather than columns on every
    row: this describes the RUN, not the listing, and repeating it across 25
    identical rows would both bloat the output and change the schema every
    consumer already parses.

    diff_runs.py reads it to refuse a comparison between runs that are not
    both complete — the failure mode it exists to prevent is a partial run's
    un-fetched pages being reported as delisted listings.
    """
    path = f"{out_prefix}.meta.json"
    _atomic_write(path, lambda f: json.dump(meta, f, ensure_ascii=False, indent=2))
    print(f"[+] Wrote run metadata -> {path} (status={meta.get('status')})")
    return path


def run_meta(status: str, stop_reason: str, pages_requested: int,
             pages_completed: int, start_url: str, final_url: str,
             products: int, pages_failed: Optional[List[int]] = None,
             total_results: Optional[int] = None,
             addressable: Optional[bool] = None,
             coverage: Optional[str] = None,
             pages_missing: Optional[List[int]] = None,
             rows_before_dedupe: Optional[int] = None,
             duplicate_skus_across_pages: Optional[int] = None,
             duplicate_pages: Optional[List[int]] = None,
             total_results_first: Optional[int] = None,
             total_results_last: Optional[int] = None,
             catalog_mutated: Optional[bool] = None,
             currencies_by_page: Optional[dict] = None,
             currency_mixed: Optional[bool] = None,
             route: Optional[str] = None) -> dict:
    """Build the metadata dict for a finished run.

    `status` is the field a consumer branches on:
      complete — every requested page was fetched, or the listing genuinely
                 ran out (nothing more existed to get)
      partial  — rows were gathered, then the run stopped early
      failed   — nothing was gathered at all

    `pages_failed` lists the pages that did not yield data, BY NUMBER: a count
    stops being a description once pages can be fetched independently and page
    3 can fail while 4 and 5 succeed.

    `total_results` is Flippa's own match count for the query, which makes
    "did we get everything?" checkable rather than a guess — note the site
    caps it at 10000 and prints "10,000+" above that.

    `addressable` records whether pages 2..N could be addressed by URL at all
    (see product_parser.page_url): False means the run had to chain, and that
    --concurrency was refused for this listing.

    `coverage` is the OTHER half of `status`, and the two answer different
    questions. `status` says whether the run got what it was asked for;
    `coverage` says what it was asked for:

      exhaustive — the run reached the end of the listing. Nothing exists
                   beyond what is in this file.
      window     — the run fetched the --pages it was given and stopped
                   there. Listings beyond that window exist and were never
                   looked at, so a listing absent from this file may simply
                   be on page N+1.
      null       — the run did not finish, so neither applies.

    Conflating the two is what let a three-page run of a 27-page listing be
    diffed as if it were the whole catalogue, reporting every listing that
    moved to page 4 as delisted. diff_runs.py branches on `coverage`.

    `pages_missing` lists pages that were requested, were not refused, and
    never came back at all — a worker that died mid-page used to leave no
    trace anywhere in this file.

    `rows_before_dedupe` / `duplicate_skus_across_pages` / `duplicate_pages`
    record what the merge dropped, and `catalog_mutated` says whether
    Flippa's own total_results changed between this run's first and last
    page. Together they are how a reader judges whether the catalogue was
    being edited underneath the run — see merge_pages for why the duplicate
    count alone cannot answer that.

    `currencies_by_page` maps each page to the currency its rows carried, and
    `currency_mixed` is true when two pages disagree. Flippa's localised
    paths convert prices, and the site does not serve the requested locale
    consistently: on 2026-11-02 a /fr/ run came back EUR on page 1 and USD on
    pages 2-3, and on 2026-11-09 the same URL was USD on every page.

    `route` is how the pages were fetched: direct, proxy, proxy_pool, cdp
    (a remote browser such as the 2Captcha Scraping Browser API) or
    scraper_api. Without it a finished file cannot say which path produced it.
    """
    return {
        "source": SOURCE,
        "status": status,
        "stop_reason": stop_reason,
        "pages_requested": pages_requested,
        "pages_completed": pages_completed,
        "pages_failed": pages_failed or [],
        "products": products,
        "total_results": total_results,
        "addressable": addressable,
        "coverage": coverage,
        "pages_missing": pages_missing or [],
        "rows_before_dedupe": rows_before_dedupe,
        "duplicate_skus_across_pages": duplicate_skus_across_pages,
        "duplicate_pages": duplicate_pages or [],
        "total_results_first": total_results_first,
        "total_results_last": total_results_last,
        "catalog_mutated": catalog_mutated,
        "currencies_by_page": currencies_by_page or {},
        "currency_mixed": currency_mixed,
        "route": route,
        "start_url": start_url,
        "final_url": final_url,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }


def page_currencies(products: List[Product]) -> dict:
    """{page: the currency most of that page's priced rows carry}.

    The majority, not "any": a single row without a price has no currency
    and must not make a page look mixed. Pages with no priced row are left
    out.
    """
    counts: dict = {}
    for p in products:
        cur = getattr(p, "currency", None)
        page = getattr(p, "page", None)
        if cur and page is not None:
            counts.setdefault(page, {}).setdefault(cur, 0)
            counts[page][cur] += 1
    return {page: max(c, key=c.get) for page, c in counts.items()}


def save(products: List[Product], out_prefix: str, fmt: str,
         allow_empty: bool = False, stats: Optional[dict] = None) -> int:
    """Write JSON/CSV and return a process exit code.

    On zero products, nothing is written at all unless `allow_empty`. A
    page-load timeout that writes `[]` and exits 0 is read by a consuming
    pipeline as a successful run with no listings — and if the file already
    held a good result, that result is now gone: the failure destroyed the
    last known good data.

    `allow_empty=True` is for the legitimate case: a filter that genuinely
    matches nothing (Flippa says so explicitly — its own totalResults is 0),
    where an empty file is the answer.
    """
    if not products and not allow_empty:
        print(f"[!] 0 listings — refusing to write {out_prefix}.json/.csv, so an "
              f"earlier good result isn't overwritten with an empty one. "
              f"Pass --allow-empty if an empty result is the expected answer.")
        return EXIT_NO_PRODUCTS

    if fmt in ("json", "both"):
        write_json(products, f"{out_prefix}.json")
        print(f"[+] Saved {len(products)} listings -> {out_prefix}.json")
    if fmt in ("csv", "both"):
        escaped = write_csv(products, f"{out_prefix}.csv")
        if stats is not None:
            stats["csv_cells_escaped"] = escaped
        print(f"[+] Saved {len(products)} listings -> {out_prefix}.csv")
    return 0 if products else EXIT_NO_PRODUCTS


# Stop reasons that mean the run saw everything there was to see. Anything
# else ended the page loop early, so the result is only a partial view.
#
# "no_new_listings" and "listing_exhausted" are both properties of the DATA —
# a page that added nothing new, and Flippa's own empty results array past the
# end of the listing. There is deliberately no selector-based entry: this site
# publishes no next-page link at all (see product_parser.page_url()).
COMPLETE_STOP_REASONS = ("completed", "listing_exhausted", "no_new_listings",
                         "no_results")

# Of those, the ones that mean the run reached the END OF THE LISTING rather
# than the end of the pages it was asked for. The distinction is what
# `coverage` publishes, and what diff_runs.py needs: "complete" answers "did
# the run get what it went for", which is NOT the same question as "does this
# file hold the whole listing".
EXHAUSTIVE_STOP_REASONS = ("listing_exhausted", "no_new_listings", "no_results")

# Stop reasons under which a run that holds NO rows may honestly say "the
# listing is empty" (exit 4). Every other reason, including one added later
# and not listed anywhere, means the content was never obtained (exit 5): an
# allowlist of the reasons that prove emptiness, rather than a list of the
# failures, so a new failure cannot fall through to "empty".
EMPTY_STOP_REASONS = ("no_results", "listing_exhausted", "no_new_listings",
                      "completed")


def finish_run(products: List[Product], out_prefix: str, fmt: str,
               allow_empty: bool, *, blocked: bool, stop_reason: str,
               pages_requested: int, pages_completed: int,
               start_url: str, final_url: str,
               pages_failed: Optional[List[int]] = None,
               total_results: Optional[int] = None,
               addressable: Optional[bool] = None,
               pages_missing: Optional[List[int]] = None,
               merge_stats: Optional[MergeStats] = None,
               total_results_first: Optional[int] = None,
               total_results_last: Optional[int] = None,
               route: Optional[str] = None) -> int:
    """Write output + the run-metadata sidecar; return the exit code.

    Shared by all engines so the status/exit-code mapping cannot drift between
    them.

    The metadata sidecar is written ONLY when the output file was written.
    Otherwise a failed run would leave a "status": "failed" sidecar next to
    the previous run's still-intact good output (which `save` deliberately
    does not overwrite) — the two files would contradict each other.

    A run is complete only if its stop reason says so AND every requested page
    is accounted for. The second half is not redundant: `stop_reason` only
    ever knows about pages the engine noticed losing, and the whole shape of
    the bug this guards against is a page disappearing with nobody noticing.
    The page count is checked here, once, for every engine — an engine that
    forgets to report a gap still cannot publish a complete-looking run.
    """
    missing = sorted(pages_missing or [])
    # "completed" means the page loop ran to the end of --pages without a
    # reason to stop early, so fewer completed pages than requested is a
    # contradiction: some page went missing without being counted as failed.
    unaccounted = stop_reason == "completed" and pages_completed < pages_requested
    if missing or unaccounted:
        print(f"[!] {pages_completed} of {pages_requested} requested page(s) came "
              f"back and nothing in the run explains the rest"
              + (f" — pages {', '.join(str(n) for n in missing)} were never "
                 f"reported at all" if missing else "")
              + ". Reporting a PARTIAL run.")
        if stop_reason in COMPLETE_STOP_REASONS:
            stop_reason = "pages_missing"

    complete = (stop_reason in COMPLETE_STOP_REASONS
                and not missing and not unaccounted)
    coverage = ("exhaustive" if stop_reason in EXHAUSTIVE_STOP_REASONS else
                "window" if stop_reason == "completed" else None)
    catalog_mutated = (None if total_results_first is None or total_results_last is None
                       else total_results_first != total_results_last)
    if catalog_mutated:
        print(f"[!] Flippa's own match count moved from {total_results_first} to "
              f"{total_results_last} while this run was collecting: the catalogue "
              f"was edited underneath it, so a listing may have been stepped over "
              f"between two pages. Recorded as catalog_mutated in the metadata.")
    currencies_by_page = page_currencies(products)
    distinct = {c for c in currencies_by_page.values() if c}
    currency_mixed = (len(distinct) > 1) if currencies_by_page else None
    if currency_mixed:
        print("[!] WARNING: pages of this run carry different currencies ("
              + ", ".join(f"page {n}: {c}" for n, c in sorted(currencies_by_page.items()))
              + "). Flippa served a different locale on some pages, so prices "
              "in this file are not comparable with each other. Recorded as "
              "currency_mixed in the metadata.")
    save_stats: dict = {}
    rc = save(products, out_prefix, fmt, allow_empty=allow_empty, stats=save_stats)
    wrote_output = bool(products) or allow_empty

    if wrote_output:
        status = "complete" if (products and complete) else (
            "partial" if products else "failed")
        if not products and allow_empty and complete:
            # An explicitly empty result that the site itself reported as
            # empty is a complete answer, not a failure.
            status = "complete"
        meta = run_meta(
            status=status, stop_reason=stop_reason,
            pages_requested=pages_requested, pages_completed=pages_completed,
            pages_failed=pages_failed, total_results=total_results,
            addressable=addressable, coverage=coverage, pages_missing=missing,
            rows_before_dedupe=(merge_stats.rows_before_dedupe
                                if merge_stats else None),
            duplicate_skus_across_pages=(merge_stats.duplicate_skus_across_pages
                                         if merge_stats else None),
            duplicate_pages=(merge_stats.duplicate_pages if merge_stats else None),
            total_results_first=total_results_first,
            total_results_last=total_results_last,
            catalog_mutated=catalog_mutated,
            currencies_by_page={str(n): c for n, c in currencies_by_page.items()},
            currency_mixed=currency_mixed, route=route,
            start_url=start_url, final_url=final_url, products=len(products))
        # Housekeeping goes UNDER the run's own fields: a name collision must
        # never let a write statistic overwrite something the run reported.
        write_run_meta(out_prefix, {
            "csv_cells_escaped": save_stats.get("csv_cells_escaped"), **meta})

    if not products:
        # Nothing gathered at all: a challenge outranks everything, because
        # it says something stood between the run and the content. After
        # that, only a reason that PROVES the listing empty may say so.
        if blocked:
            return EXIT_BLOCKED
        if stop_reason in EMPTY_STOP_REASONS:
            return rc
        print(f"[!] 0 listings, and the run never obtained the content "
              f"({stop_reason}) — exit {EXIT_CONTENT_NOT_OBTAINED}, not "
              f"{EXIT_NO_PRODUCTS}: nothing here says the listing is empty.")
        return EXIT_CONTENT_NOT_OBTAINED
    if not complete:
        print(f"[!] Partial run: stopped after {pages_completed} of "
              f"{pages_requested} page(s) ({stop_reason}). The output holds "
              f"what was gathered, but it is NOT a complete view — see "
              f"{out_prefix}.meta.json.")
        return EXIT_PARTIAL
    return rc
