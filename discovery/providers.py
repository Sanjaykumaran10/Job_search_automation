"""Search-provider adapters with a shared, credential-safe HTTP boundary.

Each invocation makes at most one API request. No retries, automatic fallback,
live result-page fetching, or paid feature escalation are performed by this module.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

if TYPE_CHECKING:
    from .engine import Profile, SearchQuery

MAX_RESPONSE_BYTES = 5_000_000
# Exact hostnames also make the intent of provider-native filters clear.
DOMAINS = {
    "greenhouse": ("job-boards.greenhouse.io", "boards.greenhouse.io"),
    "lever": ("jobs.lever.co", "jobs.eu.lever.co"),
    "ashby": ("jobs.ashbyhq.com",),
    "web": (),
}
TIME_RANGES = {"pd": "day", "pw": "week", "pm": "month", "py": "year"}
# Tavily's API takes English country names rather than ISO country codes.
# Other countries still use the role/location query, without the optional boost.
TAVILY_COUNTRIES = {
    "IN": "india", "US": "united states", "GB": "united kingdom",
    "CA": "canada", "AU": "australia", "SG": "singapore",
}


class SearchFailure(Exception):
    """Sanitized failure suitable for a discovery report."""
    def __init__(self, message: str, *, halt: bool = False):
        super().__init__(message)
        self.halt = halt


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _job_query(query: SearchQuery) -> str:
    # Native provider domain filters replace Brave's site: operators.
    return f"{query.role} {query.location} job openings careers"


class JsonSearchProvider:
    NAME: str
    KEY_ENV: str
    ENDPOINT: str

    def __init__(self, api_key: str, profile: Profile, *, opener=None):
        if not api_key.strip() or any(c in api_key for c in "\r\n"):
            raise ValueError(f"{self.KEY_ENV} must be set")
        self.api_key = api_key.strip()
        self.profile = profile
        self.opener = opener or build_opener(_NoRedirect())

    def _fetch(self, request: Request) -> dict:
        try:
            with self.opener.open(request, timeout=20) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise SearchFailure(f"{self.NAME} response exceeded size limit")
            doc = json.loads(data)
        except HTTPError as exc:
            # Quota/payment/auth errors (including Tavily 432/433) and other
            # client-side errors should stop the run instead of wasting requests.
            raise SearchFailure(f"{self.NAME} search API HTTP {exc.code}",
                                halt=300 <= exc.code < 500) from None
        except (URLError, TimeoutError, OSError):
            raise SearchFailure(f"{self.NAME} search API network or timeout error") from None
        except (ValueError, UnicodeError):
            raise SearchFailure(f"{self.NAME} search API returned invalid JSON") from None
        if not isinstance(doc, dict) or doc.get("error") or doc.get("detail"):
            raise SearchFailure(f"{self.NAME} search API returned an unexpected payload")
        return doc

    def _post(self, params: dict, headers: dict) -> dict:
        request = Request(self.ENDPOINT, data=json.dumps(params).encode("utf-8"),
                          headers={"Accept": "application/json", "Content-Type": "application/json",
                                   **headers}, method="POST")
        return self._fetch(request)

    def _results(self, doc: dict) -> list[dict]:
        results = doc.get("results")
        if not isinstance(results, list):
            raise SearchFailure(f"{self.NAME} search API returned an invalid results payload")
        return [x for x in results if isinstance(x, dict)]


class BraveSearch(JsonSearchProvider):
    NAME = "brave"
    KEY_ENV = "BRAVE_SEARCH_API_KEY"
    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    @staticmethod
    def parameters(profile: Profile, query: SearchQuery) -> dict:
        params = {"q": query.text, "count": profile.result_count,
                  "country": profile.country, "search_lang": profile.search_lang}
        if profile.freshness:
            params["freshness"] = profile.freshness
        return params

    def __call__(self, query: SearchQuery) -> list[dict]:
        request = Request(self.ENDPOINT + "?" + urlencode(self.parameters(self.profile, query)),
                          headers={"Accept": "application/json", "X-Subscription-Token": self.api_key})
        doc = self._fetch(request)
        web = doc.get("web")
        if web is None:
            return []  # Brave can omit web results when no web matches are returned.
        if not isinstance(web, dict) or not isinstance(web.get("results"), list):
            raise SearchFailure("brave search API returned an invalid web.results payload")
        return [x for x in web["results"] if isinstance(x, dict)]


class TavilySearch(JsonSearchProvider):
    NAME = "tavily"
    KEY_ENV = "TAVILY_API_KEY"
    ENDPOINT = "https://api.tavily.com/search"

    def __init__(self, api_key: str, profile: Profile, *, opener=None):
        super().__init__(api_key, profile, opener=opener)
        self.reported_credits = 0
        self.reported_usage_responses = 0

    @staticmethod
    def parameters(profile: Profile, query: SearchQuery) -> dict:
        params = {
            "query": _job_query(query), "search_depth": "basic",
            "topic": "general", "max_results": profile.result_count,
            "auto_parameters": False, "include_answer": False,
            "include_raw_content": False, "include_images": False,
            "include_usage": True, "language": profile.search_lang,
        }
        if DOMAINS[query.scope]:
            params["include_domains"] = list(DOMAINS[query.scope])
            params["include_domains_mode"] = "restrict"
        if profile.freshness and not (profile.balanced_web and query.scope == "web"):
            params["time_range"] = TIME_RANGES[profile.freshness]
        if profile.country in TAVILY_COUNTRIES:
            params["country"] = TAVILY_COUNTRIES[profile.country]
        return params

    def __call__(self, query: SearchQuery) -> list[dict]:
        doc = self._post(self.parameters(self.profile, query),
                         {"Authorization": f"Bearer {self.api_key}"})
        usage = doc.get("usage")
        credits = usage.get("credits") if isinstance(usage, dict) else None
        if type(credits) is int and credits >= 0:
            self.reported_credits += credits
            self.reported_usage_responses += 1
        # Preserve the common result contract: url, title, description.
        return [{"url": r.get("url"), "title": r.get("title"),
                 "description": r.get("content")} for r in self._results(doc)]


class ExaSearch(JsonSearchProvider):
    NAME = "exa"
    KEY_ENV = "EXA_API_KEY"
    ENDPOINT = "https://api.exa.ai/search"

    @staticmethod
    def parameters(profile: Profile, query: SearchQuery) -> dict:
        text = _job_query(query)
        # Exa recommends recency in the query; this avoids hard exclusion of
        # undated career pages and does not pretend to verify posting dates.
        if profile.freshness:
            text += f" from the past {TIME_RANGES[profile.freshness]}"
        params = {
            "query": text, "type": "lite",
            # Lite base price covers up to ten results. No extra result fees.
            "numResults": min(profile.result_count, 10),
            "userLocation": profile.country,
            # Do not request full page text or synthesis.
            "contents": {"highlights": True, "text": False},
        }
        if DOMAINS[query.scope]:
            params["includeDomains"] = list(DOMAINS[query.scope])
        return params

    def __call__(self, query: SearchQuery) -> list[dict]:
        doc = self._post(self.parameters(self.profile, query), {"x-api-key": self.api_key})
        items = []
        for r in self._results(doc):
            highlights = r.get("highlights")
            snippet = " ".join(x for x in highlights if isinstance(x, str)) if isinstance(highlights, list) else ""
            if not snippet and isinstance(r.get("text"), str):
                snippet = r["text"]
            items.append({"url": r.get("url"), "title": r.get("title"), "description": snippet})
        return items


PROVIDERS = {p.NAME: p for p in (TavilySearch, ExaSearch, BraveSearch)}
