# Dynamic discovery — Phase 1

The original n8n workflow reads configured companies from PostgreSQL and calls their
Greenhouse endpoints. This module reverses that dependency: search for roles and
locations first, then identify individual posting URLs and previously unknown ATS boards.

## Flow

```
Profile -> query planning -> search provider -> URL classification
        -> normalized candidate keys -> per-run deduplication -> JSON report
```

No LLM is needed for Phase 1. The search engine provides discovery; Python handles
deterministic rules. A snippet is a clue, not verified job details.

## Run locally (Python 3.10+; no extra packages)

From the repository root:

```powershell
# 1. Preview search queries, without any network requests
python -m discovery.engine --dry-run

# 2. Exercise the full processing pipeline using synthetic data
python -m discovery.engine --demo --output discovery-results-demo.json

# 3. Copy and personalize the configuration
Copy-Item discovery/profile.example.json discovery/profile.local.json

# 4. Run actual search (requires your own Brave Search API key).
# Enter the key privately at the prompt; never commit it.
$secureKey = Read-Host "Brave Search API key" -AsSecureString
$env:BRAVE_SEARCH_API_KEY = [System.Net.NetworkCredential]::new("", $secureKey).Password
Remove-Variable secureKey
python -m discovery.engine --profile discovery/profile.local.json --output discovery-results.json
Remove-Item Env:BRAVE_SEARCH_API_KEY
```

On Linux/macOS replace Copy-Item with cp and set the environment variable privately:

```bash
cp discovery/profile.example.json discovery/profile.local.json
read -rsp "Brave Search API key: " BRAVE_SEARCH_API_KEY; echo
export BRAVE_SEARCH_API_KEY
python -m discovery.engine --profile discovery/profile.local.json --output discovery-results.json
unset BRAVE_SEARCH_API_KEY
```

Obtain an API key from [Brave Search API](https://api-dashboard.search.brave.com/).
Review the provider's current prices, limits and terms before making live requests.
No paid service is provisioned by this repository. Never paste the key into a
tracked file or into a command that will be stored in shell history. The search API
receives role/location query text, not the user's resume or contact information.

## Configuration

| Setting | Example | Purpose |
|---|---|---|
| roles | Software Engineer, Backend Engineer, Java Developer, SDE | Search phrases |
| locations | Bengaluru, Bangalore, Chennai, Coimbatore, Remote India | Location phrases; aliases are separate queries |
| scopes | greenhouse, lever, ashby, web | Source targeting |
| country | IN | Search country preference |
| search_lang | en | Search language preference |
| result_count | 10 | Requested results per query (1–20) |
| max_queries | 12 | Maximum API requests per run (1–100) |
| freshness | pw | Search-index freshness; null disables this filter |

The example contains 80 unique queries (4 roles × 5 locations × 4 scopes) and
runs only 12 of them per invocation. To cover the remaining queries, pass the
previous JSON report's next_query_offset to --query-offset (e.g. 12 on the next
run). It wraps around after the full plan; offsets refer to the current profile.
On a failed/partial run, inspect the errors and retry the same offset when needed.
A freshness filter is not evidence of the job's posting date; disable it if too
few results are returned.

For each query there is at most one API request, with a 20-second request timeout.
The engine stops on client/auth/quota errors (400/401/403/429), continues on
transient errors, and reports partial completion explicitly. It does not retry or
silently exceed the request budget.

## Output contract

The report contains schema_version, searched_at (UTC), mode (live/demo), status,
next_query_offset, query execution counters, raw_results, duplicates_removed,
rejected_results, candidate_count, errors and candidates.

Each candidate contains:
- key: provider + board + posting ID for recognized ATS listings, or canonical
  URL for a general career page. Used only for per-run deduplication.
- provider: greenhouse, lever, lever_eu, ashby or web.
- board: discovered ATS board token, when available; not necessarily an employer's
  display name.
- external_job_id: numeric string or UUID for supported ATS URLs; null for web.
- source_url: normalized candidate page URL; not confirmed to be open.
- observed_urls and matched_queries: discovery evidence.
- title_hint and snippet_hint: plain text from the search engine, not confirmed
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
Next phase: verify discovered boards and use a provider/board/external-ID key in
a staging schema before importing canonical jobs. Until then, treat the JSON
report as the n8n integration boundary; a self-hosted runner can invoke the CLI
and parse JSON stdout or read the output JSON file. No n8n execution or database
migration is required to try discovery. To avoid surprises, scheduling and
credential binding are deliberately not enabled yet.

## Test

```bash
python -m unittest discover -s tests -v
```

Tests use synthetic responses, never the live API. They cover balanced plans,
budget/rotation, URL parsing, deduplication, provenance, error handling and the
offline demo. Live discovery requires a real key and internet access.

## References

- [Brave Web Search API](https://api-dashboard.search.brave.com/documentation/services/web-search)
- [Brave search operators](https://search.brave.com/help/operators)
- [Lever Postings API](https://github.com/lever/postings-api)
- [Ashby public posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
