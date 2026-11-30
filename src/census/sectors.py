"""Per-origin q4 rows -> sector and country-TLD counts. Counts only: no hostnames.

The input is the per-origin desktop query (`sql/q4_latest_ips.sql`): root pages that send a
PageSpeed header. Its host names are read here and never written out.

Sector classes come from the domain name alone:

- public    : the gTLDs .gov, .mil and .int; a second level under a country TLD that the
              ICANN section of the Public Suffix List lists as a registry rule and whose label
              is a government or military one (gov.<cc>, go.<cc>, gob.<cc>, mil.<cc>, ...);
              state.<st>.us, lib.<st>.us and cc.<st>.us; and four named government domains.
- education : the gTLD .edu; a registry-rule second level with an education label
              (edu.<cc>, ac.<cc>, sch.<cc>, ...); and k12.<st>.us.
- other     : everything else.

A domain shows which registry policy the name falls under, not which organisation runs the site.
"""

from __future__ import annotations

import csv
import hashlib
import json
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from census.buckets import bucket_for, canonical_version

PSL_COMMIT = "a41d76414645d0089818616ea680f45238f35c83"
PSL_SOURCE = f"https://raw.githubusercontent.com/publicsuffix/list/{PSL_COMMIT}/public_suffix_list.dat"
PSL_SHA256 = "09b3c047888590d40e413a2e8a80beeb7a482c3c3b17be93d70210bcfec5a6c4"
PSL_FILE = "public_suffix_list.dat"

EU27: frozenset[str] = frozenset(
    {
        "at", "be", "bg", "hr", "cy", "cz", "dk", "ee", "fi", "fr", "de", "gr", "hu", "ie",
        "it", "lv", "lt", "lu", "mt", "nl", "pl", "pt", "ro", "sk", "si", "es", "se",
    }
)
PUBLIC_GTLDS: frozenset[str] = frozenset({"gov", "mil", "int"})
EDUCATION_GTLDS: frozenset[str] = frozenset({"edu"})
GOV_LABELS: frozenset[str] = frozenset(
    {"gov", "gob", "go", "govt", "gouv", "gv", "gub", "gc", "gok", "government", "gouvern"}
)
MIL_LABELS: frozenset[str] = frozenset({"mil"})
EDU_LABELS: frozenset[str] = frozenset({"edu", "ac", "sch", "k12", "school", "schools"})
US_PUBLIC_LABELS: frozenset[str] = frozenset({"state", "lib", "cc"})
US_EDU_LABELS: frozenset[str] = frozenset({"k12"})
GOV_DOMAINS: tuple[str, ...] = ("europa.eu", "bund.de", "admin.ch", "nic.in")

SECTORS: tuple[str, ...] = ("public", "education", "other")
SUBSETS: tuple[str, ...] = ("all", "version-reporting", "unsupported", "v1.13.35.2")
FIELDS: tuple[str, ...] = (
    "breakdown",
    "key",
    "subset",
    "origins",
    "registrable_domains",
    "country_tlds",
)


@dataclass(frozen=True)
class SuffixList:
    rules: frozenset[str]
    wildcards: frozenset[str]
    exceptions: frozenset[str]


def parse_psl(text: str) -> SuffixList:
    """The ICANN section of the Public Suffix List; the private section is ignored."""
    rules: set[str] = set()
    wild: set[str] = set()
    exc: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("// ===END ICANN"):
            break
        if not line or line.startswith("//"):
            continue
        if line.startswith("!"):
            exc.add(line[1:])
        elif line.startswith("*."):
            wild.add(line[2:])
        else:
            rules.add(line.encode("idna").decode())
    return SuffixList(frozenset(rules), frozenset(wild), frozenset(exc))


def public_suffix(labels: list[str], psl: SuffixList) -> str:
    """The longest matching ICANN public suffix; the top label when no rule matches."""
    for i in range(len(labels)):
        s = ".".join(labels[i:])
        if s in psl.exceptions:
            return ".".join(labels[i + 1 :])
        if s in psl.rules:
            return s
        if i + 1 < len(labels) and ".".join(labels[i + 1 :]) in psl.wildcards:
            return s
    return labels[-1]


def host_of(root_page: str) -> str:
    return root_page.split("/")[2].split(":")[0].lower().rstrip(".")


def registrable_domain(host: str, psl: SuffixList) -> str:
    labels = host.split(".")
    n = len(public_suffix(labels, psl).split(".")) + 1
    return ".".join(labels[-n:])


def classify(host: str, psl: SuffixList) -> str:
    labels = host.split(".")
    tld = labels[-1]
    if tld in PUBLIC_GTLDS:
        return "public"
    if tld in EDUCATION_GTLDS:
        return "education"
    if len(tld) == 2 and len(labels) >= 3:
        second = labels[-2]
        # Only a second level the registry defines counts; "gov.example.de" does not.
        if f"{second}.{tld}" in psl.rules:
            if second in GOV_LABELS or second in MIL_LABELS:
                return "public"
            if second in EDU_LABELS:
                return "education"
        if tld == "us" and len(labels) >= 4:
            if labels[-3] in US_EDU_LABELS:
                return "education"
            if labels[-3] in US_PUBLIC_LABELS:
                return "public"
    for d in GOV_DOMAINS:
        if host == d or host.endswith("." + d):
            return "public"
    return "other"


