# Jooble India discovery (experienced job search only)

Jooble is an optional independent channel, not a replacement for Tavily,
company monitoring or reviewed direct careers. Use the official India API
registration at https://in.jooble.org/api/about. See
https://help.jooble.org/en/support/solutions/articles/60001448238-rest-api-documentation
for request fields, region-specific keys and the documented free 100 requests/day
limit per country key (reset at midnight UTC).

## Enable cloud discovery

Add the India key as the Actions repository secret `JOOBLE_API_KEY` in the
private **JobSearch-Runner** repository. Never put the key in a profile, Git
commit, log, or report. Without the key the scheduled job runs its existing
sources normally and reports Jooble as skipped.

Run **Cloud job search** with `jooble-pilot` to make one live API request and
save a private `jooble-pilot.json` artifact: no Tavily, Neon writes, Telegram or
rotation changes. Evaluate the actual result quality before considering more
portal integrations. The ordinary scheduled/live workflow makes up to 12
Jooble requests per invocation, independently of its existing six Tavily
queries. Repeat manual runs also consume the Jooble quota; the API stops the
scan on a quota/auth/client error, with no retry or paid escalation.

The plan rotates three of six technical role terms each IST day across
Bengaluru, Chennai, Coimbatore and a remote-in-India query. Each query requests
15 results, first page only. A nationwide query with a remote keyword is not
proof of remote eligibility.

## Verification and daily reporting

Jooble documents the returned `link` as a Jooble posting link. These entries
are retained as **unverified** research leads, with their source hints,
company, title, location and link in the private run's
`jooble-discovery.json`. Repeated portal IDs and posting URLs are deduplicated
within a run. The review artifact is a snapshot (not historical deduplication).
No arbitrary links are fetched or redirected; no portal scraping or login.

Should an API item actually include a supported official ATS or reviewed
employer posting URL, canonicalize it through the existing identity rules
(maximum 20 such candidates per scan) and pass it through normal official
verification. The existing Neon lifecycle suppression still excludes
unchanged verified vacancies from the next daily Telegram and CSV, including
identical ATS identities found by different sources. Portal-only records
never become verified vacancies, never enter Neon's job tables and never
appear in the verified Telegram/CSV shortlist; the digest reports lead counts
and the private run artifact separately.

An API failure leaves the normal sources running and makes the run partial.
There is no new database migration or Tavily credit usage for Jooble itself.
Verification of official links is subject to the existing ATS request budget.

Local: with the key stored securely in the environment, add `--jooble` to the
existing direct-career automation command. Preview with `--dry-run`;
standalone first request: `python -m discovery.jooble --max-queries 1 --output jooble-pilot.json`.
