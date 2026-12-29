# Direct career discovery (opt-in pilot)

The Dec 28 2026 personal runner searched only Software Engineer I,
Bengaluru/remote and three ATS domains. A company-hosted page was neither
in its company registry nor accepted for vacancy verification. RedCloud
is the first reviewed, independent careers-page connector.

## What changes

- `--direct-careers` retains existing ATS monitoring and rotates 50%
  unrestricted web queries alongside 50% ATS queries. For the current six
  Tavily requests/day this is three of each, not six extra. It expands the
  India search to Software Developer, Backend Developer, Java Developer,
  PL/SQL Developer and Oracle Developer, as well as Chennai and Coimbatore.
  Existing ATS search freshness stays unchanged; general careers pages
  are not excluded merely because an index has no recent date.
- Unknown site results are kept in `career-site-leads.json` in private
  run artifacts. They are **not verified vacancies** and are excluded
  from the verified shortlist and database import.
- Static reviewed site adapters in `discovery/direct_careers.py` define
  employer, exact public careers URL, role-specific Apply link pattern,
  and known location labels. Register further employers only after
  reviewing ownership and public crawl policy. No arbitrary result
  URL fetch, hidden API, login, form submission, crawling application
  portals, redirects, or paid service is used.
- Discovery scans the public careers page; verification independently
  rechecks it once per reviewed site, caching for multiple roles within
  the verification pass. Total: at most two robots checks and two listing
  GETs per site per run. If robots denies, the page is inaccessible, or
  the role-card markup is ambiguous, the site is inconclusive. A missing
  role during recheck is not treated as closure.
- Each role has a stable identity `direct:<hostname>:<role slug>`.
  Posted date, salary, notice period, and unseen full qualifications are
  never invented. Confirmed listing cards go to **Review**, not automatic
  Recommended, pending full requirements. Existing matching and lifecycle
  logic otherwise applies. Direct-career URLs are included in CSV/Telegram
  only if they exactly match a reviewed role-link pattern.

## Validation

Run offline tests:

    python -m unittest discover -s tests -v

The RedCloud tests use synthetic role cards based on the public listing;
they do not claim a live HTTP request. To perform a live read-only direct
scan and recheck, using no Tavily credits or database/Telegram credentials:

    python -m discovery.direct_careers --output direct-discovery.json
    python -m verification.engine direct-discovery.json --profile verification/profile.local.json --output direct-verification.json

For the full hybrid pilot (using existing Tavily configuration, at most 6
queries, no database changes or Telegram sends):

    python -m automation.runner --direct-careers --include-remote --company-monitor --max-queries 6 --max-requests 200 --company-max-requests 140 --company-max-candidates 140 --no-import --reports-dir reports/direct-pilot

Add `--dry-run` to preview the expanded rotation without requests.
Use a separate pilot report directory to avoid the production checkpoint.
The official careers page must return recognizable public HTML; if it
changes, adapt and retest the reviewed connector, rather than guessing a
vacancy from a search snippet.

## Production activation (after pilot review)

1. Review the source feature PR and live pilot results.
2. For an existing PostgreSQL/Neon database, apply
   `database/job_intel_v3_direct.sql` **as the database owner**. It only
   widens the provider constraint and preserves histories/grants.
   Do not rerun v2 after v3; fresh installs use the expanded v1 schema.
   The direct live preflight checks for the new constraint before search.
3. Update the private JobSearch-Runner reviewed source pin and opt in
   to `--direct-careers`. Pilot mode should still perform no imports,
   history checkpoint writes or Telegram sends. Keep the scheduled runner
   unchanged until that pilot is reviewed. An inconclusive direct scan
   is partial coverage, even when the existing ATS scan succeeds.
4. Review query scopes, site-specific checks, official Apply links,
   shortlist, lifecycle tags and private unverified lead artifact.

The pilot deliberately does not auto-promote new domains, because a web
search hit alone is not proof of an official, available vacancy. More
site adapters can be added using the same bounded contract.
