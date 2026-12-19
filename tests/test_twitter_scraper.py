from unittest.mock import Mock, patch

import pytest
import requests

from contentops.scrapers.twitter_api_io import TwitterApiIoScraper


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.delenv("TWITTERAPI_IO_KEY", raising=False)
    monkeypatch.delenv("BLIPBIRD_API_KEY", raising=False)
    scraper = TwitterApiIoScraper()
    scraper.log = Mock()
    return scraper


@pytest.mark.parametrize("config,path,param", [
    ({"mode": "user_timeline", "handle": "@news"}, "user/last_tweets", "userName"),
    ({"mode": "search", "query": "news"}, "tweet/advanced_search", "query"),
    ({"mode": "list", "list_id": "123"}, "list/tweets", "listId"),
])
def test_read_modes(reader, monkeypatch, config, path, param):
    monkeypatch.setenv("BLIPBIRD_API_KEY", " new ")
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "legacy")
    tweet = {"id": "1", "text": "news", "author": {"userName": "news"}, "extendedEntities": None}
    page = {"tweets": [tweet, tweet]}
    with patch("requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"data": page} if param == "userName" else page
        items = reader.fetch({**config, "limit": 1})
        get.assert_called_once()
        assert get.call_args.args[0] == "https://api.blipbird.com/twitter/" + path
        opts = get.call_args.kwargs
        assert opts["params"][param] == ("123" if param == "listId" else "news")
        assert opts["headers"]["x-api-key"] == "new"
        assert opts["allow_redirects"] is False
        assert [item.url for item in items] == ["https://x.com/news/status/1"]


def test_missing_and_legacy_key(reader, monkeypatch):
    with patch("requests.get") as get:
        assert reader.fetch({"query": "news"}) == []
        get.assert_not_called()
        monkeypatch.setenv("TWITTERAPI_IO_KEY", "old")
        get.return_value.status_code = 410
        assert reader.fetch({"query": "news"}) == []
        get.assert_called_once()
        assert get.call_args.args[0] == "https://api.twitterapi.io/twitter/tweet/advanced_search"
        assert get.call_args.kwargs["headers"]["x-api-key"] == "old"


def test_failures_do_not_fall_back(reader, monkeypatch):
    monkeypatch.setenv("BLIPBIRD_API_KEY", "new")
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "old")
    with patch("requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"status": "error", "tweets": [{"id": "1", "text": "x"}]}
        assert reader.fetch({"query": "news"}) == []
        get.side_effect = requests.Timeout()
        assert reader.fetch({"query": "news"}) == []
        assert get.call_count == 2
