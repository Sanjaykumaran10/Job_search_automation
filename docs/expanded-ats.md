# Expansion to 79 company boards

The original 50 boards remain, plus 7 using existing adapters, 14
SmartRecruiters, 3 Pinpoint, and 5 Workable boards. Freshworks and Swiggy move
from pending to configured. The separate manual-career-sites checklist records
portals without a validated connector and limited-coverage employers.

## Sources and safety

- SmartRecruiters: https://developers.smartrecruiters.com/docs/endpoints
  (public posting list and exact posting details).
- Pinpoint: https://developers.pinpointhq.com/docs/jobs-json-endpoint
  (public full posting feed; use exact UUID in the posting URL).
- Workable: https://workable.readme.io/reference/jobs-1
  (documented public account feed with details=true). Follow only the observed
  fixed HTTPS same-account redirect to Workable's public widget endpoint.
- No application submission, API tokens, internal API, or web scraping is used.
- The existing Tavily search scopes and number of daily queries stay unchanged.
- Candidate identity is the provider, canonical board, and job ID; tracking
  information is discarded. Board-list adapters re-fetch current public lists in
  verification, with a cache per board within that verification run.
- Country filtering is conservative: SmartRecruiters uses the lowercase country
  code and cross-checks empty/unreliable first responses with unfiltered data.
  Remote jobs without a country match may require manual review. The
  board/page and candidate budgets can still cause explicitly partial coverage.
- First-page requests are interleaved across companies before subsequent pages,
  rather than exhausting the request budget on the largest boards first.

## Database setup

For existing deployments, run `database/job_intel_v2_providers.sql` as the
database owner **before enabling a live run using the new source pin**.
It only expands the check constraint on `job_intel.ats_jobs.provider`; it does
not remove any records or change the restricted runner's privileges.
For fresh installations, `database/job_intel_v1.sql` already includes the new
values.

## Validation

Run `python -m unittest discover -s tests -q`, then a company-only live pilot
with no Tavily, Neon, or Telegram writes:

```powershell
py -m discovery.company_monitor --profile verification/profile.example.json --max-boards 79 --max-pages 3 --max-requests 140 --max-candidates 140 --output reports/expanded-company-pilot.json
py -m verification.engine reports/expanded-company-pilot.json --profile verification/profile.example.json --max-requests 200 --output reports/expanded-verification-pilot.json
py -m persistence.importer reports/expanded-verification-pilot.json --dry-run
```

Exit code 2 means partial coverage or verification, not no current jobs.
Inspect the individual board statuses and verification counts. No database
migration is needed for a company-only read-only pilot.
