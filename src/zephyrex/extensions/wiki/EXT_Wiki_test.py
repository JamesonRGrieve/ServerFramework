# SPDX-License-Identifier: AGPL-3.0-or-later
"""The wiki extension: its providers' configuration and safety, and reads
from Wikipedia and Fandom against stand-ins (for real with
ZEPHYREX_TEST_LIVE=1) and from Kanka with sandbox credentials."""

import httpx
import pytest

from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    NotConfiguredExternalError,
)
from zephyrex.extensions.wiki.EXT_Wiki import (
    NO_SUMMARY,
    EXT_Wiki,
    first_paragraph,
    host_label,
    plain_text,
)
from zephyrex.extensions.wiki.PRV_Fandom import PRV_Fandom_Wiki
from zephyrex.extensions.wiki.PRV_Kanka import PRV_Kanka_Wiki
from zephyrex.extensions.wiki.PRV_Wikipedia import PRV_Wikipedia_Wiki
from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    live,
    stand_in,
)

ADA = (
    "Augusta Ada King, Countess of Lovelace, was an English mathematician and"
    " writer, chiefly known for her work on Charles Babbage's proposed"
    " mechanical general-purpose computer, the Analytical Engine.\n\n"
    "She was the first to recognise that the machine had applications beyond"
    " pure calculation."
)


def wikipedia(request: httpx.Request) -> httpx.Response:
    """en.wikipedia.org's api.php for the queries the provider makes."""
    asked = request.url.params
    if asked.get("list") == "search":
        found = [
            {
                "title": "Ada Lovelace",
                "pageid": 974,
                "snippet": "English mathematician",
            },
            {"title": "Lovelace (film)", "pageid": 3504, "snippet": "2013 film"},
            {"title": "Ada Lovelace Day", "pageid": 2178, "snippet": "observance"},
            {"title": "Lovelace Medal", "pageid": 7781, "snippet": "award"},
        ]
        return httpx.Response(
            200, json={"query": {"search": found[: int(asked.get("srlimit", 10))]}}
        )
    if asked.get("titles") != "Ada Lovelace":
        missing = {"-1": {"ns": 0, "title": asked.get("titles"), "missing": ""}}
        return httpx.Response(200, json={"query": {"pages": missing}})
    page = {"pageid": 974, "ns": 0, "title": "Ada Lovelace"}
    if "exintro" in asked:
        page["extract"] = ADA.split("\n\n")[0]
    else:
        page["extract"] = ADA
        page["fullurl"] = "https://en.wikipedia.org/wiki/Ada_Lovelace"
    return httpx.Response(200, json={"query": {"pages": {"974": page}}})


def fandom(request: httpx.Request) -> httpx.Response:
    """harrypotter.fandom.com's api.php: OpenSearch, and parse."""
    asked = request.url.params
    if asked.get("action") == "opensearch":
        titles = ["Hermione Granger", "Hermione Granger's wand"][
            : int(asked.get("limit", 10))
        ]
        site = "https://harrypotter.fandom.com/wiki/"
        return httpx.Response(
            200,
            json=[
                asked["search"],
                titles,
                ["" for _ in titles],
                [site + title.replace(" ", "_") for title in titles],
            ],
        )
    return httpx.Response(
        200,
        json={
            "parse": {
                "title": asked.get("page"),
                "pageid": 1520,
                "displaytitle": f"<span class=\"mw-page-title-main\">{asked.get('page')}</span>",
                "text": '<div class="mw-parser-output"><aside><b>Hermione</b></aside>'
                "<p>Hermione Jean Granger was an English Muggle-born witch.</p></div>",
            }
        },
    )


class TestExtension:
    def test_providers(self):
        assert {p.name for p in EXT_Wiki.providers} == {"wikipedia", "fandom", "kanka"}

    def test_abilities(self):
        assert {"search_wiki", "get_wiki_article", "get_wiki_summary"} <= set(
            EXT_Wiki.get_abilities()
        )

    async def test_no_configured_provider_is_503(self, monkeypatch):
        """No app attached: no root rotation to run an ability on."""
        from fastapi import HTTPException

        from zephyrex.pydantic2.registry import ModelRegistry

        monkeypatch.setattr(ModelRegistry, "attached", classmethod(lambda cls: None))
        with pytest.raises(HTTPException) as raised:
            await EXT_Wiki.search_wiki("anything")
        assert raised.value.status_code == 503


class TestHelpers:
    @pytest.mark.parametrize("label", ["en", "zh-yue", "simple", "harrypotter"])
    def test_host_labels(self, label):
        assert host_label(label, "language") == label

    @pytest.mark.parametrize(
        "value", ["evil.example/#", "en.evil.example", "", "a b", "../x", "-en"]
    )
    def test_a_value_that_would_change_the_host_is_refused(self, value):
        """language and wiki_domain become part of the hostname."""
        with pytest.raises(InvalidInputExternalError):
            host_label(value, "language")

    def test_plain_text_and_first_paragraph(self):
        assert plain_text("<p>Ada <b>Lovelace</b></p>") == "Ada Lovelace"
        assert first_paragraph("\n\nFirst.\n\nSecond.") == "First."
        assert first_paragraph("   ") == NO_SUMMARY


