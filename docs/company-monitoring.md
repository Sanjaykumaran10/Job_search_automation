# Phase 7 — Company registry and direct public board monitoring

This module is used by the opt-in hybrid daily runner and can also be run
independently as a controlled discovery pilot. It checks companies using their documented public ATS
job-board list endpoints, without a search API key. It does not crawl or
submit applications, bypass access controls, or claim all employer sites
are supported. A company with a custom site is connector_pending until an
appropriate connector is implemented and validated.

## Registry

`discovery/company_registry.json` contains 35 companies: 30 configured
public board identities and five pending official career sites (Google,
Amazon, Microsoft, Swiggy, Freshworks). The configured entries were
selected from employer board pages and previously observed job listings.
The ten added boards (Meesho, CRED, Zeta, InMobi, Glean, Twilio, Cloudflare,
Hevo Data, SuperApp and Appian) were checked against public employer-hosted
ATS listings; a live API pilot is required before upgrading the scheduled
source pin. A board migrating or failing its API
request is reported as failed, never as having no openings. Career URLs
are evidence and display links; the monitor only requests fixed ATS APIs.

## Test locally without using Tavily credits

PowerShell, inside the project:

```powershell
py -m discovery.company_monitor --dry-run --max-boards 6
```

The default profile is verification/profile.local.json. The dry run
lists the selected and pending boards with no network calls.

To test only the ten added boards, with no Tavily credits:

```powershell
$expandedCompanyReport = "reports/company-expanded-$(Get-Date -Format yyyyMMdd_HHmmss).json"
py -m discovery.company_monitor --offset 20 --max-boards 10 --max-requests 20 --max-candidates 60 --output $expandedCompanyReport
```

The original 20 configured boards retain their order. The standalone
offset assumes the verification profile has not excluded a configured board.
The daily hybrid runner previews all 30 boards and retains its existing
40 board-request, 60 company-candidate and 90 verification-request caps.
Larger registries need a board rotation strategy before daily integration.

```powershell
$companyReport = "reports/company-discovery-$(Get-Date -Format yyyyMMdd_HHmmss).json"
py -m discovery.company_monitor --max-boards 6 --max-requests 12 --max-candidates 30 --output $companyReport
```

The scan gets Greenhouse, Lever (including EU), and Ashby public board
lists. Lever pagination is bounded to two 100-entry pages by default.
No redirects, retries or paid search requests are made. Provider rate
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
hybrid runner scans all configured boards (up to 30) and combines with
web results before verification. More employer connectors and board rotation
remain future work. The running private cloud workflow stays pinned to a
reviewed source commit until explicitly upgraded.

## Public API documentation

- [Greenhouse Job Board API](https://developers.greenhouse.io/job-board.html#list-jobs)
- [Lever Postings API](https://github.com/lever/postings-api)
- [Ashby public job posting API](https://developers.ashbyhq.com/docs/public-job-posting-api)
