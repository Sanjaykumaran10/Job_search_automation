"""Conservative, explainable filtering of verified ATS posting data.

These rules are not a hiring prediction. Unknown requirements remain review
items; the engine never derives eligibility from search snippets.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re

from .ats import Posting

DEFAULT_PROFILE = Path(__file__).with_name("profile.example.json")


@dataclass(frozen=True)
class MatchProfile:
    experience_years: float
    stretch_years: float
    locations: tuple[str, ...]
    country: str
    allow_remote_in_country: bool
    preferred_skills: tuple[str, ...]
    excluded_boards: tuple[str, ...]

    @classmethod
    def load(cls, path: Path) -> "MatchProfile":
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("verification profile must be a JSON object")

        def items(name: str, *, empty: bool = False) -> tuple[str, ...]:
            value = raw.get(name)
            if (not isinstance(value, list) or (not empty and not value) or len(value) > 50
                    or not all(isinstance(v, str) and 0 < len(v.strip()) <= 150 for v in value)):
                raise ValueError(f"{name} must be a list of nonempty strings")
            return tuple(dict.fromkeys(v.strip() for v in value))

        years, stretch = raw.get("experience_years"), raw.get("stretch_years", 0.5)
        for val, name, cap in [(years, "experience_years", 50), (stretch, "stretch_years", 3)]:
            if type(val) not in (int, float) or not math.isfinite(val) or not 0 <= val <= cap:
                raise ValueError(f"invalid {name}")
        country, remote = raw.get("country"), raw.get("allow_remote_in_country", True)
        if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
            raise ValueError("country must be a two-letter uppercase ISO code")
        if type(remote) is not bool:
            raise ValueError("allow_remote_in_country must be true or false")
        return cls(float(years), float(stretch), items("locations"), country, remote,
                   items("preferred_skills", empty=True), items("excluded_boards", empty=True))


def _contains(haystack: str, needle: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", haystack, re.I) is not None


# A title-based rule is deliberately narrower than a search query. It prevents
# obvious senior or non-target jobs from appearing as recommendations.
SENIOR = re.compile(r"\b(?:senior|sr\.?|staff|principal|lead|director|manager|architect|head|distinguished)\b"
                    r"|\b(?:sde|software\s+(?:development\s+)?engineer|backend\s+engineer)\s*[-– ]\s*(?:iii|iv|v|[3-9])\b"
                    r"|\bsde[3-9]\b", re.I)
OTHER_ROLE = re.compile(r"\b(?:front[ -]?end|dev[ -]?ops|sre|site reliability|research|quality assurance|qa|"
                        r"test engineer|data engineer|machine learning engineer|sales|pre-sales|solutions? architect|"
                        r"support engineer|security engineer|network engineer|intern(?:ship)?|apprentice|"
                        r"digital marketing|marketing executive|(?:ui\s*/\s*ux|ui[ -]ux|ux|ui|graphic) designer|"
                        r"software (?:development )?engineer in test|sdet\d*|"
                        r"(?:ai[ /-]+)?ml[ /-]*ops|machine learning ops|content developer|"
                        r"(?:salesforce|shopify) (?:developer|engineer|administrator)|"
                        r"(?:mobile\s+)?ios|android (?:developer|engineer)|"
                        r"firmware|embedded|functional safety)\b", re.I)
TARGET = re.compile(r"\b(?:software\s+(?:development\s+)?(?:engineer|developer)|back[ -]?end\s+"
                    r"(?:software\s+)?(?:engineer|developer)|java\s+(?:software\s+)?(?:engineer|developer)|"
                    r"sde(?:\s*[-–]?\s*[12i]{1,2})?|application developer|(?:pl\s*/\s*sql|plsql|oracle|sql|database) developer)\b", re.I)
FULLSTACK = re.compile(r"\bfull[ -]?stack\b", re.I)
BACKEND_PRODUCT = re.compile(r"\bproduct\s+engineer\s*[,–—:-]?\s*back[ -]?end\b", re.I)
APPLICATION_ENGINEER = re.compile(r"\bapplication\s+engineer\b", re.I)

def role_fit(title: str, description: str = "") -> str:
    if not title.strip():
        return "unknown"
    if SENIOR.search(title) or OTHER_ROLE.search(title):
        return "mismatch"
    if FULLSTACK.search(title):
        # Full-stack is relevant only when server-side development is explicit.
        return "match" if re.search(
            r"\b(?:back[ -]?end|server[ -]side)\s+(?:services?|applications?|development|engineering|apis?|systems?)\b",
            description, re.I) else "unknown"
    if BACKEND_PRODUCT.search(title):
        return "match"
    if APPLICATION_ENGINEER.search(title):
        # A generic application engineer may be support, implementation or
        # development. Require explicit backend development evidence.
        return "match" if re.search(r"\b(?:software development|backend development|backend engineering)\b", description, re.I) and re.search(r"\bback[ -]?end\b", description, re.I) else "unknown"
    return "match" if TARGET.search(title) else "unknown"


_COUNTRY_ALIASES = {
    "IN": ("india", "in"), "US": ("united states", "usa", "us", "u.s."),
    "GB": ("united kingdom", "uk", "great britain", "gb"),
    "CA": ("canada", "ca"), "AU": ("australia", "au"),
    "DE": ("germany", "de"), "SG": ("singapore", "sg"),
    "KR": ("south korea", "korea", "kr", "kor"), "JP": ("japan", "jp"),
    "AE": ("united arab emirates", "uae", "ae"),
    "BG": ("bulgaria", "bg"),
    "IE": ("ireland", "ie"), "EE": ("estonia", "ee"),
    "FR": ("france", "fr"), "NL": ("netherlands", "nl"),
    "ES": ("spain", "es"), "PT": ("portugal", "pt"),
    "PL": ("poland", "pl"), "RO": ("romania", "ro"),
    "CZ": ("czechia", "czech republic", "cz"), "SE": ("sweden", "se"),
    "NO": ("norway", "no"), "FI": ("finland", "fi"), "DK": ("denmark", "dk"),
    "CH": ("switzerland", "ch"), "AT": ("austria", "at"),
    "BE": ("belgium", "be"), "IT": ("italy", "it"), "GR": ("greece", "gr"),
    "HU": ("hungary", "hu"), "LT": ("lithuania", "lt"), "LV": ("latvia", "lv"),
    "UA": ("ukraine", "ua"), "RS": ("serbia", "rs"),
    "BR": ("brazil", "br"), "MX": ("mexico", "mx"), "AR": ("argentina", "ar"),
    "CL": ("chile", "cl"), "CO": ("colombia", "co"),
    "PH": ("philippines", "ph"), "ID": ("indonesia", "id"),
    "VN": ("vietnam", "vn"), "TH": ("thailand", "th"), "MY": ("malaysia", "my"),
    "CN": ("china", "cn"), "HK": ("hong kong", "hk"), "TW": ("taiwan", "tw"),
    "NZ": ("new zealand", "nz"), "PK": ("pakistan", "pk"),
    "BD": ("bangladesh", "bd"), "LK": ("sri lanka", "lk"), "NP": ("nepal", "np"),
    "ZA": ("south africa", "za"), "EG": ("egypt", "eg"),
    "NG": ("nigeria", "ng"), "KE": ("kenya", "ke"), "IL": ("israel", "il"),
    "TR": ("turkey", "türkiye", "tr"), "SA": ("saudi arabia", "sa"), "QA": ("qatar", "qa"),
}


def known_country(value: str) -> str | None:
    value = value.strip().lower()
    for code, names in _COUNTRY_ALIASES.items():
        if value in names:
            return code
    if re.fullmatch(r"[a-z]{2}", value):
        return value.upper()
    return None


def _location_countries(value: str) -> set[str]:
    """Recognize countries in structured location labels, not arbitrary prose."""
    result = {code for code, names in _COUNTRY_ALIASES.items()
              if any(len(name) > 2 and _contains(value, name) for name in names)}
    if re.search(r"\bUS\b", value):
        result.add("US")
    if re.search(r"\bUK\b", value):
        result.add("GB")
    # Two-letter abbreviations are only meaningful as isolated location
    # components; "remote in India" must not be parsed as extra countries.
    for part in re.split(r"[,;|/()–—:-]+", value):
        part = part.strip()
        if re.fullmatch(r"[A-Z]{2}", part) and part in _COUNTRY_ALIASES:
            result.add(part)
        elif part in {"US", "UK"}:
            result.add(known_country(part))
    return result


_COUNTRY_PHRASE = "(?:" + "|".join(
    sorted({re.escape(name) for names in _COUNTRY_ALIASES.values()
            for name in names if len(name) > 2} | {"US", "UK"}, key=len, reverse=True)) + ")(?!\\w)"
_RESIDENCE_REQUIREMENT = re.compile(
    r"\b(?:must\s+(?:be\s+)?(?:based|located|living|resident|reside|live)|"
    r"required\s+to\s+(?:be\s+based|live|reside))\s+in\s+(?:the\s+)?"
    r"(" + _COUNTRY_PHRASE + r"(?:\s*(?:,|/|\bor\b|\band\b)\s*(?:the\s+)?" + _COUNTRY_PHRASE + r")*)",
    re.I)
_FOREIGN_REGION_RESIDENCE = re.compile(
    r"\b(?:must\s+(?:be\s+)?(?:based|located|living|resident|reside|live)|"
    r"required\s+to\s+(?:be\s+based|live|reside))\s+in\s+(?:the\s+)?"
    r"(?:europe|european union|eu|emea|north america|latin america|latam)\b", re.I)


def _residence_requirements(description: str) -> list[set[str]]:
    # Only explicit mandatory residence wording is evidence. A company
    # office, customer or team mentioned elsewhere is not a restriction.
    out = []
    for match in _RESIDENCE_REQUIREMENT.finditer(description):
        codes = _location_countries(match.group(1))
        for part in re.split(r"\s*(?:,|/|\bor\b|\band\b)\s*", match.group(1), flags=re.I):
            code = known_country(re.sub(r"^the\s+", "", part.strip(), flags=re.I))
            if code:
                codes.add(code)
        if codes:
            out.append(codes)
    return out


def location_fit(post: Posting, profile: MatchProfile) -> str:
    locations = [x.strip() for x in post.locations if x.strip()]
    joined = " ; ".join(locations)
    countries = {c for x in post.countries if (c := known_country(x))}
    workplace = (post.workplace_type or "").lower()
    worldwide = any(_contains(joined, x) for x in ("worldwide", "anywhere in the world"))
    remote = workplace == "remote" or any(_contains(x, "remote") for x in locations) or (
        not workplace and worldwide)
    explicit_target = any(_contains(joined, city) for city in profile.locations)
    # An explicit title restriction (not a generic country mention) is
    # secondary evidence; conflicting official office data remains uncertain.
    title_restriction = re.search(
        r"\bremote\s*(?:(?:(?:eligible|based)\s+in|in|within|from)\s+|[-–—:]\s*)([^()|;]+?)(?:\s*[)|;]|$)",
        post.title, re.I)
    title_countries = _location_countries(title_restriction.group(1)) if title_restriction else set()
    if title_restriction:
        title_country = known_country(title_restriction.group(1))
        if title_country in _COUNTRY_ALIASES or title_country == profile.country:
            title_countries.add(title_country)
        if title_countries or any(_contains(title_restriction.group(1), x)
                                  for x in ("worldwide", "anywhere in the world", "global")):
            remote = True
        if title_countries and profile.country not in title_countries:
            return "unknown" if explicit_target or profile.country in countries or profile.country in _location_countries(joined) else "mismatch"
    # A conflicting explicit country may refer to a different office;
    # the public ATS fields are not always linked precisely to each city.
    if explicit_target and countries and profile.country not in countries:
        return "unknown"
    country_names = _COUNTRY_ALIASES.get(profile.country, (profile.country.lower(),))
    country_explicit = profile.country in countries or any(
        _contains(joined, name) for name in country_names if len(name) > 2)
    if remote:
        if not profile.allow_remote_in_country:
            return "mismatch"
        if workplace in {"hybrid", "onsite", "on-site", "on site", "in-office"}:
            return "unknown"
        labels = _location_countries(joined)
        label_or_title = joined + " ; " + (post.title if _contains(post.title, "remote") else "")
        for name in country_names:
            if len(name) > 2:
                exclusion = re.compile(r"\b(?:except|excluding|outside(?: of)?|not available in)\s+(?:the\s+)?"
                                       + re.escape(name) + r"(?!\w)", re.I)
                if exclusion.search(label_or_title):
                    return "mismatch"
                for match in exclusion.finditer(post.description):
                    context = post.description[max(0, match.start()-80):match.end()+40]
                    if re.search(r"\b(?:remote|work from|applicants|candidates|residents)\b", context, re.I):
                        return "mismatch"
        # Broad regional labels like APAC don't by themselves confirm India.
        foreign_region = profile.country == "IN" and any(_contains(joined, x) for x in (
            "europe", "european union", "emea", "north america", "latin america", "latam", "EU"))
        # Official structured fields and mandatory residence clauses can be
        # inconsistent. Prefer manual review over a falsely eligible match.
        eligibility_groups = [x for x in (countries, labels, title_countries) if x]
        eligibility_groups.extend(_residence_requirements(post.description))
        foreign_region = foreign_region or (profile.country == "IN" and
                                             bool(_FOREIGN_REGION_RESIDENCE.search(post.description)))
        allows = any(profile.country in group for group in eligibility_groups) or explicit_target
        restricts = any(profile.country not in group for group in eligibility_groups)
        if restricts:
            return "unknown" if allows else "mismatch"
        if foreign_region:
            return "unknown" if allows else "mismatch"
        explicit_global = worldwide or _contains(joined, "global") or (
            title_restriction is not None and any(_contains(title_restriction.group(1), x)
                for x in ("worldwide", "anywhere in the world", "global")))
        if allows or country_explicit or explicit_global:
            return "match"
        return "unknown"
    if explicit_target:
        return "match"
    if countries and profile.country not in countries:
        return "mismatch"
    if not locations or all(x.lower() in {"unknown", "unspecified", "multiple locations", "apac", "asia", "flexible", "global"} for x in locations):
        return "unknown"
    if country_explicit and all(known_country(x) == profile.country for x in locations):
        return "unknown"  # India alone is not a confirmed desired office.
    if country_explicit and not any(_contains(joined, city) for city in profile.locations):
        if any(_contains(joined, city) for city in ("Pune", "Hyderabad", "Mumbai", "Delhi", "Gurugram",
                                                    "Gurgaon", "Noida", "Kolkata", "Ahmedabad", "Kochi")):
            return "mismatch"
        # Country-only or broad office data should not be turned into a false rejection.
        return "unknown"
    return "mismatch"


YEARS = re.compile(r"(?<![\w.])(?P<minimum>\d{1,2}(?:\.\d+)?)\s*"
                   r"(?:(?:[-–—]|to)\s*(?P<maximum>\d{1,2}(?:\.\d+)?)\s*|\+\s*)?"
                   r"(?:years?|yrs?)\b", re.I)
GENERAL_EXPERIENCE = re.compile(r"\b(?:software|backend|back-end|full-stack|full stack)\s+(?:engineering|development|developer|engineer|experience)"
                                r"|\b(?:professional|industry|relevant|work|commercial|overall)\s+(?:coding\s+)?experience\b"
                                r"|\bexperience\s+(?:in|as)\s+(?:(?:a|the)\s+)?(?:software|backend|back-end|full-stack|full stack|position offered)\b",
                                re.I)
ROLE_SPECIFIC_EXPERIENCE = re.compile(
    r"experience\s+(?:(?:in|with)\s+|working\s+in\s+)"
    r"(?:java|python|c\+\+|c#|golang|go|javascript|typescript|ruby|rust|kotlin|scala|swift|php|\.net)"
    r"\s+(?:(?:application\s+|software\s+)?(?:development|engineering|programming)|full[ -]stack|with\s+(?:solid\s+)?full[ -]stack\s+experience)\b"
    r"|(?:experience\s+(?:in|with)\s+)?(?:data engineering|mobile engineering|medical coding)\b"
    r"|(?:of\s+)?(?:experience\s+)?(?:in\s+(?:a\s+)?)?(?:salesforce (?:developer|administrator)|shopify development)\b"
    r"|experience\s+in\s+(?:at least one\s+)?back[ -]?end (?:programming\s+)?language\b"
    r"|required\s+in\s+ai[ /-]+ml[ /-]*ops\b", re.I)
ON_JOB_EXPERIENCE = re.compile(r"(?:on[ -]the[ -]job\s+experience|experience\s+(?:in\s+)?(?:the\s+)?(?:shipping|building|developing|delivering)\s+(?:enterprise\s+)?software)\b", re.I)
LEVEL_LABEL = re.compile(r"\b(junior|entry[ -]level|mid[ -]level|senior|staff|principal|lead)\s*:", re.I)
PAREN_LEVEL_LABEL = re.compile(r"\byears?\s*\((junior|entry[ -]level|mid[ -]level|senior|staff|principal|lead)\)", re.I)
PREFERENCE = re.compile(r"\b(?:preferred|preferably|recommended|nice to have|bonus|desirable|a plus|ideally)\b", re.I)
ROLE_SECTION = re.compile(
    r"(?:job description|job summary|job overview|job details|about (?:the|this) (?:role|job|position)|"
    r"(?:role|position) (?:overview|summary|description|details)|your role|the role|"
    r"(?:key |job )?responsibilities|what you(?:'ll|’ll| will) do|what (?:you|we) bring|"
    r"what we(?:'re|’re| are) looking for|the opportunity)", re.I)
HIRING_INTRO = re.compile(
    r"^\s*(?:we(?:'re|’re| are) (?:looking for|seeking|hiring)|"
    r"we (?:seek|are recruiting)|the ideal candidate (?:has|will have|should have))\b", re.I)
SHARED_LEVEL_REQUIREMENT = re.compile(
    r"(?<![\w.])(?P<senior>[0-9]{1,2})\+?\s+years?\s*\(senior\)\s*/\s*"
    r"(?P<staff>[0-9]{1,2})\+?\s+years?\s*\(staff\)\s+of\s+"
    r"(?:backend|back-end|software|full[ -]stack)\s+(?:engineering|development)\s+experience\b", re.I)


def _normalize_requirement_text(description: str) -> str:
    # Repair only the common UTF-8/Windows-1252 dash corruption observed in
    # exported descriptions; do not re-encode the whole text.
    return description.replace("â€“", "–").replace("â€”", "—").replace("−", "–")


def extract_experience(description: str) -> list[dict]:
    """Extract general and explicitly role-specific experience evidence.

    A programming-language development requirement is reported separately;
    unrelated tool usage, company history and optional qualifications do not
    become an overall required minimum.
    """
    evidence: list[dict] = []
    section = ""
    for line in _normalize_requirement_text(description).splitlines():
        low = line.strip().lower().strip(":# -")
        if len(low) < 75 and not YEARS.search(low):
            if re.fullmatch(r"(?:preferred|desired|bonus|nice.to.have)(?:\s+\w+){0,5}", low):
                section = "preferred"
            elif re.fullmatch(r"(?:requirements|qualifications|required|minimum|what you.ll need|experience you.ll need|who you are|what we require)(?:\s+\w+){0,5}", low):
                section = "required"
            elif ROLE_SECTION.fullmatch(low):
                section = "required"
            elif re.fullmatch(r"(?:about us|about the company|benefits|perks|what we offer)(?:\s+\w+){0,5}", low):
                section = "other"
        if section == "other":
            # Some ATS descriptions concatenate company marketing and the job
            # overview without a heading. A clear hiring introduction can
            # start a new job section; company history itself remains ignored.
            if HIRING_INTRO.match(line) and re.search(r"\b(?:software|backend|engineer|developer|candidate)\b", line[:160], re.I):
                section = "required"
            else:
                continue
        shared = SHARED_LEVEL_REQUIREMENT.search(line)
        if shared and not re.search(r"\bor\b", line, re.I):
            # Two explicitly labeled minima with one common occupational
            # requirement establish a floor, not the highest seniority level.
            floor = min(int(shared.group("senior")), int(shared.group("staff")))
            ceiling = max(int(shared.group("senior")), int(shared.group("staff")))
            if ceiling <= 50:
                kind = "preferred" if section == "preferred" or PREFERENCE.search(line) else "required_or_stated"
                evidence.append({"minimum_years": float(floor), "maximum_years": None,
                                 "kind": kind, "evidence": line.strip()[:240]})
                continue
        for match in YEARS.finditer(line):
            before = line[max(0, match.start()-75):match.start()]
            after = line[match.end():match.end()+100]
            context = (before + match.group() + after).strip()
            # A numeric duration is not automatically an experience requirement.
            after_experience = re.sub(r"^[\s'’.,-]+", "", after)
            after_experience = re.split(r"[.;!?](?:\s|$)", after_experience, maxsplit=1)[0].strip()
            after_experience = re.sub(r"^(?:of\s+)?(?:(?:hands.on|relevant|professional|practical|commercial|full.time)\s+)*",
                                      "", after_experience, flags=re.I)
            explicit_prefix = re.search(r"\b(?:experience|experience required|years of experience)\s*[:=]\s*$", before, re.I)
            general = GENERAL_EXPERIENCE.match(after_experience)
            generic = re.match(r"experience(?:\s*[,]|\s*$)", after_experience, re.I)
            explicit_position = re.match(r"(?:of\s+)?experience\s+in\s+the\s+position\s+offered", after_experience, re.I)
            role_specific = ROLE_SPECIFIC_EXPERIENCE.match(after_experience)
            on_job = ON_JOB_EXPERIENCE.match(after_experience)
            if not (explicit_prefix or general or generic or explicit_position or role_specific or on_job):
                continue
            if re.search(r"\b(?:our company|we have|founded|our team has|company has|founders? have)\b", before, re.I):
                continue
            minimum = float(match.group("minimum"))
            maximum = float(match.group("maximum")) if match.group("maximum") else None
            if minimum > 50 or (maximum is not None and (maximum < minimum or maximum > 50)):
                continue
            # Bound optional language to the numeric requirement itself. A
            # later ", ideally with Java" describes a skill preference, not
            # an optional overall years requirement.
            prefix_clause = re.split(r"[,;.!?](?:\s|$)", before)[-1]
            suffix_clause = re.split(r"[,;.!?](?:\s|$)", after_experience, maxsplit=1)[0]
            preferred = section == "preferred" or bool(PREFERENCE.search(prefix_clause) or PREFERENCE.search(suffix_clause))
            kind = "preferred" if preferred else "role_specific" if role_specific else "required_or_stated"
            rec = {"minimum_years": minimum, "maximum_years": maximum,
                   "kind": kind, "evidence": context[:240]}
            if rec not in evidence:
                evidence.append(rec)
    return evidence[:20]


def ambiguous_experience(description: str) -> bool:
    """Do not collapse distinct advertised levels or alternative paths."""
    description = _normalize_requirement_text(description)
    # The compact senior/staff expression has one shared experience floor.
    # If there are other advertised levels, do not assume that floor applies
    # to every path.
    shared_count = len(list(SHARED_LEVEL_REQUIREMENT.finditer(description)))
    other_text = SHARED_LEVEL_REQUIREMENT.sub("", description)
    levels = {m.group(1).lower() for pattern in (LEVEL_LABEL, PAREN_LEVEL_LABEL)
              for m in pattern.finditer(other_text)}
    if len(levels) > 1 or (shared_count and levels) or shared_count > 1:
        return True
    for line in description.splitlines():
        matches = list(YEARS.finditer(line))
        if len(matches) > 1 and any(re.search(r"\bor\b", line[a.end():b.start()], re.I)
                                    for a, b in zip(matches, matches[1:])):
            return True
    return False


def skill_hits(description: str, preferred: tuple[str, ...]) -> list[str]:
    hits = []
    for skill in preferred:
        if skill.lower() in {"rest api", "rest apis"}:
            matched = re.search(r"\brest(?:ful)?\s+apis?\b", description, re.I)
        else:
            matched = _contains(description, skill)
        if matched:
            hits.append(skill)
    return hits


def assess(post: Posting, profile: MatchProfile) -> dict:
    role = role_fit(post.title, post.description)
    location = location_fit(post, profile)
    evidence = extract_experience(post.description)
    mins = [e["minimum_years"] for e in evidence if e["kind"] == "required_or_stated"]
    role_mins = [e["minimum_years"] for e in evidence if e["kind"] == "role_specific"]
    ambiguous = ambiguous_experience(post.description)
    minimum = max(mins) if mins and not ambiguous else None
    role_minimum = max(role_mins) if role_mins and not ambiguous else None
    if minimum is None:
        exp = "unknown"
    elif minimum <= profile.experience_years:
        exp = "match"
    elif minimum <= profile.experience_years + profile.stretch_years:
        exp = "stretch"
    else:
        exp = "mismatch"
    hits = skill_hits(post.description, profile.preferred_skills)
    reasons = []
    hard_mismatch = False
    if role == "mismatch":
        hard_mismatch = True
        reasons.append("Title indicates a senior or non-target role")
    elif role != "match":
        reasons.append("Target role not established by title")
    if location == "mismatch":
        hard_mismatch = True
        reasons.append("Published location is outside the selected locations")
    elif location != "match":
        reasons.append("Preferred location or remote-country eligibility not established")
    if role_minimum is not None and role_minimum > profile.experience_years + profile.stretch_years:
        hard_mismatch = True
        reasons.append(f"Stated role-specific minimum ({role_minimum:g} years) exceeds your configured total experience range")
    elif role_minimum is not None and role_minimum > profile.experience_years:
        reasons.append(f"Stated role-specific minimum ({role_minimum:g} years) is a stretch")
    elif role_minimum is not None:
        reasons.append(f"Stated role-specific minimum ({role_minimum:g} years) needs role-specific verification")
    if ambiguous:
        reasons.append("Multiple qualification levels or alternative experience paths require manual review")
    elif exp == "mismatch":
        hard_mismatch = True
        reasons.append(f"Stated overall minimum experience ({minimum:g} years) exceeds your configured range")
    elif exp == "stretch":
        reasons.append(f"Stated overall minimum ({minimum:g} years) is a stretch")
    elif exp == "unknown":
        reasons.append("Overall years of required experience not confidently extracted")
    if post.employment_type and re.search(r"\b(?:intern|internship|part[ -]?time|temporary)\b", post.employment_type, re.I):
        hard_mismatch = True
        reasons.append("Employment type is outside full-time target")
    elif post.employment_type and re.search(r"\b(?:contract|contractor)\b", post.employment_type, re.I):
        reasons.append("Contract role needs manual review")
    if not post.description:
        reasons.append("No usable official job description")
    elif profile.preferred_skills and not hits:
        reasons.append("No configured preferred skill found in official description")
    if hard_mismatch:
        decision = "filtered"
    elif reasons:
        decision = "review"
    else:
        decision = "recommended"
        reasons.append("Title, published location, extracted experience and preferred skills match configured rules")
    review_category = None
    if decision == "review":
        review_category = "stretch_only" if exp == "stretch" and len(reasons) == 1 else (
            "stretch_and_uncertain" if exp == "stretch" or (role_minimum is not None and role_minimum > profile.experience_years)
            else "uncertain")
    return {"decision": decision, "reasons": reasons, "role_fit": role,
            "location_fit": location, "experience_fit": exp, "minimum_experience_years": minimum,
            "minimum_role_experience_years": role_minimum, "experience_ambiguous": ambiguous,
            "experience_evidence": evidence, "matched_skills": hits, "review_category": review_category}
