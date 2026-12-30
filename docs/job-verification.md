# Phase 2 — Official ATS verification and first-pass filtering

The Phase 1 search engine finds candidate URLs and can return irrelevant, stale
or incomplete search snippets. Phase 2 reads an existing live discovery JSON
report and verifies the exact posting identity through documented public ATS
APIs. It does not execute another search or use a Tavily, Exa or Brave key.

## Run locally (Windows PowerShell)

From the JobSearch-Discovery repository folder:

```powershell
git pull --ff-only
python -m unittest discover -s tests -v

# Preview work for the discovery report you already saved. No network requests.
Copy-Item verification/profile.example.json verification/profile.local.json
# Edit the local profile to match your own preferences before use.
notepad verification/profile.local.json
python -m verification.engine discovery-results.json --profile verification/profile.local.json --dry-run --output verification-results-plan.json

# Verify the planned candidates (default limit 25 ATS GET requests).
python -m verification.engine discovery-results.json --profile verification/profile.local.json --output verification-results.json

# Review decisions.
notepad verification-results.json
```

When an output file is specified, the CLI prints a compact summary of counters
and recommended candidates. No secret or new search API key is required for
public ATS reads. You can also provide multiple already-saved reports to
deduplicate across runs:

```powershell
python -m verification.engine discovery-results-first.json discovery-results.json --profile verification/profile.local.json --output verification-results.json
```

A smaller network test can use --max-requests 2. Re-running verification reads
current ATS records again; this is a per-run request limit, not a persistent
cache. To refine matching rules or change the local profile without spending
any more search credits or making ATS requests, use a full saved verification
report:

```powershell
python -m verification.engine verification-results.json --reassess --profile verification/profile.local.json --output verification-results-reassessed.json
```

Offline reassessment retains the original checked_at, sets reassessed_at and mode
reassessment, and performs zero ATS requests. It does not refresh publication
status, restore previously excluded postings, or convert failed or unsupported
checks into confirmed jobs. To confirm current availability, run live verification.
The original input is never overwritten. No database writes or automatic
scheduling are enabled.

## API strategy

| ATS | Verification method |
|---|---|
| Greenhouse | GET exact board token and numeric posting ID |
| Lever global / EU | GET exact site and UUID |
| Ashby | GET the board's list, match exact board token and posting UUID from jobUrl/applyUrl, reuse each board response within the run |
| General web | Mark unsupported; no arbitrary page fetching |

The request origin is constructed from fixed documented API hosts and validated
posting identifiers. The source URL and candidate identity must agree before
a request can be sent. HTTP requests are GET only; no redirect, API credential,
form submission, or retry. The default request budget is 25 (configurable from
1–100), each request has a 20-second timeout, and a 429 stops more requests to
that ATS during the run. Ashby board responses are cached only in memory for
this run.

The report records the discovered ATS board tokens and how many candidates were
confirmed published on them. These are preliminary board identities, not
necessarily an employer's actual name. The tool does not automatically add or
enable companies in the existing database.

## Matching profile

Copy verification/profile.example.json to verification/profile.local.json
to customize preferences (the local profile is Git-ignored), then pass it with
--profile verification/profile.local.json.

The checked-in profile is a generic fictional example, not a user's actual
preferences. Change the experience, desired locations, country, remote setting,
preferred skills and excluded board tokens locally before running verification
for your own search. The rules target software/backend/Java/SDE roles; explicitly
senior/lead/staff/principal, frontend, DevOps, research and other out-of-scope
titles are filtered. Example aggregator exclusions are placeholders; replace or
remove them according to your preferences.

The simple rules look for plausible overall software experience requirements in
official descriptions, including ranges and minimums, and distinguish required
experience from optional skills. Explicit years of occupation-specific or
programming-development experience are reported separately, not treated as total
professional experience. A role-specific minimum above the configured total plus
stretch range filters the job; otherwise role-specific experience still needs
review. Ranges accept "to", hyphen, and dash variants. Generic tool durations and
company history do not establish overall experience. Advertisements with multiple
qualification levels or alternative experience paths remain ambiguous instead of
taking the highest number as a universal requirement; a compact senior/staff
requirement with a shared occupational predicate can establish the lower floor
unless another advertised level or alternative path makes it ambiguous.
Backend product engineer titles are recognized; generic application engineer
and full-stack roles need explicit backend development evidence. For the backend
software engineering target, specialized testing, MLOps, firmware, safety,
iOS, Salesforce, Shopify, and content development titles are screened as
non-target roles, even if preferred keywords appear in the description.
Remote verification recognizes explicit eligible countries and worldwide
location labels, including more common foreign-country restrictions. Generic
remote and broad APAC labels do not establish eligibility from India. Explicit
foreign-country and foreign-region restrictions are filtered; contradictory
official location fields or mandatory residence requirements remain uncertain.
An explicit required residence clause in an official description can establish
country eligibility for an otherwise remote job. The rules are conservative,
not an exhaustive world geography or work-authorization check. If overall
experience is unclear or within the stretch range, the job needs review. Skill matches are words mentioned in the description, not a resume match
or proof of meeting every requirement. Missing or ambiguous location and past
application deadlines are handled conservatively. The default profile is
illustrative, not a full user resume. Salary, visa/work authorization, notice
period and actual hiring criteria are not automatically evaluated.

## Report interpretation

Verification status:
- published: the exact posting was returned by its documented public API, as
  of checked_at. This is evidence that it is published, not a guarantee the
  employer is still accepting applications.
- not_found: public API returned 404/410, or the exact ID was absent from a
  valid Ashby board response. Not proof that a job was filled.
- unlisted: official data indicated a prospect form or direct-link-only posting.
- deadline_passed: a Greenhouse application deadline in official data is past.
- excluded: configured aggregator or other blocked board.
- unsupported: general web candidate not verified (never fetched).
- invalid: malformed/mismatching candidate identity.
- error: network, payload, access or rate-limit error; not a closed-job signal.
- not_checked: dry run or request budget exhausted.

Decision:
- recommended: published, matching target title and location, extracted minimum
  experience within the profile, and preferred skill evidence (if configured).
- review: published but one or more dimensions are unknown, ambiguous, stretch,
  or require review. Review categories distinguish stretch_only, uncertain,
  and stretch_and_uncertain. No claim of eligibility is made.
- filtered: obvious mismatch, excluded board, unavailable/unlisted posting, or
  expired deadline.
- not_evaluated: not checked, unsupported, invalid or errored. Never recommended.

The report includes full sanitized description text (bounded to 50,000
characters), official title and location, extracted experience evidence,
preferred keyword hits, and explanations for each decision. Keep discovery
and verification outputs local; they may contain third-party job descriptions.
No scores or eligibility guarantees are fabricated.

Exit code 0 = completed or dry run, including a valid empty recommendation list;
2 = partial verification (some requests errored, were invalid, or unattempted
due to budget); 1 = invalid input/configuration or I/O error. The CLI refuses
synthetic demo/dry-run discovery input and refuses to overwrite an input file
with verification or reassessment output.

## Next: source persistence

Phase 3 adds an isolated multi-ATS storage schema and a local psql-based report
importer; see [PostgreSQL setup](postgresql-storage.md). The existing n8n workflow
and legacy numeric Greenhouse ID schema are unchanged. No live database writes
occur unless the importer is explicitly executed.

## References

- [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html#retrieve-a-job)
- [Lever Postings API](https://github.com/lever/postings-api#get-a-specific-job-posting)
- [Ashby public job board API](https://developers.ashbyhq.com/docs/public-job-posting-api)
