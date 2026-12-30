# Phase 7 — Company registry and direct public board monitoring

This module is used by the opt-in hybrid daily runner and can also be run
independently as a controlled discovery pilot. It checks companies using their documented public ATS
job-board list endpoints, without a search API key. It does not crawl or
submit applications, bypass access controls, or claim all employer sites
are supported. A company with a custom site is connector_pending until an
appropriate connector is implemented and validated.

## Registry

`discovery/company_registry.json` contains 82 companies: 79 configured
public board identities and three pending official career sites (Google,
Amazon, Microsoft). The 29 newest boards and three new ATS providers are
described in [expanded ATS](expanded-ats.md). See the
[manual checklist](manual-career-sites.md) for other employers. The configured entries were
selected from employer board pages and previously observed job listings.
The ten added boards (Meesho, CRED, Zeta, InMobi, Glean, Twilio, Cloudflare,
Hevo Data, SuperApp and Appian) retain their existing order.
The next twenty boards were selected from official ATS listings in or
relevant to the preferred cities and India-eligible remote work:

- Greenhouse: [Conviva](https://job-boards.greenhouse.io/conviva),
  [FourKites](https://job-boards.greenhouse.io/FourKites),
  [Everpure](https://job-boards.greenhouse.io/purestorage),
  [GitLab](https://job-boards.greenhouse.io/gitlab),
  [Couchbase](https://job-boards.greenhouse.io/couchbaseinc),
  [Platform Science](https://job-boards.greenhouse.io/platformscience),
  [Arcana Analytics](https://job-boards.greenhouse.io/arcanaanalytics),
  [Dscout](https://job-boards.greenhouse.io/dscout),
  [Instawork](https://job-boards.greenhouse.io/instawork).
- Lever: [Safe Security](https://jobs.lever.co/safe),
  [Mindtickle](https://jobs.lever.co/mindtickle),
  [PDI Technologies](https://jobs.lever.co/pditechnologies),
  [ValGenesis](https://jobs.lever.co/valgenesis),
  [Acceldata](https://jobs.lever.co/acceldata).
- Ashby: [Sophos](https://jobs.ashbyhq.com/sophos),
  [Abnormal AI](https://jobs.ashbyhq.com/abnormal.ai),
  [AiPrise](https://jobs.ashbyhq.com/aiprise),
  [Avoca](https://jobs.ashbyhq.com/avoca),
  [Supabase](https://jobs.ashbyhq.com/supabase),
  [Secfix](https://jobs.ashbyhq.com/secfix).

Board-page evidence does not prove that the API is available or that a
matching vacancy currently exists. A live API pilot is required before
upgrading the scheduled source pin. A board migrating or failing its API
request is reported as failed, never as having no openings. Career URLs
are evidence and display links; the monitor only requests fixed ATS APIs.

## Test locally without using Tavily credits

PowerShell, inside the project:

```powershell
py -m discovery.company_monitor --dry-run --max-boards 6
```

The default profile is verification/profile.local.json. The dry run
lists the selected and pending boards with no network calls.

To test only the twenty newly added boards, with no Tavily credits:

```powershell
$expandedCompanyReport = "reports/company-expanded-$(Get-Date -Format yyyyMMdd_HHmmss).json"
py -m discovery.company_monitor --offset 30 --max-boards 20 --max-requests 40 --max-candidates 60 --output $expandedCompanyReport
```

The original 30 configured boards retain their order. The standalone
offset assumes the verification profile has not excluded a configured board.
The expanded cloud runner previews all 79 boards with up to 140 board
requests, up to 140 company candidates, and 200 verification requests.
First pages are scanned before additional pages. Explicit caps can still
produce partial coverage; no unseen jobs are marked closed.

```powershell
$companyReport = "reports/company-discovery-$(Get-Date -Format yyyyMMdd_HHmmss).json"
py -m discovery.company_monitor --max-boards 6 --max-requests 12 --max-candidates 30 --output $companyReport
```

The scan uses Greenhouse, Lever (including EU), Ashby, SmartRecruiters,
Pinpoint and Workable public lists. Lever and SmartRecruiters pagination
is bounded by the page budget. The only allowed redirect is the documented
Workable same-account public feed redirect. No retries or paid searches. Provider rate
limits stop further requests to that provider during the run. Locations
and role title hints are used to screen obviously irrelevant jobs and
round-robin the remaining candidates fairly across boards. This is a
shortlist, not comprehensive coverage; a listing hint can be incomplete.
Do not infer that an unseen posting is closed. A failure or truncated
page set is distinguished from a successful empty result.

```powershell
$verifiedCompany = "reports/company-verified-$(Get-Date -Format yyyyMMdd_HHmmss).json"
py -m verification.engine $companyReport --profile verification/profile.local.json --max-requests 30 --output $verifiedCompany
```

The existing verifier re-checks exact posting identities using the
official ATS API and applies the actual matching rules against the job
description. It uses no Tavily credits. Reports are private/local; no
import, Telegram send, or cloud schedule change is part of this pilot.
Inspect results before proceeding.

Use `--offset` to choose another batch; the displayed
planned_next_board_offset is a suggested offset for the next scan. The
hybrid runner scans all configured boards (up to 100) and combines with
web results before verification. More employer connectors and board rotation
remain future work. The running private cloud workflow stays pinned to a
reviewed source commit until explicitly upgraded.

## Public API documentation

- [Greenhouse Job Board API](https://developers.greenhouse.io/job-board.html#list-jobs)
- [Lever Postings API](https://github.com/lever/postings-api)
- [Ashby public job posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
