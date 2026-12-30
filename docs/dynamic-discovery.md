# Dynamic discovery — Phase 1

The original n8n workflow reads configured companies from PostgreSQL and calls their
Greenhouse endpoints. This module reverses that dependency: search for roles and
locations first, then identify individual posting URLs and previously unknown ATS boards.

## Flow

```
Profile -> query planning -> selected search adapter -> URL classification
        -> normalized candidate keys -> per-run deduplication -> JSON report
```

No LLM is needed for Phase 1. Search providers discover URLs; Python handles
deterministic rules. A snippet is a clue, not verified job details.

## Choose a provider

| Provider | Mode | Key environment variable | Configuration |
|---|---|---|---|
| Tavily (default) | Basic | TAVILY_API_KEY | One credit per basic search; no AI answers, raw content or automatic search-depth upgrade |
| Exa | Lite | EXA_API_KEY | At most 10 results per request; no full-page text or synthesis |
| Brave (optional) | Web Search | BRAVE_SEARCH_API_KEY | Existing Web Search integration |

The provider is selected by search_provider in the JSON profile or overridden
for a run with --provider tavily, --provider exa or --provider brave.
Older profiles without a provider now default to Tavily. Each run contacts
**one** selected service only; the engine does not fall back automatically, even
on quota exhaustion. No service is provisioned by this repository.

### Free-tier usage

