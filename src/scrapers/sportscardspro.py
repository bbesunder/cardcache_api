from __future__ import annotations

import re
import sys
import time
try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    cffi_requests = None
    import requests
    HAS_CURL_CFFI = False
from typing import Optional
from bs4 import BeautifulSoup
from urllib.parse import urljoin

from src.scrapers.base import BaseCardScraper
from src.normalizer import (
    clean_card_number,
    build_search_query,
    extract_core_series_name,
    verify_listing_title,
    is_graded
)


# Valid SportsCardsPro /brand/{sport}-cards/{brand} slugs per sport category
SPORT_BRANDS = {
    "baseball": {
        "bowman", "donruss", "finest", "fleer", "leaf", "other-cards",
        "panini", "score", "stadium-club", "topps", "upper-deck"
    },
    "football": {
        "bowman", "donruss", "finest", "fleer", "leaf", "other-cards",
        "panini", "sage", "score", "skybox", "stadium-club", "topps",
        "ultra", "upper-deck"
    },
    "basketball": {
        "bowman", "donruss", "finest", "fleer", "hoops", "other-cards",
        "panini", "skybox", "stadium-club", "topps", "ultra", "upper-deck"
    },
    "hockey": {"other-cards", "topps", "upper-deck"},
    "soccer": {"other-cards", "panini", "topps"},
}

ALL_SPORTS = ("baseball", "football", "basketball", "hockey", "soccer")

SPORT_KEYWORD_HINTS = {
    "hockey": (
        "hockey", "nhl", "sp authentic", "young guns", "upper deck update",
        "o-pee-chee", "opc", "artifacts", "tim hortons", "parkhurst",
        "synergy", "allure", "trilogy", "the cup", "ice", "mvp"
    ),
    "baseball": (
        "baseball", "mlb", "allen & ginter", "allen and ginter", "bowman",
        "heritage", "gypsy queen", "stadium club", "archives", "opening day",
        "pro debut", "tribute", "museum collection", "masterpieces",
        "topps series", "topps update", "topps chrome", "finest", "topps"
    ),
    "football": (
        "football", "nfl", "contenders", "score", "sage", "press pass",
        "gridiron", "phoenix", "mosaic", "absolute", "playoff",
        "national treasures", "triple threads", "donruss"
    ),
    "basketball": (
        "basketball", "nba", "hoops", "skybox", "revolution", "court kings",
        "noir", "ultra", "fleer", "prizm", "optic", "select"
    ),
    "soccer": (
        "soccer", "fifa", "uefa", "premier league", "world cup",
        "champions league", "merlin", "match attax", "bundesliga", "la liga"
    ),
}

BRAND_SLUG_ALIASES = {
    "topps": "topps",
    "bowman": "bowman",
    "upper deck": "upper-deck",
    "panini": "panini",
    "donruss": "donruss",
    "fleer": "fleer",
    "score": "score",
    "leaf": "leaf",
    "finest": "finest",
    "stadium club": "stadium-club",
    "hoops": "hoops",
    "nba hoops": "hoops",
    "skybox": "skybox",
    "ultra": "ultra",
    "sage": "sage",
    "o-pee-chee": "upper-deck",
    "opc": "upper-deck",
    "sp": "upper-deck",
}