class TestConfiguration:
    def test_wikipedia_language_from_the_instance(self, provider_instance):
        instance = provider_instance(PRV_Wikipedia_Wiki, settings={"language": "de"})
        assert PRV_Wikipedia_Wiki.site(instance) == "https://de.wikipedia.org"

    def test_wikipedia_language_defaults_to_english(self, provider_instance):
        instance = provider_instance(PRV_Wikipedia_Wiki)
        assert PRV_Wikipedia_Wiki.site(instance) == "https://en.wikipedia.org"

    def test_a_hostile_wiki_domain_is_refused(self, provider_instance):
        instance = provider_instance(
            PRV_Fandom_Wiki, settings={"wiki_domain": "evil.example/#"}
        )
        with pytest.raises(InvalidInputExternalError):
            PRV_Fandom_Wiki.site(instance)

    async def test_kanka_without_a_campaign_fails_over(
        self, provider_instance, set_env
    ):
        set_env("KANKA_CAMPAIGN_ID", "")
        instance = provider_instance(PRV_Kanka_Wiki, api_key="token")
        with pytest.raises(NotConfiguredExternalError, match="campaign_id"):
            await PRV_Kanka_Wiki.search(instance, "dragon")

    async def test_kanka_without_a_token_fails_over(self, provider_instance, set_env):
        set_env("KANKA_API_TOKEN", "")
        instance = provider_instance(PRV_Kanka_Wiki, settings={"campaign_id": "1"})
        with pytest.raises(NotConfiguredExternalError, match="api_key not configured"):
            await PRV_Kanka_Wiki.search(instance, "dragon")

    async def test_kanka_refuses_an_empty_search(self, provider_instance):
        instance = provider_instance(
            PRV_Kanka_Wiki, api_key="token", settings={"campaign_id": "1"}
        )
        with pytest.raises(InvalidInputExternalError):
            await PRV_Kanka_Wiki.search(instance, "  ")


class WikipediaReads:
    async def test_search(self, provider_instance):
        results = await PRV_Wikipedia_Wiki.search(
            provider_instance(PRV_Wikipedia_Wiki), "Ada Lovelace", limit=3
        )
        assert 0 < len(results) <= 3
        assert any("Lovelace" in r["title"] for r in results)
        assert all(
            r["url"].startswith("https://en.wikipedia.org/wiki/") for r in results
        )

    async def test_article_and_summary(self, provider_instance):
        instance = provider_instance(PRV_Wikipedia_Wiki)
        article = await PRV_Wikipedia_Wiki.get_article(instance, "Ada Lovelace")
        assert article["title"] == "Ada Lovelace"
        assert "mathematician" in article["content"]
        assert article["pageid"]
        summary = await PRV_Wikipedia_Wiki.get_summary(instance, "Ada Lovelace")
        assert "Lovelace" in summary and len(summary) < len(article["content"])

    async def test_a_missing_article_is_empty(self, provider_instance):
        article = await PRV_Wikipedia_Wiki.get_article(
            provider_instance(PRV_Wikipedia_Wiki), "Zx no such article qq9"
        )
        assert article["content"] == "" and article["pageid"] == ""


class FandomReads:
    async def test_search_and_article(self, provider_instance):
        instance = provider_instance(
            PRV_Fandom_Wiki, settings={"wiki_domain": "harrypotter"}
        )
        results = await PRV_Fandom_Wiki.search(instance, "Hermione", limit=3)
        assert results and "Hermione" in results[0]["title"]
        article = await PRV_Fandom_Wiki.get_article(instance, results[0]["title"])
        assert article["content"] and "<" not in article["content"][:200]


class TestWikipedia(WikipediaReads):
    @pytest.fixture(autouse=True)
    def _wikipedia(self, stand_in):
        stand_in.on("en.wikipedia.org", wikipedia)


@live("https://en.wikipedia.org")
class TestWikipediaLive(WikipediaReads):
    pass


class TestFandom(FandomReads):
    @pytest.fixture(autouse=True)
    def _fandom(self, stand_in):
        stand_in.on("harrypotter.fandom.com", fandom)


@live("https://harrypotter.fandom.com")
class TestFandomLive(FandomReads):
    pass


@pytest.mark.external_api(provider="kanka")
class TestKankaLive:
    async def test_search(self, provider_instance, sandbox_credentials_for):
        creds = sandbox_credentials_for("kanka")
        instance = provider_instance(
            PRV_Kanka_Wiki,
            api_key=creds["KANKA_API_TOKEN"],
            settings={"campaign_id": creds["KANKA_CAMPAIGN_ID"]},
        )
        results = await PRV_Kanka_Wiki.search(instance, "a", limit=2)
        assert isinstance(results, list)
