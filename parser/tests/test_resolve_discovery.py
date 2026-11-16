import httpx
import pytest
import respx
from leadradar_parser import CompanyRef, DiscoveryQuery, HttpClient
from leadradar_parser.discovery import discover
from leadradar_parser.errors import SourceRequestFailed
from leadradar_parser.resolve import detect_ats, extract_emails, extract_logo, extract_phones, resolve_company
from leadradar_parser.wikidata import API_URL, QLEVER_URL, SPARQL_URL, resolve_firmographics
from parser_helpers import fixture_json


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("https://boards.greenhouse.io/embed/job_board?for=acme&b=1", ("greenhouse", "acme", None, None)),
        (
            "https://job-boards.greenhouse.io/acme/jobs/1",
            ("greenhouse", "acme", "job-boards.greenhouse.io", None),
        ),
        ("https://jobs.eu.lever.co/acme/123", ("lever", "acme", "jobs.eu.lever.co", None)),
        (
            "https://dhl.wd1.myworkdayjobs.com/en-US/DPDHL_Careers/job/x",
            ("workday", "dhl", "dhl.wd1.myworkdayjobs.com", "DPDHL_Careers"),
        ),
        (
            "https://acme.wd3.myworkdayjobs.com/External",
            ("workday", "acme", "acme.wd3.myworkdayjobs.com", "External"),
        ),
        (
            "https://wd3.myworkdaysite.com/en-US/recruiting/acme/Careers",
            ("workday", "acme", "wd3.myworkdaysite.com", "Careers"),
        ),
        ("https://acme.jobs.personio.de/job/1", ("personio", "acme", "acme.jobs.personio.de", None)),
        ("https://acme.recruitee.com/o/dev", ("recruitee", "acme", "acme.recruitee.com", None)),
    ],
)
def test_ats_detection_patterns(content: str, expected: tuple) -> None:
    ats = detect_ats(content)
    assert ats is not None
    assert (ats.kind, ats.token, ats.host if expected[2] else None, ats.site) == expected


def test_ats_detection_ignores_workday_api_paths() -> None:
    ats = detect_ats("https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/External/jobs")
    assert ats is not None and ats.site == "External"


