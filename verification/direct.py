"""Recheck role-specific direct-career identities from the official listing."""
from discovery.direct_careers import extract_listings, fetch, parse_application
from .ats import Posting, Verification


class DirectClient:
    def __init__(self, fetcher=fetch):
        self.fetcher = fetcher
        self.cache = {}
        self.sites_attempted = 0

    def verify(self, source_url):
        parsed = parse_application(source_url)
        if not parsed:
            return Verification("invalid", "Invalid reviewed direct-career identity")
        site, slug = parsed
        if site.host not in self.cache:
            self.sites_attempted += 1
            try:
                self.cache[site.host] = {r.slug: r for r in extract_listings(self.fetcher(site), site)}
            except (OSError, ValueError):
                self.cache[site.host] = None
        roles = self.cache[site.host]
        if not roles or slug not in roles:
            # The page may have changed or be incomplete. Never infer closure
            # from absent markup or a failed request.
            return Verification("error", "Direct listing missing or could not be rechecked")
        role = roles[slug]
        return Verification("published", "Role-specific Apply link and vacancy card on reviewed official careers page",
                            Posting(title=role.title, company_name=site.company, locations=list(role.locations),
                                    employment_type=role.employment_type, description=role.description,
                                    application_url=role.application_url))