- [Tavily Researcher plan](https://www.tavily.com/pricing): 1,000 credits per
  month; basic search uses one credit. At the default 12 searches once a day,
  a 31-day month would use approximately 372 credits. Check available credits
  and keep pay-as-you-go disabled in the provider dashboard.
- [Exa Starter plan](https://exa.ai/pricing/): free monthly allowance is
  advertised as $10 of credits; Lite search's base price covers up to 10 results
  and is $4 per 1,000 requests. Check your plan and remaining credits; keep paid
  billing disabled. The adapter uses highlights and does not request extra results.
- The app limits requests per run, not across all processes or accounts. Check
  the pricing and billing settings before live requests, and set provider-side
  key/account limits where available. Repeated manual runs can exhaust free
  credits; this app is not a guarantee against provider billing.
- Installation, dry runs, offline demos and unit tests do not use API credits.

## Run locally (Python 3.10+; no extra packages)

From the repository root:

```powershell
# 1. Preview the exact provider parameters, without network requests
python -m discovery.engine --dry-run

# 2. Exercise the full processing pipeline using synthetic data
python -m discovery.engine --demo --output discovery-results-demo.json

# 3. Copy and personalize the configuration
Copy-Item discovery/profile.example.json discovery/profile.local.json

# 4. Get a free Tavily key at https://app.tavily.com/ and enter it privately.
$secureKey = Read-Host "Tavily API key" -AsSecureString
$env:TAVILY_API_KEY = [System.Net.NetworkCredential]::new("", $secureKey).Password
Remove-Variable secureKey

# 5. Test one live search first (uses at most one basic API request).
python -m discovery.engine --provider tavily --profile discovery/profile.local.json --max-queries 1 --output discovery-results.json

# 6. Once satisfied, run the configured batch.
python -m discovery.engine --provider tavily --profile discovery/profile.local.json --output discovery-results-full.json

# Clear the key when finished.
Remove-Item Env:TAVILY_API_KEY
```

On Linux/macOS:

```bash
cp discovery/profile.example.json discovery/profile.local.json
read -rsp "Tavily API key: " TAVILY_API_KEY; echo
export TAVILY_API_KEY
python -m discovery.engine --provider tavily --profile discovery/profile.local.json --max-queries 1 --output discovery-results.json
unset TAVILY_API_KEY
```

For Exa, get a key at [Exa dashboard](https://dashboard.exa.ai/), set EXA_API_KEY
privately using the same method, then run:

```bash
python -m discovery.engine --provider exa --max-queries 1 --output discovery-results-exa.json
```

For Brave, set BRAVE_SEARCH_API_KEY and explicitly pass --provider brave.
Brave is optional and may require a paid plan. Never paste any key into a
tracked file, a chat message, or a command recorded in shell history. The
selected search service receives role/location query text, not a resume or
contact information.

## Configuration

| Setting | Example | Purpose |
|---|---|---|
| search_provider | tavily | One of tavily, exa, brave |
| roles | Software Engineer, Backend Engineer, Java Developer, SDE | Search phrases |
| locations | Bengaluru, Bangalore, Chennai, Coimbatore, Remote India | Location phrases; aliases are separate queries |
| scopes | greenhouse, lever, ashby, web | Source targeting |
| country | IN | Search country preference; Tavily maps common ISO codes to English names, including India |
| search_lang | en | Search language preference for Tavily/Brave; Exa uses query language |
| result_count | 10 | Requested results per query (1–20), capped at 10 for Exa Lite |
| max_queries | 12 | Maximum API requests per run (1–100); --max-queries may reduce it |
| freshness | pw | Provider-specific recency preference; null disables it |

The example contains 80 unique queries (4 roles × 5 locations × 4 scopes) and
runs only 12 of them per invocation. To cover the remaining queries, pass the
previous JSON report's next_query_offset to --query-offset (e.g. 12 on the next
run). It wraps around after the full plan; offsets refer to the current profile.
On a failed/partial run, inspect the errors and retry the same offset when needed.

Native domain filters target ATS hosts for Tavily and Exa; Brave uses site
operators. Tavily maps freshness to a relative date filter (undated results can
still appear), Brave passes its freshness filter, and Exa adds a recency phrase
to its query. No recency filter establishes the actual job posting date; disable
it if too few results are returned.

Each query makes at most one HTTP request with a 20-second timeout, and the app
never redirects the credential-bearing request to another URL. Client/auth/quota/
payment errors (including 401, 402, 429 and Tavily 432/433) stop the run; transient
server/network errors are recorded and may allow later queries to proceed.
No automatic retries or provider fallback occur.

## Output contract

The report contains schema_version, searched_at (UTC), mode (live/demo), status,
search_provider, next_query_offset, query execution counters, raw_results,
duplicates_removed, rejected_results, candidate_count, errors and candidates.

Live reports also include search_requests for attempted queries, with exact
provider parameters (no credentials). Tavily reports estimated_search_credits
(one basic request per attempt), provider_reported_credits when returned by the
API, and provider_usage_responses showing how many responses reported usage.
A partial usage total is not a full billing receipt; use the provider dashboard
for authoritative credit accounting.

Each candidate contains:
- key: provider + board + posting ID for recognized ATS listings, or canonical
  URL for a general career page. Used only for per-run deduplication.
- provider: greenhouse, lever, lever_eu, ashby or web (the ATS type, distinct from
  the search_provider in the report).
- board: discovered ATS board token, when available; not necessarily an employer's
  display name.
- external_job_id: numeric string or UUID for supported ATS URLs; null for web.
- source_url: normalized candidate page URL; not confirmed to be open.
- observed_urls and matched_queries: discovery evidence; matched queries use the
  common planned query text, with the provider request details in search_requests.
- title_hint and snippet_hint: plain text from the search service, not confirmed
  employer data.
- verification_status: always unverified until a separate verification stage.

No salary, years of experience, employment mode, or posting date is fabricated.
The search can surface unsuitable roles or non-job career pages; actual vacancy,
employer, role, location and requirements still need verification. Even the
country and location query are preferences, not validation. No links are opened
or applications submitted. Demo output uses invented records and must not be used
to apply or persisted as real jobs.

Exit codes: 0 = success or dry run; 1 = failure or invalid config; 2 = partial
completion (report is still available). Zero results is a valid successful search.

## Relationship to existing n8n/PostgreSQL workflow

This phase is intentionally separate from the Greenhouse workflow and does not
modify database contents. The current jobs table uses a BIGINT primary key, which
cannot represent other providers' UUIDs or safely distinguish overlapping IDs.
Phase 2 now verifies discovered postings through public ATS endpoints; see
[verification setup](job-verification.md). Phase 3 will use a provider/board/external-ID key in
a staging schema before importing canonical jobs. Until then, treat the JSON
reports as the n8n integration boundary; a self-hosted runner can invoke the CLI
and parse JSON stdout or read the output JSON file. No n8n execution or database
migration is required to try discovery. Scheduling and credential binding are
deliberately not enabled yet.

## Test

```bash
python -m unittest discover -s tests -v
```

Tests use synthetic responses, never the live APIs. They cover balanced plans,
budget/rotation, URL parsing, deduplication, provenance, provider-native
parameters, selected-provider isolation, usage reporting, error handling and
the offline demo. Live discovery requires a real key and internet access.

## References

- [Tavily Search API](https://docs.tavily.com/documentation/api-reference/endpoint/search)
- [Tavily billing and limits](https://help.tavily.com/articles/8298987937-billing-credits-usage-limits)
- [Exa Search API](https://exa.ai/docs/reference/search)
- [Exa pricing](https://exa.ai/pricing/)
- [Brave Web Search API](https://api-dashboard.search.brave.com/documentation/services/web-search)
- [Lever Postings API](https://github.com/lever/postings-api)
- [Ashby public posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
