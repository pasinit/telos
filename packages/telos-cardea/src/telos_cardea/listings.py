"""``listings.*`` read operations: Rightmove, Zoopla, OnTheMarket and estate-agent searches.

URL building follows ``telos.domain.tools.rightmove`` / ``zoopla``; parsing is the
vendored Telos code. An unusable fetch is returned as ``status: "unavailable"``
with a reason rather than raised, so the agent sees why coverage is missing and
never mistakes it for zero inventory.
"""

import asyncio
import re
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlparse, urlunparse

from telos_cardea._cardea import Arguments, OperationContext, Output
from telos_cardea._vendor import agencies, onthemarket, rightmove, zoopla
from telos_cardea._vendor.agency_types import AGENCY_LABELS, SearchFilters
from telos_cardea._vendor.portal_locations import location_candidates
from telos_cardea.bounded import fit
from telos_cardea.config import Config, load_config
from telos_cardea.fetch import Fetcher

UNAVAILABLE_CAVEAT = "Coverage unavailable; this is not evidence of zero inventory."
AGENCY_SEARCH_TIMEOUT_S = 120.0
# Inside the descriptors' 180 s: curl, unblocker and a browser render can each take a while.
PORTAL_SEARCH_TIMEOUT_S = 150.0
# Rightmove paginates an area page by a 24-result ``&index=`` offset (index 0, 24, 48, …).
RIGHTMOVE_PAGE_SIZE = 24


def _bounded(out: Output) -> Output:
    """``out`` with trailing listings dropped until it fits Cardea's result cap, flagged when any are."""
    fitted, trimmed = fit(out, ("list", "listings"), ("list", "pages_visited"), ("list", "warnings"))
    if "listings" in trimmed:
        fitted["truncated"] = True
        fitted["caveat"] = (f"{fitted.get('caveat', '')} Only the first {len(fitted['listings'])} listings fit the result "
                            "size limit; narrow the search (price, bedrooms, area) to see the rest.").strip()
    return fitted


def _unavailable(site: str, url: str, reason: str) -> Output:
    return {"site": site, "status": "unavailable", "search_url": url, "reason": reason, "listings": [], "caveat": UNAVAILABLE_CAVEAT}


def rightmove_url(location: str, min_beds: int | None = None, max_price: int | None = None, for_sale: bool = True,
                  max_beds: int | None = None) -> str:
    base = "https://www.rightmove.co.uk/property-for-sale/" if for_sale else "https://www.rightmove.co.uk/property-to-rent/"
    area = quote(location.strip().replace(" ", "-"), safe="-")
    params = {"includeLetAgreed": "false"} if not for_sale else {}
    if min_beds is not None:
        params["minBedrooms"] = str(min_beds)
    if max_price is not None:
        params["maxPrice"] = str(max_price)
    if max_beds is not None:
        params["maxBedrooms"] = str(max_beds)
    return base + area + ".html" + ("?" + urlencode(params) if params else "")


_POSTCODE_RE = re.compile(r"^[a-z]{1,2}\d[a-z\d]?(-?\d[a-z]{2})?$")


def _location_slug(location: str) -> str:
    parts = re.findall(r"[^\W_]+", location.strip().lower())
    return "-".join(parts) or "uk"


def _zoopla_path(location: str) -> str:
    slug = _location_slug(location)
    parts = slug.split("-")
    if _POSTCODE_RE.fullmatch(slug):
        return slug
    if "london" in parts:
        area = "-".join(p for p in parts if p not in {"london", "uk", "england"})
        return f"london/{area}" if area else "london"
    return slug


def zoopla_urls(location: str, min_beds: int | None = None, max_price: int | None = None, for_sale: bool = True) -> list[str]:
    primary = _zoopla_path(location)
    paths = [primary]
    slug = _location_slug(location)
    if "/" not in primary and "-" not in slug and slug not in {"uk", "london"} and not _POSTCODE_RE.fullmatch(slug):
        paths.append(f"london/{slug}")
    params: dict[str, str | int] = {}
    if min_beds is not None:
        params["beds_min"] = min_beds
    if max_price is not None:
        params["price_max"] = max_price
    if not for_sale:
        params["price_frequency"] = "per_month"
    kind = "for-sale" if for_sale else "to-rent"
    return [f"https://www.zoopla.co.uk/{kind}/property/{p}/" + (f"?{urlencode(params)}" if params else "") for p in paths]