class SportsCardsProScraper(BaseCardScraper):
    """
    Scraper for SportsCardsPro (PriceCharting's dedicated trading cards marketplace).
    Collects live condition-based valuations (Ungraded, Grade 9, PSA 10)
    and detailed recent completed transaction history without requiring API keys.

    Resilience strategy:
    - Uses /search-products when available, with a Cloudflare challenge circuit breaker.
    - When /search-products returns HTTP 403 (Cloudflare Managed Challenge), seamlessly
      resolves cards via unchallenged /game/, /brand/, and /console/ routes with
      in-memory caching for brand set indexes and product HTML.
    """

    BASE_URL = "https://www.sportscardspro.com"
    SEARCH_ENDPOINT = f"{BASE_URL}/search-products"

    SEARCH_BLOCK_COOLDOWN_SECONDS = 900      # 15 min cooldown after a Cloudflare 403 on /search-products
    BRAND_CACHE_TTL_SECONDS = 86400          # 24h cache for /brand/{sport}-cards/{brand} set lists
    PAGE_CACHE_TTL_SECONDS = 600             # 10 min cache for fetched /game/... HTML
    PAGE_CACHE_MAX_ENTRIES = 64

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def __init__(self, timeout: int = 15):
        self.timeout = timeout
        if HAS_CURL_CFFI:
            self.session = cffi_requests.Session(impersonate="chrome")
        else:
            self.session = requests.Session()
            self.session.headers.update(self.DEFAULT_HEADERS)

        self._search_blocked_until: float = 0.0
        self._brand_sets_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}
        self._page_html_cache: dict[str, tuple[float, str]] = {}

    @property
    def source_name(self) -> str:
        return "sportscardspro"

    @staticmethod
    def _parse_price(text: Optional[str]) -> Optional[float]:
        """Parses a price string like '$5,850.00' or '$91.00' into a float."""
        if not text:
            return None
        match = re.search(r'\$?([\d,]+\.?\d*)', text)
        if match:
            clean = match.group(1).replace(',', '')
            try:
                return float(clean)
            except ValueError:
                return None
        return None

    @staticmethod
    def _slugify(text: str, keep_amp: bool = False) -> str:
        """Converts text to a SportsCardsPro URL slug."""
        s = text.lower().strip()
        # Remove apostrophes and periods inside initials/suffixes (e.g., "A.J." -> "aj", "Jr." -> "jr")
        s = s.replace("'", "").replace("\u2019", "").replace(".", "")
        if keep_amp:
            s = re.sub(r'\s*&\s*', '-&-', s)
            s = re.sub(r'[^a-z0-9&-]+', '-', s)
        else:
            s = re.sub(r'[^a-z0-9-]+', '-', s)
        s = re.sub(r'-{2,}', '-', s).strip('-')
        return s

    @staticmethod
    def _extract_start_year(metadata: dict) -> Optional[str]:
        """
        Extracts the 4-digit start year for SportsCardsPro slugs
        (e.g. '2019-20' -> '2019', '2026' -> '2026').
        """
        for candidate in (metadata.get("series_year"), metadata.get("series_name")):
            if not candidate:
                continue
            m = re.search(r'\b((?:19|20)\d{2})\b', str(candidate))
            if m:
                return m.group(1)
        return None

    @staticmethod
    def _infer_sport_order(metadata: dict) -> list[str]:
        """Returns an ordered list of SportsCardsPro sport categories to check."""
        raw_sport = (metadata.get("sport") or "").strip().lower()
        for sp in ALL_SPORTS:
            if raw_sport and (raw_sport == sp or sp in raw_sport):
                return [sp]

        combined = " ".join(
            str(metadata.get(k) or "")
            for k in ("series_name", "manufacturer_name", "parallel_name")
        ).lower()

        scores = {sp: 0 for sp in ALL_SPORTS}
        for sp, hints in SPORT_KEYWORD_HINTS.items():
            for h in hints:
                if h in combined:
                    # Multi-word hints are stronger signals than single-word hints
                    scores[sp] += 3 if " " in h else 1

        ranked = sorted(ALL_SPORTS, key=lambda sp: scores[sp], reverse=True)
        return ranked

    @staticmethod
    def _resolve_brand_slugs(metadata: dict, sport: str) -> list[str]:
        """Resolves candidate SportsCardsPro /brand/{sport}-cards/{brand} slugs."""
        valid = SPORT_BRANDS.get(sport, {"other-cards"})
        candidates: list[str] = []

        mfg = (metadata.get("manufacturer_name") or "").strip().lower()
        series = (metadata.get("series_name") or "").strip().lower()

        if mfg in BRAND_SLUG_ALIASES and BRAND_SLUG_ALIASES[mfg] in valid:
            candidates.append(BRAND_SLUG_ALIASES[mfg])

        for alias, slug in BRAND_SLUG_ALIASES.items():
            if slug in valid and slug not in candidates:
                if (mfg and alias in mfg) or (series and re.search(rf'\b{re.escape(alias)}\b', series)):
                    candidates.append(slug)

        if "other-cards" in valid and "other-cards" not in candidates:
            candidates.append("other-cards")

        return candidates

    def _build_card_slug_candidates(
        self,
        player_name: str,
        clean_num: str,
        parallel_name: Optional[str] = None
    ) -> list[str]:
        """Generates candidate card URL slugs (e.g. 'igor-shesterkin-528', 'johnny-mize-rip-174')."""
        num_slug = self._slugify(clean_num)
        player_variants = [self._slugify(player_name)]

        # Also handle spaced initials like 'A.J. Hawk' -> 'a-j-hawk' in addition to 'aj-hawk'
        if "." in player_name:
            spaced = re.sub(r'\.', ' ', player_name)
            alt_p = self._slugify(spaced)
            if alt_p and alt_p not in player_variants:
                player_variants.append(alt_p)

        # Handle multi-player slashes
        if "/" in player_name:
            parts = [self._slugify(p) for p in player_name.split("/") if p.strip()]
            if parts:
                joined = "-".join(parts)
                if joined not in player_variants:
                    player_variants.append(joined)

        slugs: list[str] = []
        par_slug = self._slugify(parallel_name) if parallel_name else ""

        for pv in player_variants:
            if not pv:
                continue
            if par_slug:
                s_par = f"{pv}-{par_slug}-{num_slug}" if num_slug else f"{pv}-{par_slug}"
                if s_par not in slugs:
                    slugs.append(s_par)
            s_base = f"{pv}-{num_slug}" if num_slug else pv
            if s_base not in slugs:
                slugs.append(s_base)

        return slugs

    def _build_direct_set_slugs(self, metadata: dict) -> list[str]:
        """
        Builds candidate SportsCardsPro set suffixes (without '{sport}-cards-')
        directly from series_name, manufacturer_name, and year.
        """
        series = (metadata.get("series_name") or "").strip()
        mfg = (metadata.get("manufacturer_name") or "").strip()
        start_year = self._extract_start_year(metadata)

        if not series:
            return []

        # Normalize split season prefix like '2019-20 SP Authentic...' -> '2019 SP Authentic...'
        normalized = re.sub(r'^((?:19|20)\d{2})-\d{2,4}\b', r'\1', series).strip()

        raw_variants = [normalized]
        # Singularize trailing plural 'Cards' -> 'Card' (e.g. 'Rip Cards' -> 'Rip Card')
        singular = re.sub(r'(?i)\bcards\b', 'Card', normalized)
        if singular != normalized:
            raw_variants.append(singular)

        # Core series name without parallel/insert modifiers
        core = extract_core_series_name(normalized)
        if core and core.lower() != normalized.lower():
            raw_variants.append(core)

        # Ensure year prefix and manufacturer if missing
        expanded: list[str] = []
        for rv in raw_variants:
            if rv not in expanded:
                expanded.append(rv)
            if start_year and not rv.startswith(start_year):
                with_yr = f"{start_year} {rv}"
                if with_yr not in expanded:
                    expanded.append(with_yr)
            if mfg and mfg.lower() not in rv.lower():
                if start_year and rv.startswith(start_year):
                    rest = rv[len(start_year):].strip()
                    with_mfg = f"{start_year} {mfg} {rest}"
                else:
                    with_mfg = f"{start_year + ' ' if start_year else ''}{mfg} {rv}".strip()
                if with_mfg not in expanded:
                    expanded.append(with_mfg)

        slugs: list[str] = []
        for text in expanded:
            s_amp = self._slugify(text, keep_amp=True)
            if s_amp and s_amp not in slugs:
                slugs.append(s_amp)
            if "&" in text:
                s_and = self._slugify(text.replace("&", "and"), keep_amp=False)
                if s_and and s_and not in slugs:
                    slugs.append(s_and)
                s_noamp = self._slugify(text.replace("&", " "), keep_amp=False)
                if s_noamp and s_noamp not in slugs:
                    slugs.append(s_noamp)

        return slugs

    def _cache_page_html(self, url: str, html: str) -> None:
        now = time.time()
        if len(self._page_html_cache) >= self.PAGE_CACHE_MAX_ENTRIES:
            # Evict oldest entry
            oldest_key = min(self._page_html_cache, key=lambda k: self._page_html_cache[k][0])
            self._page_html_cache.pop(oldest_key, None)
        self._page_html_cache[url] = (now, html)

    def _get_cached_page_html(self, url: str) -> Optional[str]:
        entry = self._page_html_cache.get(url)
        if not entry:
            return None
        ts, html = entry
        if time.time() - ts > self.PAGE_CACHE_TTL_SECONDS:
            self._page_html_cache.pop(url, None)
            return None
        return html

    def _fetch_brand_sets(self, sport: str, brand_slug: str) -> list[str]:
        """Fetches and caches all set slugs from /brand/{sport}-cards/{brand_slug}."""
        key = (sport, brand_slug)
        cached = self._brand_sets_cache.get(key)
        now = time.time()
        if cached and (now - cached[0]) < self.BRAND_CACHE_TTL_SECONDS:
            return cached[1]

        url = f"{self.BASE_URL}/brand/{sport}-cards/{brand_slug}"
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception as e:
            print(f"[SportsCardsPro] Brand index error for '{url}': {e}", file=sys.stderr)
            return []

        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        set_slugs: list[str] = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            m = re.match(r'^/(?:set|console)/(.+)$', href)
            if m:
                slug = m.group(1).strip("/")
                if slug and slug not in seen:
                    seen.add(slug)
                    set_slugs.append(slug)

        self._brand_sets_cache[key] = (now, set_slugs)
        return set_slugs

    @staticmethod
    def _tokenize_for_set_match(text: str) -> set[str]:
        cleaned = re.sub(r'[^a-z0-9]+', ' ', text.lower())
        tokens = set()
        for w in cleaned.split():
            if len(w) <= 1 or w in {"the", "and", "cards", "card"}:
                continue
            # Light singularization so 'autographs' == 'autograph', 'relics' == 'relic'
            if len(w) >= 4 and w.endswith("s"):
                w = w[:-1]
            tokens.add(w)
        return tokens

    def _rank_brand_sets(self, set_slugs: list[str], metadata: dict, sport: str) -> list[str]:
        """Ranks set slugs from a brand index against the target year and series name."""
        start_year = self._extract_start_year(metadata)
        series_name = (metadata.get("series_name") or "").strip()
        core_series = extract_core_series_name(series_name)
        prefix = f"{sport}-cards-"

        target_tokens = self._tokenize_for_set_match(series_name)
        core_tokens = self._tokenize_for_set_match(core_series)
        if start_year:
            target_tokens.discard(start_year)
            core_tokens.discard(start_year)

        scored: list[tuple[float, str]] = []
        for slug in set_slugs:
            body = slug[len(prefix):] if slug.startswith(prefix) else slug
            if start_year and not body.startswith(f"{start_year}-"):
                continue

            slug_tokens = self._tokenize_for_set_match(body)
            if start_year:
                slug_tokens.discard(start_year)

            if not slug_tokens or not target_tokens:
                continue

            overlap = len(target_tokens & slug_tokens)
            if overlap == 0:
                continue

            # Jaccard-like score favoring exact set match over unrelated subsets
            precision = overlap / len(slug_tokens)
            recall = overlap / len(target_tokens)
            f1 = (2 * precision * recall) / (precision + recall) if (precision + recall) else 0.0

            # Bonus if core base-set tokens match closely
            core_overlap = len(core_tokens & slug_tokens) if core_tokens else 0
            core_bonus = 0.25 if (core_tokens and core_overlap == len(core_tokens) and len(slug_tokens) <= len(core_tokens) + 1) else 0.0

            # Penalty for double-rip when target is single-rip
            penalty = 0.0
            if "double" in slug_tokens and "double" not in target_tokens:
                penalty += 0.5

            score = f1 + core_bonus - penalty
            if score >= 0.45:
                scored.append((score, slug))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [slug for _, slug in scored[:3]]

    @staticmethod
    def _catalog_attr_flag(flag: Optional[bool]) -> Optional[bool]:
        """
        For catalog page discovery:
        - False strictly excludes auto/relic catalog entries.
        - True returns None so a base card's product page can still be opened and
          its individual historical sales filtered by the explicit flag.
        """
        return False if flag is False else None

    def _parse_product_page_valuation(
        self,
        soup: BeautifulSoup,
        product_url: str,
        metadata: dict,
        player_name: str,
        clean_num: str
    ) -> Optional[dict]:
        """
        Parses a direct SportsCardsPro product detail page (/game/...) when an exact
        single-card match is fetched directly or via redirect.
        """
        h1 = soup.find("h1", {"id": "product_name"})
        price_table = soup.find("table", {"id": "price_data"})
        if not h1 or not price_table:
            return None

        set_link = h1.find("a")
        set_name = set_link.get_text(strip=True) if set_link else ""
        card_title = " ".join(
            t.strip() for t in h1.find_all(string=True, recursive=False) if t.strip()
        )
        if not card_title:
            card_title = h1.get_text(" ", strip=True)

        if not verify_listing_title(
            f"{card_title} {set_name}",
            player_name=player_name,
            card_number=clean_num,
            series_name=metadata.get("series_name"),
            manufacturer_name=metadata.get("manufacturer_name"),
            parallel_name=metadata.get("parallel_name"),
            relaxed=True,
            series_year=metadata.get("series_year"),
            autograph=self._catalog_attr_flag(metadata.get("autograph")),
            relic=self._catalog_attr_flag(metadata.get("relic"))
        ):
            return None

        def _extract_td_price(td_id: str) -> Optional[float]:
            td = price_table.find("td", {"id": td_id})
            if not td:
                return None
            price_span = td.find("span", class_="price")
            text = price_span.get_text(strip=True) if price_span else td.get_text(strip=True)
            return self._parse_price(text)

        clean_url = product_url.split("?")[0] if product_url else ""
        return {
            "card_title": card_title,
            "set_name": set_name,
            "ungraded_price": _extract_td_price("used_price"),
            "grade9_price": _extract_td_price("graded_price"),
            "psa10_price": _extract_td_price("manual_only_price"),
            "url": clean_url,
            "source": self.source_name
        }

    def _try_direct_game_url(
        self,
        full_set_slug: str,
        card_slug: str,
        metadata: dict,
        player_name: str,
        clean_num: str
    ) -> Optional[dict]:
        """
        Probes /game/{full_set_slug}/{card_slug} with allow_redirects=False so a
        miss returns 302 instantaneously without triggering Cloudflare on /search-products.
        """
        url = f"{self.BASE_URL}/game/{full_set_slug}/{card_slug}"
        try:
            resp = self.session.get(url, allow_redirects=False, timeout=self.timeout)
        except Exception:
            return None

        if resp.status_code != 200:
            return None

        html = resp.text
        soup = BeautifulSoup(html, "html.parser")
        val = self._parse_product_page_valuation(
            soup=soup,
            product_url=url,
            metadata=metadata,
            player_name=player_name,
            clean_num=clean_num
        )
        if val:
            self._cache_page_html(val["url"], html)
        return val

    def _search_console_set_page(
        self,
        full_set_slug: str,
        metadata: dict,
        player_name: str,
        clean_num: str
    ) -> list[dict]:
        """Scans /console/{full_set_slug} games_table for matching cards."""
        url = f"{self.BASE_URL}/console/{full_set_slug}"
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except Exception:
            return []

        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        table = soup.find("table", {"id": "games_table"})
        if not table:
            return []

        h1 = soup.find("h1")
        set_name = h1.get_text(" ", strip=True) if h1 else full_set_slug

        results = []
        seen_urls = set()
        for row in table.find_all("tr")[1:]:
            title_td = row.find("td", class_="title")
            if not title_td:
                continue
            link = title_td.find("a")
            if not link:
                continue

            card_title = link.get_text(strip=True)
            href = link.get("href", "")
            product_url = urljoin(self.BASE_URL, href) if href else ""
            if not product_url or product_url in seen_urls:
                continue

            if not verify_listing_title(
                f"{card_title} {set_name}",
                player_name=player_name,
                card_number=clean_num,
                series_name=metadata.get("series_name"),
                manufacturer_name=metadata.get("manufacturer_name"),
                parallel_name=metadata.get("parallel_name"),
                relaxed=True,
                series_year=metadata.get("series_year"),
                autograph=self._catalog_attr_flag(metadata.get("autograph")),
                relic=self._catalog_attr_flag(metadata.get("relic"))
            ):
                continue

            ungraded_td = row.find("td", class_="used_price")
            grade9_td = row.find("td", class_="cib_price")
            psa10_td = row.find("td", class_="new_price")

            seen_urls.add(product_url)
            results.append({
                "card_title": card_title,
                "set_name": set_name,
                "ungraded_price": self._parse_price(ungraded_td.get_text(strip=True)) if ungraded_td else None,
                "grade9_price": self._parse_price(grade9_td.get_text(strip=True)) if grade9_td else None,
                "psa10_price": self._parse_price(psa10_td.get_text(strip=True)) if psa10_td else None,
                "url": product_url,
                "source": self.source_name
            })

        return results

    def _search_via_direct_catalog(
        self,
        metadata: dict,
        player_name: str,
        clean_num: str
    ) -> list[dict]:
        """
        Resolves card valuations without touching /search-products by probing:
        1. Direct /game/{sport}-cards-{set-slug}/{card-slug} URLs
        2. Cached /brand/{sport}-cards/{brand} set catalog -> /game/ -> /console/
        """
        sports = self._infer_sport_order(metadata)
        card_slugs = self._build_card_slug_candidates(
            player_name=player_name,
            clean_num=clean_num,
            parallel_name=metadata.get("parallel_name")
        )
        direct_set_slugs = self._build_direct_set_slugs(metadata)

        if not card_slugs:
            return []

        # Phase 1: Fast direct /game/ probe on the top inferred sport(s)
        probed_set_slugs: set[str] = set()
        for sport in sports[:2]:
            for s_slug in direct_set_slugs[:3]:
                full_set_slug = f"{sport}-cards-{s_slug}"
                probed_set_slugs.add(full_set_slug)
                for c_slug in card_slugs[:2]:
                    hit = self._try_direct_game_url(
                        full_set_slug=full_set_slug,
                        card_slug=c_slug,
                        metadata=metadata,
                        player_name=player_name,
                        clean_num=clean_num
                    )
                    if hit:
                        return [hit]

        # Phase 2: Brand set catalog resolution (cached 24h per sport/brand)
        for sport in sports[:3]:
            brand_slugs = self._resolve_brand_slugs(metadata, sport)
            for brand_slug in brand_slugs[:2]:
                all_sets = self._fetch_brand_sets(sport, brand_slug)
                if not all_sets:
                    continue
                matched_sets = self._rank_brand_sets(all_sets, metadata, sport)
                if not matched_sets:
                    continue

                # 2a. Try direct /game/ URLs on the ranked set slugs
                for full_set_slug in matched_sets:
                    if full_set_slug in probed_set_slugs:
                        continue
                    probed_set_slugs.add(full_set_slug)
                    for c_slug in card_slugs[:2]:
                        hit = self._try_direct_game_url(
                            full_set_slug=full_set_slug,
                            card_slug=c_slug,
                            metadata=metadata,
                            player_name=player_name,
                            clean_num=clean_num
                        )
                        if hit:
                            return [hit]

                # 2b. Scan /console/{set_slug} table for non-standard card slugs or parallels
                console_hits = self._search_console_set_page(
                    full_set_slug=matched_sets[0],
                    metadata=metadata,
                    player_name=player_name,
                    clean_num=clean_num
                )
                if console_hits:
                    return console_hits

        return []

    def _search_via_endpoint(
        self,
        metadata: dict,
        player_name: str,
        clean_num: str
    ) -> list[dict]:
        """Legacy /search-products HTML search with Cloudflare 403 circuit breaker."""
        if time.time() < self._search_blocked_until:
            return []

        queries = [
            build_search_query(metadata, player_name, clean_num, tier=2, include_ripped=False, include_attributes=False),
            build_search_query(metadata, player_name, clean_num, tier=3, include_ripped=False, include_attributes=False),
            f"{player_name} {clean_num}"
        ]

        seen_urls = set()
        results = []

        for query in queries:
            if not query:
                continue

            params = {"type": "prices", "q": query}
            try:
                resp = self.session.get(self.SEARCH_ENDPOINT, params=params, timeout=self.timeout)
            except Exception as e:
                print(f"[SportsCardsPro] Search request error for '{query}': {e}", file=sys.stderr)
                continue

            if resp.status_code == 403 or resp.headers.get("cf-mitigated") == "challenge":
                self._search_blocked_until = time.time() + self.SEARCH_BLOCK_COOLDOWN_SECONDS
                print("[SportsCardsPro] /search-products Cloudflare challenge detected; switching to direct catalog resolver.", file=sys.stderr)
                return []

            if resp.status_code != 200:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            table = soup.find("table", {"id": "games_table"})
            if not table:
                direct_match = self._parse_product_page_valuation(
                    soup=soup,
                    product_url=str(getattr(resp, "url", "")),
                    metadata=metadata,
                    player_name=player_name,
                    clean_num=clean_num
                )
                if direct_match and direct_match["url"] not in seen_urls:
                    seen_urls.add(direct_match["url"])
                    self._cache_page_html(direct_match["url"], resp.text)
                    results.append(direct_match)
                    break
                continue

            rows = table.find_all("tr")[1:]  # Skip header
            for row in rows:
                title_td = row.find("td", class_="title")
                if not title_td:
                    continue

                links = title_td.find_all("a")
                card_title = links[0].get_text(strip=True) if links else title_td.get_text(strip=True)
                set_name = links[1].get_text(strip=True) if len(links) >= 2 else ""

                if links and links[0].get("href"):
                    product_url = urljoin(self.BASE_URL, links[0]["href"])
                else:
                    product_url = ""

                if product_url in seen_urls:
                    continue

                if not verify_listing_title(
                    f"{card_title} {set_name}",
                    player_name=player_name,
                    card_number=clean_num,
                    series_name=metadata.get("series_name"),
                    manufacturer_name=metadata.get("manufacturer_name"),
                    parallel_name=metadata.get("parallel_name"),
                    relaxed=True,
                    series_year=metadata.get("series_year"),
                    autograph=self._catalog_attr_flag(metadata.get("autograph")),
                    relic=self._catalog_attr_flag(metadata.get("relic"))
                ):
                    continue

                ungraded_td = row.find("td", class_="used_price")
                grade9_td = row.find("td", class_="cib_price")
                psa10_td = row.find("td", class_="new_price")

                seen_urls.add(product_url)
                results.append({
                    "card_title": card_title,
                    "set_name": set_name,
                    "ungraded_price": self._parse_price(ungraded_td.get_text(strip=True)) if ungraded_td else None,
                    "grade9_price": self._parse_price(grade9_td.get_text(strip=True)) if grade9_td else None,
                    "psa10_price": self._parse_price(psa10_td.get_text(strip=True)) if psa10_td else None,
                    "url": product_url,
                    "source": self.source_name
                })

            if results:
                break

        return results

    def search_card_valuation(
        self,
        metadata: dict,
        player_name: str,
        card_number: str
    ) -> list[dict]:
        """
        Searches SportsCardsPro for card valuation benchmarks.
        Tries direct catalog resolution first (fast and bypasses Cloudflare challenge on
        /search-products), falling back to /search-products if needed and unblocked.
        """
        clean_num = clean_card_number(card_number)

        results = self._search_via_direct_catalog(metadata, player_name, clean_num)
        if results:
            return results

        return self._search_via_endpoint(metadata, player_name, clean_num)

    def fetch_recent_sales(
        self,
        metadata: dict,
        player_name: str,
        card_number: str,
        limit: int = 25,
        valuations: Optional[list] = None
    ) -> list[dict]:
        """
        Fetches individual completed sale transactions for the card.
        Uses cached HTML if the product page was just fetched during valuation lookup.
        """
        if valuations is None:
            valuations = self.search_card_valuation(metadata, player_name, card_number)
        if not valuations:
            return []

        target_card = valuations[0]
        product_url = target_card.get("url")
        if not product_url:
            return []

        html = self._get_cached_page_html(product_url)
        if html is None:
            try:
                resp = self.session.get(product_url, timeout=self.timeout)
            except Exception as e:
                print(f"[SportsCardsPro] Error fetching product page: {e}", file=sys.stderr)
                return []

            if resp.status_code != 200:
                return []
            html = resp.text
            self._cache_page_html(product_url, html)

        soup = BeautifulSoup(html, "html.parser")
        tables = soup.find_all("table", class_="hoverable-rows")

        sales = []
        for table in tables:
            for row in table.find_all("tr"):
                title_td = row.find("td", class_="title")
                date_td = row.find("td", class_="date")
                price_td = row.find("td", class_="numeric")

                if not title_td or not price_td:
                    continue

                raw_title = title_td.get_text(strip=True).replace("[eBay]", "").strip()
                date_str = date_td.get_text(strip=True) if date_td else ""
                price_val = self._parse_price(price_td.get_text(strip=True))

                if not verify_listing_title(
                    raw_title,
                    player_name=player_name,
                    card_number=card_number,
                    series_name=metadata.get("series_name"),
                    manufacturer_name=metadata.get("manufacturer_name"),
                    parallel_name=metadata.get("parallel_name"),
                    relaxed=True,
                    ripped=metadata.get("ripped"),
                    series_year=metadata.get("series_year"),
                    autograph=metadata.get("autograph"),
                    relic=metadata.get("relic")
                ):
                    continue

                if price_val is not None and price_val > 0:
                    item_graded = is_graded(raw_title)
                    sales.append({
                        "title": raw_title,
                        "date": date_str,
                        "price": price_val,
                        "shipping": 0.0,
                        "total_price": price_val,
                        "graded": item_graded,
                        "url": product_url,
                        "source": f"{self.source_name}_sales"
                    })

                if len(sales) >= limit:
                    break
            if len(sales) >= limit:
                break

        return sales
