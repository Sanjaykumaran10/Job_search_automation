# Additional-provider pilot (experienced India search)

This is an isolated discovery experiment. It does not change the production
runner, daily schedule, verified shortlist, Neon database, lifecycle tags,
Tavily budget, or Telegram delivery. No credentials are committed. No job
applications are sent. Results are **unverified portal leads**, not official
vacancies or recommendations. The public source contains code and synthetic
fixtures only; use private artifacts for actual results.

| Provider | Official endpoint / access | Pilot maximum |
| --- | --- | --- |
| Adzuna | India search `https://api.adzuna.com/v1/api/jobs/in/search/1`, `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` | 1 request by default; 3 target cities maximum, 20 results per request requested |
| Remote OK | `https://remoteok.com/api?tag=dev`, no key | 1 GET |
| Remotive | `https://remotive.com/api/remote-jobs?category=software-dev&limit=100`, no key | 1 GET |

Register at https://developer.adzuna.com/ if you choose to use Adzuna. Check the
actual account allowance and terms before making requests. The free key is for
API evaluation; a recurring run is not guaranteed to remain free. Never put
credentials on a command line, in a report or in a public GitHub repository.

Run from the repository root with Python 3.10+:

```sh
python -m unittest discover -s tests -p 'test_additional_providers.py' -v
# Only the two keyless providers, one API call each:
python -m discovery.additional_providers --source remote --output reports/additional-remote-pilot.json
# Set both Adzuna credentials privately in your environment before running:
python -m discovery.additional_providers --source adzuna --city Bengaluru --role 'software engineer' --output reports/adzuna-pilot.json
# Optional comparison with a private existing automation summary:
python -m discovery.additional_providers --source remote --baseline reports/automation/EXISTING_RUN/run-summary.json --output reports/additional-remote-pilot.json
```

Choose a single query role from `software engineer`, `software developer`,
`backend developer`, `java developer`, `pl/sql developer`, `oracle developer`.
Repeat `--city` for Bengaluru, Chennai, Coimbatore if within your allowance.
`--source all` includes all three; missing Adzuna keys skip its requests and
produce a partial result if other providers complete. `--source remote`
selects only Remote OK and Remotive. Don't run repeatedly: Remotive recommends
at most four requests/day and blocks excessive frequency. No retry/fallback,
redirects, page crawling, or lookup of advertiser URLs occurs. All network
requests are bounded, response bodies capped at 8 MiB, processing capped at 500
rows per response and saved leads capped at 100 per source. Exit codes: 0 all
selected sources complete; 2 partial; 1 failed/skipped-only. Individual source
failures do not stop the other sources. Reports never print query URLs.

## How to interpret the results

- Target title filter is conservative; explicit senior, staff, lead, manager,
  director, principal, architect and internship/fresher keywords are excluded.
  Titles and locations are hints only; relevant early-career roles can still be
  missed and remaining roles may require more experience than the candidate has.
- Adzuna: target-city name hints only. Remote feeds: explicit India/worldwide
  hints distinguished from ambiguous or missing location; clear foreign regions
  or explicit exclusions are filtered. Location/visa/time-zone restrictions and
  experience are not validated. No description or salary is retained.
- Deduplicate by provider job ID or portal path within a source. A normalized
  company/title collision across sources or an optional prior shortlist is only
  a **possible overlap**, not an identity or proof of novelty. Keep each original
  source link; do not silently delete likely overlaps. No baseline supplied means
  no claim about previously discovered jobs. Compare against reviewed historical
  reports before choosing sources permanently.
- Preserve each provider's original listing link and source credit. The JSON
  report is private. Remotive's feed is delayed 24 hours and is not redistributed
  to other job boards. Use Adzuna's attributed link, not an attempted advertiser
  bypass. No automatic official-candidate promotion is implemented in this phase.
- Review each source's request count, completed status, filtered count, lead
  count, location-review count and possible overlaps. Only then decide whether
  a separate attributed lead digest, stronger relevance filtering, or compliant
  official verification is worthwhile. Keep the daily shortlist unchanged until
  a deliberate activation decision.

Official references:
- https://developer.adzuna.com/docs/search
- https://developer.adzuna.com/docs/terms_of_service
- https://remoteok.com/faq
- https://remotive.com/remote-jobs/api
- https://github.com/remotive-com/remote-jobs-api