def onthemarket_url(location: str, min_beds: int | None = None, max_beds: int | None = None, max_price: int | None = None,
                    for_sale: bool = True) -> str:
    kind = "for-sale" if for_sale else "to-rent"
    params: dict[str, int] = {}
    if min_beds is not None:
        params["min-bedrooms"] = min_beds
    if max_beds is not None:
        params["max-bedrooms"] = max_beds
    if max_price is not None:
        params["max-price"] = max_price
    return f"https://www.onthemarket.com/{kind}/property/{_location_slug(location)}/" + (f"?{urlencode(params)}" if params else "")


def _areas(location: str) -> list[str]:
    return location_candidates(location) or [location]


def _page_number(url: str) -> int:
    try:
        return int(parse_qs(urlparse(url).query).get("page", ["1"])[0])
    except ValueError:
        return 0


def _rightmove_index(url: str) -> int:
    try:
        return int(parse_qs(urlparse(url).query).get("index", ["0"])[0])
    except ValueError:
        return 0


def _rightmove_page_url(url: str, index: int) -> str:
    """``url`` with its ``index`` query param set to ``index`` (dropped when 0), other params kept."""
    parsed = urlparse(url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "index"]
    if index:
        params.append(("index", str(index)))
    return urlunparse(parsed._replace(query=urlencode(params)))


def _results(site: str, url: str, structured: dict[str, Any] | None) -> Output | None:
    if not structured or structured.get("kind") != "search_results":
        return None
    data = structured.get("data") or {}
    listings = [r for r in data.get("results", []) if isinstance(r, dict)]
    out: Output = {"site": site, "status": "results" if listings else "no_matches", "search_url": url, "listings": listings,
                   "caveat": "Search cards are not confirmation of current availability; verify on detail pages."}
    if isinstance(data.get("total"), int):
        out["total"] = data["total"]
    if isinstance(data.get("truncated"), bool):
        out["truncated"] = data["truncated"]
    return _bounded(out)


