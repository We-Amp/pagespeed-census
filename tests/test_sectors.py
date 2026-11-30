import csv
from pathlib import Path

import pytest

from census import cli, guard
from census import sectors as sx

FIXTURE = Path(__file__).parent / "fixtures" / "psl_mini.dat"


@pytest.fixture(scope="module")
def psl():
    return sx.parse_psl(FIXTURE.read_text())


def _row(host: str, value: str) -> dict[str, str]:
    return {"root_page": f"https://{host}/", "ps_value": value, "ip_addr": "", "ip_addr_alt": ""}


def test_parse_psl_reads_the_icann_section_only(psl):
    assert "gov.uk" in psl.rules and "k12.ca.us" in psl.rules
    assert "ck" in psl.wildcards and "www.ck" in psl.exceptions
    assert "gov.zz" not in psl.rules and "blogspot.com" not in psl.rules


@pytest.mark.parametrize(
    ("host", "domain"),
    [
        ("www.example.com", "example.com"),
        ("a.b.example.co.uk", "example.co.uk"),
        ("example.co.uk", "example.co.uk"),
        ("www.foo.ck", "www.foo.ck"),  # wildcard: foo.ck is a public suffix
        ("www.ck", "www.ck"),  # exception: www.ck is registrable
        ("x.example.blogspot.com", "blogspot.com"),  # private section ignored
        ("host.example.nosuchtld", "example.nosuchtld"),
    ],
)
def test_registrable_domain(psl, host, domain):
    assert sx.registrable_domain(host, psl) == domain


@pytest.mark.parametrize(
    ("host", "sector"),
    [
        ("www.example.gov", "public"),
        ("www.example.mil", "public"),
        ("www.example.int", "public"),
        ("www.example.edu", "education"),
        ("dept.example.gov.uk", "public"),
        ("www.example.gov.br", "public"),
        ("www.example.mil.br", "public"),
        ("www.example.ac.uk", "education"),
        ("www.example.sch.uk", "education"),
        ("www.example.edu.br", "education"),
        ("district.k12.ca.us", "education"),
        ("office.state.ca.us", "public"),
        ("www.example.bund.de", "public"),
        ("europa.eu", "public"),
        # A government-looking second level that is not a registry rule does not count.
        ("www.example.gov.zz", "other"),
        ("gov.example.de", "other"),
        ("www.example.co.uk", "other"),
        ("www.example.com", "other"),
        ("notbund.de", "other"),
    ],
)
def test_classify(psl, host, sector):
    assert sx.classify(host, psl) == sector


def test_host_of_strips_port_case_and_trailing_dot():
    assert sx.host_of("https://WWW.Example.COM.:8443/") == "www.example.com"


@pytest.mark.parametrize(
    ("value", "subsets"),
    [
        ("1.13.35.2-0", ["all", "version-reporting", "unsupported", "v1.13.35.2"]),
        ("1.14.36.1-0", ["all", "version-reporting", "unsupported"]),
        ("1.15.0.0-8917", ["all", "version-reporting", "unsupported"]),
        ("1.15.0+r19", ["all", "version-reporting"]),
        ("on", ["all"]),
        ("", ["all"]),
    ],
)
def test_subsets_for(value, subsets):
    assert sx.subsets_for(value) == subsets


ROWS = [
    _row("a.example.gov.uk", "1.13.35.2-0"),
    _row("b.example.gov.uk", "1.13.35.2-0"),  # same registrable domain
    _row("www.example.ac.uk", "1.14.36.1-0"),
    _row("www.example.gov.br", "1.15.0"),
    _row("www.example.edu", "1.11.33.5-0"),
    _row("www.example.de", "1.13.35.2-0"),
    _row("www.example.fr", "on"),
    _row("www.example.eu", "1.12.34.3-0"),
    _row("www.example.com", "1.13.35.2-0"),
]


def _index(rows):
    return {(r["breakdown"], r["key"], r["subset"]): r for r in rows}


def test_build_sectors_counts(psl):
    by = _index(sx.build_sectors(ROWS, psl))

    def get(b, k, s):
        r = by[(b, k, s)]
        return int(r["origins"]), int(r["registrable_domains"]), int(r["country_tlds"])

    assert get("total", "all", "all") == (9, 8, 4)
    assert get("sector", "public", "all") == (3, 2, 2)
    assert get("sector", "public", "unsupported") == (2, 1, 1)
    assert get("sector", "education", "unsupported") == (2, 2, 1)  # .edu is not a country TLD
    assert get("sector", "public+education", "unsupported") == (4, 3, 1)
    assert get("sector", "public+education", "v1.13.35.2") == (2, 1, 1)
    assert get("sector", "public+education", "version-reporting") == (5, 4, 2)
    assert get("sector", "other", "all") == (4, 4, 2)
    assert get("eu", "eu27-country-tlds", "all") == (2, 2, 2)
    assert get("eu", "eu27-country-tlds", "unsupported") == (1, 1, 1)
    assert get("eu", "eu-tld", "unsupported") == (1, 1, 0)  # .eu is a region, not a country
    assert get("eu", "eu27-country-tlds+eu-tld", "unsupported") == (2, 2, 1)
    assert get("country_tld", "uk", "all") == (3, 2, 1)
    assert get("sector_tld", "public:uk", "all") == (2, 1, 1)
    assert get("sector_tld", "education:edu", "all") == (1, 1, 0)
    assert ("country_tld", "eu", "all") not in by
    assert ("country_tld", "com", "all") not in by


def test_build_sectors_keeps_zero_rows_and_every_subset(psl):
    by = _index(sx.build_sectors([_row("www.example.com", "on")], psl))
    assert by[("sector", "public", "unsupported")]["origins"] == "0"
    assert by[("eu", "eu27-country-tlds+eu-tld", "all")]["registrable_domains"] == "0"
    keys = {(b, k) for (b, k, _) in by}
    assert all((b, k, s) in by for (b, k) in keys for s in sx.SUBSETS)


def test_load_psl_refuses_an_unpinned_file():
    with pytest.raises(ValueError, match="pinned"):
        sx.load_psl(FIXTURE)


def test_cli_writes_counts_only_and_passes_the_guard(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sx, "PSL_SHA256", sx._sha256(FIXTURE))
    work = tmp_path / "work" / "2026-09-01"
    work.mkdir(parents=True)
    with (work / "q4.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["root_page", "ps_value", "ip_addr", "ip_addr_alt"])
        w.writeheader()
        for r in ROWS:
            w.writerow({**r, "ip_addr": "192.0.2.1", "ip_addr_alt": "[2001:db8::1]"})
    assert cli.main(["sectors", "--date", "2026-09-01", "--psl", str(FIXTURE)]) == 0
    out = tmp_path / "data" / "2026-09-01"
    published = [out / "sectors.csv", out / "sectors.json"]
    assert guard.scan(published) == []
    text = "".join(p.read_text() for p in published)
    assert "example" not in text and "192.0.2.1" not in text and "2001:db8" not in text
    with (out / "sectors.csv").open(newline="") as fh:
        assert tuple(csv.DictReader(fh).fieldnames) == sx.FIELDS


def test_cli_sectors_needs_q4(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["sectors", "--date", "2026-09-01", "--psl", str(FIXTURE)]) == 1
    assert "q4.csv" in capsys.readouterr().err