def sparql_router(firmographics: dict, websites: dict | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if "?item ?website WHERE" in query:
            return httpx.Response(200, json=websites or {"results": {"bindings": []}})
        return httpx.Response(200, json=firmographics)

    return handler


DHL_LOGO = "https://commons.wikimedia.org/wiki/Special:FilePath/DHL%20Group%20logo.svg"


@respx.mock
async def test_wikidata_firmographics_mapping(http: HttpClient) -> None:
    respx.get(API_URL).mock(return_value=httpx.Response(200, json={"search": [{"id": "Q157645"}]}))
    sparql = respx.get(SPARQL_URL).mock(side_effect=sparql_router(fixture_json("sparql_firmographics.json")))
    firmographics = await resolve_firmographics(CompanyRef(name="DHL Group", domain="dhl.com"), http)
    assert firmographics is not None
    assert firmographics.model_dump(exclude={"source"}) == {
        "legal_name": "DHL Group",
        "country_code": "DE",
        "hq_city": "Bonn",
        "industry_ids": ["logistics"],
        "employees": 594879,
        "revenue_eur": 81758000000,
        "founded": 1995,
        "lei": "529900PHEJFM2VNSTN51",
        "wikidata_qid": "Q157645",
        "crunchbase_id": "deutsche-post-dhl",
        "ceo": "Tobias Meyer",
        "logo_url": f"{DHL_LOGO}?width=256",
    }
    query = sparql.calls[0].request.url.params["query"]
    assert "wd:Q4916" in query and "GROUP BY ?item ?itemLabel" in query and "pq:P582" in query


@respx.mock
async def test_wikidata_homonym_is_resolved_by_domain(http: HttpClient) -> None:
    respx.get(API_URL).mock(
        return_value=httpx.Response(200, json={"search": [{"id": "Q13191"}, {"id": "Q1431486"}]})
    )
    websites = {
        "results": {
            "bindings": [
                {
                    "item": {"value": "http://www.wikidata.org/entity/Q13191"},
                    "website": {"value": "https://example.org/fruit"},
                },
                {
                    "item": {"value": "http://www.wikidata.org/entity/Q1431486"},
                    "website": {"value": "https://www.orange.com/en"},
                },
            ]
        }
    }
    sparql = respx.get(SPARQL_URL).mock(side_effect=sparql_router({"results": {"bindings": [{}]}}, websites))
    firmographics = await resolve_firmographics(CompanyRef(name="Orange", domain="orange.com"), http)
    assert firmographics is not None and firmographics.wikidata_qid == "Q1431486"
    assert "wd:Q1431486" in sparql.calls[-1].request.url.params["query"]


@respx.mock
async def test_discovery_queries_each_industry_qid_and_merges(http: HttpClient) -> None:
    def row(qid: str, website: str, employees: str | None) -> dict:
        data = {
            "item": {"value": f"http://www.wikidata.org/entity/{qid}"},
            "itemLabel": {"value": f"Company {qid}"},
            "website": {"value": website},
            "cc": {"value": "DE"},
        }
        if qid == "Q1":
            data["logo"] = {"value": "http://commons.wikimedia.org/wiki/Special:FilePath/One.svg"}
        if employees:
            data["employees"] = {"value": employees}
        return data

    answers = {
        # logistics, P452 wd:Q177777
        "wdt:P452 wd:Q177777": [
            row("Q1", "https://www.one.example/", "9000"),
            row("Q1", "https://one-alt.example/", "9000"),  # same company, second website
            row("Q2", "https://two.example", None),  # unknown size is kept
            row("Q3", "https://skip.example", "7000"),  # excluded domain
            row("Q4", "https://small.example", "100"),  # below employees_min
        ],
        # airlines class via P31: Q1 is also an airline → industries merged
        "wdt:P31 wd:Q46970": [
            row("Q1", "https://www.one.example/", "12000"),
            row("Q5", "https://air.example", "200000"),
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if "wd:Q651658" in query:
            return httpx.Response(503)  # one slow/broken industry must not lose the others
        rows = next((value for key, value in answers.items() if key in query), [])
        return httpx.Response(200, json={"results": {"bindings": rows}})

    sparql = respx.get(QLEVER_URL).mock(side_effect=handler)
    wdqs = respx.get(SPARQL_URL).mock(return_value=httpx.Response(503))  # fallback also down for Q651658
    query = DiscoveryQuery(
        countries=["de", "AT"],
        industries=["logistics", "airlines"],
        employees_min=5000,
        employees_max=150000,
        exclude_domains=["www.skip.example"],
        limit=10,
    )
    results = await discover(query, http=http)

    assert [(item.domain, item.wikidata_qid, item.employees) for item in results] == [
        ("one.example", "Q1", 12000),
        ("two.example", "Q2", None),
    ]  # Q5 dropped by employees_max, Q3 excluded, Q4 too small
    assert results[0].industry_ids == ["airlines", "logistics"]
    assert results[0].logo_url == "https://commons.wikimedia.org/wiki/Special:FilePath/One.svg?width=256"
    assert results[1].logo_url is None
    sent = [call.request.url.params["query"] for call in sparql.calls]
    assert all("VALUES ?country { wd:Q183 wd:Q40 }" in item for item in sent)
    assert any("wdt:P31 wd:Q46970" in item for item in sent)
    assert any("wdt:P452 wd:Q1757562" in item for item in sent)
    # WDQS is only the fallback: hit (with one HTTP retry) for the industry QLever failed on
    assert wdqs.called and all("wd:Q651658" in call.request.url.params["query"] for call in wdqs.calls)


@respx.mock
async def test_discovery_falls_back_to_wdqs_when_qlever_fails(http: HttpClient) -> None:
    respx.get(QLEVER_URL).mock(return_value=httpx.Response(502))
    row = {
        "item": {"value": "http://www.wikidata.org/entity/Q9"},
        "itemLabel": {"value": "Fallback Logistics"},
        "website": {"value": "https://fallback.example"},
        "cc": {"value": "DE"},
    }
    respx.get(SPARQL_URL).mock(return_value=httpx.Response(200, json={"results": {"bindings": [row]}}))
    [candidate] = await discover(
        DiscoveryQuery(countries=["DE"], industries=["logistics"], limit=5), http=http
    )
    assert candidate.domain == "fallback.example" and candidate.industry_ids == ["logistics"]


@respx.mock
async def test_discovery_raises_when_every_query_fails(http: HttpClient) -> None:
    respx.get(QLEVER_URL).mock(return_value=httpx.Response(503))
    respx.get(SPARQL_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(SourceRequestFailed):
        await discover(DiscoveryQuery(countries=["DE"], industries=["logistics"]), http=http)


async def test_discovery_unknown_taxonomy_makes_no_request(http: HttpClient) -> None:
    assert await discover(DiscoveryQuery(countries=["DE"], industries=["unknown"]), http=http) == []
    assert http.network_requests == 0


@respx.mock
async def test_resolve_detects_ats_on_careers_page_and_fills_firmographics(http: HttpClient) -> None:
    respx.get("https://example.com/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://example.com/en/careers").mock(
        return_value=httpx.Response(
            200, html="<iframe src='https://boards.greenhouse.io/embed/job_board?for=example'></iframe>"
        )
    )
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(
            200,
            html="""
        <a href='https://www.linkedin.com/company/example/jobs'>Jobs on LinkedIn</a>
        <a href='/en/careers'>Careers</a><a href='/en/newsroom'>Newsroom</a>""",
        )
    )
    respx.get(API_URL).mock(return_value=httpx.Response(200, json={"search": [{"id": "Q157645"}]}))
    respx.get(SPARQL_URL).mock(
        return_value=httpx.Response(200, json=fixture_json("sparql_firmographics.json"))
    )

    resolved = await resolve_company(CompanyRef(name="Example", domain="example.com"), http=http)

    assert resolved.careers_url == "https://example.com/en/careers"
    assert resolved.newsroom_url == "https://example.com/en/newsroom"
    assert resolved.ats is not None and (resolved.ats.kind, resolved.ats.token) == ("greenhouse", "example")
    assert resolved.country_code == "DE" and resolved.wikidata_qid == "Q157645"
    assert "ATS: greenhouse" in resolved.notes
    assert resolved.logo_url == f"{DHL_LOGO}?width=256"  # no icon on the site: the Wikidata logo
    assert resolved.resolved_at.utcoffset().total_seconds() == 0


@respx.mock
async def test_resolve_survives_unreachable_homepage(http: HttpClient) -> None:
    respx.get(url__startswith="https://example.com/").mock(side_effect=httpx.ConnectError("down"))
    respx.get(API_URL).mock(return_value=httpx.Response(200, json={"search": []}))
    gleif = respx.get("https://api.gleif.org/api/v1/lei-records").mock(return_value=httpx.Response(503))
    resolved = await resolve_company(CompanyRef(name="Example", domain="example.com"), http=http)
    assert gleif.called and "gleif unavailable" in resolved.notes
    assert resolved.firmographics is None and resolved.ats is None
    assert {"homepage unavailable", "careers not found", "wikidata entity not found"} <= set(resolved.notes)


def test_extract_emails_reads_mailto_obfuscated_and_cloudflare_addresses() -> None:
    encoded = "42" + bytes(b ^ 0x42 for b in b"sales@example.com").hex()
    page = f"""
        <a href='mailto:Info@Example.com?subject=Hi'>Write us</a>
        <p>Presse: presse(at)example(dot)com, Tel. 0228 123</p>
        <a href='/cdn-cgi/l/email-protection#{encoded}'>[email protected]</a>
        <img src='logo@2x.png'><a href='mailto:noreply@example.com'>x</a>
        <script>var e = "tracker@sentry.io";</script>"""
    assert extract_emails(page) == ["info@example.com", "sales@example.com", "presse@example.com"]


def test_extract_phones_reads_tel_links_and_labelled_numbers() -> None:
    page = """
        <a href='tel:+492281230'>Call us</a>
        <p>Telefon: +49 (0)228 123-0<br>Fax: +49 228 123-99<br>Phone +44 20 7946 0000</p>
        <p>Tel. 12-34</p><p>HRB 12345, founded 1999</p>
        <script>var tel = "Tel: 555 1234 567";</script>"""
    assert extract_phones(page) == ["+492281230", "+49 (0)228 123-0", "+44 20 7946 0000"]


@respx.mock
async def test_resolve_finds_linkedin_and_own_emails_on_contact_page(http: HttpClient) -> None:
    respx.get("https://example.com/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(
            200,
            html="""<link rel='icon' href='/favicon.ico'>
            <a href='https://de.linkedin.com/company/example-gmbh/posts?trk=x'>LinkedIn</a>
            <a href='/karriere'>Karriere</a><a href='/impressum'>Impressum</a>""",
        )
    )
    respx.get("https://example.com/impressum").mock(
        return_value=httpx.Response(
            200, html="E-Mail: kontakt@example.com<br>Tel.: +49 228 1234 0<br>Webdesign: hello@agency.io"
        )
    )
    respx.get("https://example.com/karriere").mock(return_value=httpx.Response(200, html="Jobs"))
    respx.get(API_URL).mock(return_value=httpx.Response(200, json={"search": []}))
    respx.get("https://api.gleif.org/api/v1/lei-records").mock(return_value=httpx.Response(503))

    resolved = await resolve_company(CompanyRef(name="Example", domain="example.com"), http=http)

    assert resolved.linkedin_url == "https://www.linkedin.com/company/example-gmbh"
    assert resolved.emails == ["kontakt@example.com"]
    assert resolved.phones == ["+49 228 1234 0"]
    assert resolved.logo_url == "https://example.com/favicon.ico"


def test_extract_logo_prefers_touch_icon_then_large_or_svg_icon_then_schema_org_logo() -> None:
    base = "https://www.example.com/en/"
    touch = "<link rel='apple-touch-icon' sizes='180x180' href='/apple-touch-icon.png'>"
    small = "<link rel='shortcut icon' href='/favicon.ico' sizes='16x16 32x32'>"
    large = "<link rel='icon' type='image/png' sizes='192x192' href='//cdn.example.com/icon-192.png'>"
    svg = "<link rel='icon' href='/icon.svg?v=2'>"
    json_ld = """<script type='application/ld+json'>
        {"@context": "https://schema.org", "@graph": [
            {"@type": "Organization", "logo": {"@type": "ImageObject", "url": "https://www.example.com/logo.png"}}
        ]}</script>"""
    inline = "<link rel='apple-touch-icon' href='data:image/png;base64,AAAA'>"

    touch_url = "https://www.example.com/apple-touch-icon.png"
    assert extract_logo(small + large + touch + json_ld, base) == touch_url
    assert extract_logo(small + json_ld + large, base) == "https://cdn.example.com/icon-192.png"
    assert extract_logo(small + svg, base) == "https://www.example.com/icon.svg?v=2"
    assert extract_logo(small + json_ld, base) == "https://www.example.com/logo.png"
    assert extract_logo(inline + small, base) == "https://www.example.com/favicon.ico"
    assert extract_logo("<script type='application/ld+json'>{broken</script><p>Hi</p>", base) is None