async def rightmove_search(arguments: Arguments, context: OperationContext, *, config: Config | None = None,
                           fetcher: Fetcher | None = None) -> Output:
    """Entry point ``listings.rightmove_search``: follows Rightmove's ``&index=`` pagination up to max_pages."""
    fetcher = fetcher or Fetcher(config or load_config())
    # Default 2 (not 1): the agent reliably omits max_pages for Rightmove, and Cardea validates
    # arguments against the descriptor without injecting its JSON-Schema default, so this fallback
    # is the effective default on the Cardea path. Page 2 terminates immediately if short/empty.
    max_pages = int(arguments.get("max_pages", 2))
    # "Marylebone W1" has no area page; "Marylebone" and "W1" do.
    urls = [rightmove_url(area, arguments.get("min_beds"), arguments.get("max_price"), arguments.get("for_sale", True),
                          arguments.get("max_beds")) for area in _areas(arguments["location"])]
    reason = "no recognised search results"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PORTAL_SEARCH_TIMEOUT_S
    for url in urls:
        try:
            html = await asyncio.wait_for(fetcher.fetch_html(url), timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            reason = f"timed out after {int(PORTAL_SEARCH_TIMEOUT_S)}s"
            break
        except Exception as error:
            reason = f"fetch failed ({error})"
            continue
        structured = rightmove.enrich(url, html)
        if structured and structured.get("kind") == "search_results":
            return await _rightmove_pages(fetcher, url, structured, max_pages, deadline)
        reason = "no recognised search results"
    return _unavailable("rightmove", urls[0], reason)


async def _rightmove_pages(fetcher: Fetcher, base_url: str, structured: dict[str, Any], max_pages: int,
                           deadline: float) -> Output:
    """Accumulate Rightmove listings across ``&index=`` pages, deduping by id and reporting the backlog."""
    loop = asyncio.get_running_loop()
    listings: dict[str, dict[str, Any]] = {}
    visited: list[str] = []
    warnings: list[str] = []
    total: int | None = None
    page_truncated = False
    pending: str | None = base_url
    stop_reason = "last_page"
    while pending is not None:
        if len(visited) >= max_pages:
            stop_reason = "max_pages"
            break
        page_url = pending
        if page_url == base_url:
            data = structured.get("data") or {}
        else:
            try:
                html = await asyncio.wait_for(fetcher.fetch_html(page_url), timeout=max(0.0, deadline - loop.time()))
                page = rightmove.enrich(page_url, html)
            except TimeoutError:
                warnings.append(f"Failed to read {page_url} (timed out after {int(PORTAL_SEARCH_TIMEOUT_S)}s); "
                                "retained earlier results")
                stop_reason = "page_failed"
                break
            except Exception as error:
                warnings.append(f"Failed to read {page_url} (fetch failed ({error})); retained earlier results")
                stop_reason = "page_failed"
                break
            if not page or page.get("kind") != "search_results":
                warnings.append(f"Failed to read {page_url} (no recognised search results); retained earlier results")
                stop_reason = "page_failed"
                break
            data = page.get("data") or {}
        visited.append(page_url)
        if total is None and isinstance(data.get("total"), int):
            total = data["total"]
        if data.get("truncated") is True:
            page_truncated = True
        page_results = [r for r in data.get("results", []) if isinstance(r, dict) and r.get("id") is not None]
        for card in page_results:
            listings.setdefault(str(card["id"]), card)
        # A short (or empty) page is the last one; a full page implies another ``&index=`` page exists.
        if len(page_results) < RIGHTMOVE_PAGE_SIZE or (total is not None and len(listings) >= total):
            pending = None
        else:
            pending = _rightmove_page_url(base_url, _rightmove_index(page_url) + RIGHTMOVE_PAGE_SIZE)
    out: Output = {"site": "rightmove", "search_url": base_url, "listings": list(listings.values()),
                   "pages_visited": visited, "pending_urls": [pending] if pending is not None else [],
                   "warnings": warnings, "stop_reason": stop_reason,
                   "status": "partial" if warnings else ("results" if listings else "no_matches"),
                   "caveat": "Search cards are not confirmation of current availability; verify on detail pages."}
    if total is not None:
        out["total"] = total
        out["truncated"] = page_truncated or len(listings) < total or pending is not None
    elif page_truncated or pending is not None:
        out["truncated"] = True
    return _bounded(out)


async def zoopla_search(arguments: Arguments, context: OperationContext, *, config: Config | None = None,
                        fetcher: Fetcher | None = None) -> Output:
    """Entry point ``listings.zoopla_search``."""
    fetcher = fetcher or Fetcher(config or load_config())
    urls = zoopla_urls(arguments["location"], arguments.get("min_beds"), arguments.get("max_price"), arguments.get("for_sale", True))
    reason = "unrecognised search response"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PORTAL_SEARCH_TIMEOUT_S
    for url in urls:
        try:
            html = await asyncio.wait_for(fetcher.fetch_html(url), timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            reason = f"timed out after {int(PORTAL_SEARCH_TIMEOUT_S)}s"
            break
        except Exception as error:
            reason = f"fetch failed ({error})"
            continue
        found = _results("zoopla", url, zoopla.enrich(url, html))
        if found is not None:
            return found
    return _unavailable("zoopla", urls[-1], reason)


async def onthemarket_search(arguments: Arguments, context: OperationContext, *, config: Config | None = None,
                             fetcher: Fetcher | None = None) -> Output:
    """Entry point ``listings.onthemarket_search``: server HTML, following only observed pagination links."""
    fetcher = fetcher or Fetcher(config or load_config())
    # Tried in order until one area page is recognised ("Marylebone W1" is a 404; "W1" is not).
    candidates = [onthemarket_url(area, arguments.get("min_beds"), arguments.get("max_beds"), arguments.get("max_price"),
                                  arguments.get("for_sale", True)) for area in _areas(arguments["location"])]
    url = candidates.pop(0)
    max_pages = int(arguments.get("max_pages", 1))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PORTAL_SEARCH_TIMEOUT_S
    listings: dict[str, dict[str, Any]] = {}
    visited: list[str] = []
    warnings: list[str] = []
    total: int | None = None
    pending: str | None = url
    stop_reason = "no_observed_next_link"
    while pending is not None:
        if len(visited) >= max_pages:
            stop_reason = "max_pages"
            break
        page_url = pending
        structured: dict[str, Any] | None = None
        try:
            html = await asyncio.wait_for(fetcher.fetch_html(page_url), timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            failure = f"timed out after {int(PORTAL_SEARCH_TIMEOUT_S)}s"
        except Exception as error:
            failure = f"fetch failed ({error})"
        else:
            structured = onthemarket.enrich(page_url, html)
            failure = "no recognised search results"
        if not structured or structured.get("kind") != "search_results":
            if not visited and candidates and loop.time() < deadline:
                url = pending = candidates.pop(0)
                continue
            if not visited:
                return _unavailable("onthemarket", url, failure)
            warnings.append(f"Failed to read {page_url} ({failure}); retained earlier results")
            stop_reason = "page_failed"
            break
        data = structured["data"]
        visited.append(page_url)
        if total is None and isinstance(data.get("total"), int):
            total = data["total"]
        for card in data.get("results", []):
            if isinstance(card, dict):
                listings.setdefault(str(card.get("id")), card)
        current = _page_number(page_url)
        pending = next((link for link in data.get("pagination", []) if _page_number(link) == current + 1 and link not in visited), None)
    out: Output = {"site": "onthemarket", "search_url": url, "listings": list(listings.values()), "pages_visited": visited,
                   "pending_urls": [pending] if pending is not None else [], "warnings": warnings, "stop_reason": stop_reason,
                   "status": "partial" if warnings else ("results" if listings else "no_matches"),
                   "caveat": "Search cards and recency labels do not confirm current availability; verify on detail pages."}
    if total is not None:
        out["total"] = total
        out["truncated"] = len(listings) < total
    return _bounded(out)


async def agency_search(arguments: Arguments, context: OperationContext, *, config: Config | None = None,
                        fetcher: Fetcher | None = None) -> Output:
    """Entry point ``listings.agency_search``."""
    config = config or load_config()
    fetcher = fetcher or Fetcher(config)
    agency = str(arguments["agency"]).strip().lower()
    location = str(arguments["location"])
    impl = agencies.REGISTRY[agency]  # the input schema enumerates the agencies
    for_sale = bool(arguments.get("for_sale", False))
    filters = SearchFilters(max_price=arguments.get("max_price"), min_beds=arguments.get("min_beds"),
                            max_beds=arguments.get("max_beds"), postcode_districts=tuple(arguments.get("postcode_districts", ())))
    base: Output = {"site": agency, "agency": AGENCY_LABELS[agency], "search_url": impl.search_url(location, for_sale)}
    try:
        report = await asyncio.wait_for(
            impl.search_report(location, for_sale, filters, max_pages=int(arguments.get("max_pages", 5)),
                               fetch_html=fetcher.fetch_html, fetch_json=fetcher.fetch_json,
                               # Used only by agencies whose cards JavaScript fills in (js_search):
                               # browser, else rendering unblocker, else unavailable.
                               fetch_html_js=fetcher.fetch_html_js),
            timeout=AGENCY_SEARCH_TIMEOUT_S,
        )
    except TimeoutError:
        return {**base, "status": "unavailable", "reason": f"timed out after {int(AGENCY_SEARCH_TIMEOUT_S)}s",
                "listings": [], "caveat": UNAVAILABLE_CAVEAT}
    except Exception as error:  # AgencySearchUnavailable, fetch failures, parser errors
        reason = str(error) or type(error).__name__
        if error.__cause__ is not None and str(error.__cause__):
            reason += f": {error.__cause__}"
        return {**base, "status": "unavailable", "reason": reason, "listings": [], "caveat": UNAVAILABLE_CAVEAT}
    hits = [hit.to_dict() for hit in report.hits]
    status = "partial" if report.warnings or report.pending_urls else ("results" if hits else "no_matches")
    return _bounded({**base, "status": status, "listings": hits, "pages_visited": report.pages_visited,
                     "pending_urls": report.pending_urls, "warnings": report.warnings, "stop_reason": report.stop_reason,
                     "caveat": "Not an exhaustive inventory check. Verify location, criteria and availability on detail pages."})