def subsets_for(ps_value: str) -> list[str]:
    bucket = bucket_for(ps_value)
    out = ["all"]
    if bucket != "hidden":
        out.append("version-reporting")
    if bucket in ("google-era", "incubator-era"):
        out.append("unsupported")
    if canonical_version(ps_value) == "1.13.35.2":
        out.append("v1.13.35.2")
    return out


def is_country_tld(tld: str) -> bool:
    """A two-letter TLD other than .eu, which is a region, not a country."""
    return len(tld) == 2 and tld != "eu"


def _groups(tld: str, sector: str) -> list[tuple[str, str]]:
    g = [("total", "all"), ("sector", sector)]
    if sector != "other":
        g.append(("sector", "public+education"))
        g.append(("sector_tld", f"{sector}:{tld}"))
    if is_country_tld(tld):
        g.append(("country_tld", tld))
    if tld in EU27:
        g.append(("eu", "eu27-country-tlds"))
    if tld == "eu":
        g.append(("eu", "eu-tld"))
    if tld in EU27 or tld == "eu":
        g.append(("eu", "eu27-country-tlds+eu-tld"))
        if sector != "other":
            g.append(("eu", f"{sector}:eu27-country-tlds+eu-tld"))
    return g


def build_sectors(rows: list[dict[str, str]], psl: SuffixList) -> list[dict[str, str]]:
    origins: dict[tuple[str, str, str], int] = defaultdict(int)
    domains: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    ccs: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for r in rows:
        host = host_of(r["root_page"])
        tld = host.split(".")[-1]
        site = registrable_domain(host, psl)
        sector = classify(host, psl)
        for subset in subsets_for(r["ps_value"]):
            for breakdown, key in _groups(tld, sector):
                k = (breakdown, key, subset)
                origins[k] += 1
                domains[k].add(site)
                if is_country_tld(tld):
                    ccs[k].add(tld)
    # Fixed rows are always present, so a reader finds a zero rather than a gap.
    fixed = [("total", "all")] + [("sector", s) for s in (*SECTORS, "public+education")]
    fixed += [
        ("eu", k)
        for k in (
            "eu27-country-tlds",
            "eu-tld",
            "eu27-country-tlds+eu-tld",
            "public:eu27-country-tlds+eu-tld",
            "education:eu27-country-tlds+eu-tld",
        )
    ]
    keys = set(fixed) | {(b, k) for (b, k, _) in origins}
    order = {"total": 0, "sector": 1, "eu": 2, "sector_tld": 3, "country_tld": 4}
    out = []
    for breakdown, key in sorted(keys, key=lambda bk: (order[bk[0]], bk[1])):
        for subset in SUBSETS:
            k = (breakdown, key, subset)
            out.append(
                {
                    "breakdown": breakdown,
                    "key": key,
                    "subset": subset,
                    "origins": str(origins.get(k, 0)),
                    "registrable_domains": str(len(domains.get(k, ()))),
                    "country_tlds": str(len(ccs.get(k, ()))),
                }
            )
    return out


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_psl(work: Path) -> Path:
    """The pinned Public Suffix List in `work`, downloaded once and checked by hash."""
    path = work / PSL_FILE
    if not path.exists():
        work.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(PSL_SOURCE, timeout=60) as resp:
            path.write_bytes(resp.read())
    return path


def load_psl(path: Path) -> SuffixList:
    digest = _sha256(path)
    if digest != PSL_SHA256:
        raise ValueError(
            f"{path}: sha256 {digest} is not the pinned Public Suffix List ({PSL_SHA256}, "
            f"commit {PSL_COMMIT})"
        )
    return parse_psl(path.read_text(encoding="utf-8"))


def write_outputs(date: str, out_dir: Path, rows: list[dict[str, str]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "sectors.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(FIELDS), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    doc = {
        "crawl_date": date,
        "basis": "desktop root pages that send a PageSpeed header (sql/q4_latest_ips.sql)",
        "public_suffix_list": {"source": PSL_SOURCE, "commit": PSL_COMMIT, "sha256": PSL_SHA256},
        "subsets": {
            "all": "every header-sending origin",
            "version-reporting": "the header carries a module version (bucket not hidden)",
            "unsupported": "google-era and incubator-era buckets",
            "v1.13.35.2": "version 1.13.35.2, the last Google release, any suffix",
        },
        "tables": {"sectors": rows},
    }
    (out_dir / "sectors.json").write_text(
        json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def run(date: str, q4_csv: Path, psl_path: Path, out_dir: Path) -> list[dict[str, str]]:
    with q4_csv.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    out = build_sectors(rows, load_psl(psl_path))
    write_outputs(date, out_dir, out)
    return out
