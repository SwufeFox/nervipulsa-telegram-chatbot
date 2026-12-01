from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from nervipulsa.ports import ModelResponse, ToolCall

from app import external
from app.autonomy import Observation
from app.external import (
    ExternalToolError,
    ParticipationClassifier,
    ParticipationClassifierError,
    WebSearch,
    is_public_http_url,
)


API_KEY = "test-provider-secret"
PAGE_URL = "https://example.org/guide"


def _fixed_response(response: httpx.Response) -> WebSearch:
    return WebSearch(API_KEY, transport=httpx.MockTransport(lambda request: response))


def _unexpected_request(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"unexpected request to {request.url.host}")


def test_search_uses_release_contract_and_bounds_results():
    def provider(request):
        assert request.method == "GET"
        assert request.url.host == "api.search.tinyfish.ai"
        assert request.url.path == "/"
        assert dict(request.url.params) == {"query": "tea & coffee"}
        assert request.headers["X-API-Key"] == API_KEY
        assert request.headers["Accept-Encoding"] == "identity"
        items = [{"url": "https://user@example.net/", "title": "untrusted URL"}]
        items += [
            {
                "position": index + 1, "site_name": "example.org",
                "url": f"https://example.org/{index}", "title": API_KEY + "x" * 300,
                "snippet": "a" * 600, "extra": "ignored",
            }
            for index in range(8)
        ]
        return httpx.Response(200, json={"query": "tea & coffee", "results": items,
                                         "total_results": len(items), "page": 0})

    result = asyncio.run(WebSearch(API_KEY, transport=httpx.MockTransport(provider)).search(" tea & coffee "))
    assert result["truncated"] is True
    assert [item["url"] for item in result["results"]] == [f"https://example.org/{n}" for n in range(5)]
    assert result["results"][0] == {"url": "https://example.org/0", "title": "█" + "x" * 199,
                                    "snippet": "a" * 500}
    assert API_KEY not in json.dumps(result)


def test_fetch_uses_release_contract_and_paginates_redacted_markdown():
    text = "α" * 4002 + "\n" + API_KEY + " tail"
    final_url = "https://www.example.org/guide"

    def provider(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.fetch.tinyfish.ai/"
        assert request.headers["X-API-Key"] == API_KEY
        assert json.loads(request.content) == {
            "urls": [PAGE_URL], "format": "markdown", "links": False,
            "image_links": False, "per_url_timeout_ms": 8000,
        }
        return httpx.Response(200, json={"results": [{"url": PAGE_URL, "final_url": final_url,
                                                     "title": None, "text": text, "format": "markdown"}],
                                         "errors": []})

    async def fetch_pages():
        web = WebSearch(API_KEY, transport=httpx.MockTransport(provider))
        first = await web.fetch(PAGE_URL)
        assert first == {"url": PAGE_URL, "final_url": final_url, "title": "", "text": "α" * 4000,
                         "offset": 0, "next_offset": 4000}
        second = await web.fetch(first["url"], first["next_offset"])
        assert second == {"url": PAGE_URL, "final_url": final_url, "title": "", "text": "αα\n█ tail",
                          "offset": 4000, "next_offset": None}

    asyncio.run(fetch_pages())


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "//example.org", "https://user@example.org", "https://@example.org/",
    "http://localhost", "http://www.localhost.", "http://office.internal", "http://home.arpa",
    "http://192.168.1.1", "http://169.254.169.254", "http://100.64.0.1", "http://224.0.0.1",
    "http://127.1", "http://2130706433", "http://0x7f.0.0.0x1", "http://%31%32%37.0.0.1",
    "http://[::1]", "http://[::ffff:127.0.0.1]", "http://[v1.example.com]",
    "https://example.org\\@127.0.0.1", "https://example.org\r\n", "http://example.org:",
    "https://example.org:65536", "http://[2606:4700:4700::1111]extra", "http://[fe80::1%25eth0]",
])
def test_non_public_urls_are_rejected_before_network(url):
    assert not is_public_http_url(url)
    web = WebSearch(API_KEY, transport=httpx.MockTransport(_unexpected_request))
    with pytest.raises(ExternalToolError, match="^invalid_url$"):
        asyncio.run(web.fetch(url))


@pytest.mark.parametrize("url", [PAGE_URL, "http://8.8.8.8", "https://[2606:4700:4700::1111]/"])
def test_public_url_forms_are_accepted(url):
    assert is_public_http_url(url)


@pytest.mark.parametrize("offset", [-1, True, 1.5, 10**10])
def test_invalid_offsets_are_rejected_before_network(offset):
    web = WebSearch(API_KEY, transport=httpx.MockTransport(_unexpected_request))
    with pytest.raises(ExternalToolError, match="^invalid_offset$"):
        asyncio.run(web.fetch(PAGE_URL, offset))


def test_missing_key_and_key_in_input_are_rejected_before_network():
    transport = httpx.MockTransport(_unexpected_request)
    with pytest.raises(ExternalToolError, match="^web_unavailable$"):
        asyncio.run(WebSearch(None, transport=transport).search("query"))
    with pytest.raises(ExternalToolError, match="^invalid_query$"):
        asyncio.run(WebSearch(API_KEY, transport=transport).search(f"lookup {API_KEY}"))
    with pytest.raises(ExternalToolError, match="^invalid_url$"):
        asyncio.run(WebSearch(API_KEY, transport=transport).fetch(f"{PAGE_URL}?key={API_KEY}"))


@pytest.mark.parametrize(("status", "reason"), [
    (301, "web_provider_error"), (401, "web_access_denied"), (402, "web_quota_exceeded"),
    (429, "web_rate_limited"), (503, "web_provider_error"),
])
def test_provider_statuses_are_mapped_and_redirects_are_ignored(status, reason):
    calls = []

    def provider(request):
        calls.append(request.url.host)
        return httpx.Response(status, text=API_KEY, headers={"Location": PAGE_URL})

    with pytest.raises(ExternalToolError) as error:
        asyncio.run(WebSearch(API_KEY, transport=httpx.MockTransport(provider)).search("query"))
    assert error.value.reason == str(error.value) == reason
    assert calls == ["api.search.tinyfish.ai"]


@pytest.mark.parametrize(("payload", "reason"), [
    ({"error": API_KEY}, "web_invalid_response"),
    ({"results": [], "errors": []}, "web_no_content"),
    ({"results": [], "errors": [{"url": PAGE_URL, "error": "timeout"}]}, "web_timeout"),
    ({"results": [], "errors": [{"url": PAGE_URL, "error": API_KEY}]}, "web_fetch_failed"),
    ({"results": [{"url": PAGE_URL}], "errors": []}, "web_no_content"),
    ({"results": [{"url": PAGE_URL, "final_url": "http://127.0.0.1", "text": API_KEY}],
      "errors": []}, "invalid_url"),
    ({"results": [{"url": "https://example.net/unrelated", "text": API_KEY}],
      "errors": []}, "web_invalid_response"),
])
def test_fetch_omissions_and_errors_use_only_safe_reasons(payload, reason):
    with pytest.raises(ExternalToolError) as error:
        asyncio.run(_fixed_response(httpx.Response(200, json=payload)).fetch(PAGE_URL))
    assert error.value.reason == str(error.value) == reason


def test_search_distinguishes_empty_results_from_an_omitted_result_list():
    responses = iter([httpx.Response(200, json={"results": []}), httpx.Response(200, json={"error": API_KEY})])
    web = WebSearch(API_KEY, transport=httpx.MockTransport(lambda request: next(responses)))
    assert asyncio.run(web.search("query")) == {"results": [], "truncated": False}
    with pytest.raises(ExternalToolError, match="^web_invalid_response$"):
        asyncio.run(web.search("query"))


def test_response_size_is_capped_during_streaming(monkeypatch):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"x" * 16
            yield b"a"
            pytest.fail("the oversized response continued reading")

        async def aclose(self):
            self.closed = True

    monkeypatch.setattr(external, "_MAX_RESPONSE_BYTES", 16)
    stream = Stream()
    with pytest.raises(ExternalToolError, match="^web_response_too_large$"):
        asyncio.run(_fixed_response(httpx.Response(200, stream=stream)).search("query"))
    assert stream.closed


def test_provider_time_budget_and_network_errors_are_sanitized(monkeypatch):
    async def blocked(request):
        await asyncio.sleep(0)
        return httpx.Response(200, json={"results": []})

    def broken(request):
        raise httpx.ConnectError(API_KEY, request=request)

    with pytest.raises(ExternalToolError, match="^web_provider_error$"):
        asyncio.run(WebSearch(API_KEY, transport=httpx.MockTransport(broken)).search("query"))
    monkeypatch.setattr(external, "_WEB_TIMEOUT", 0)
    with pytest.raises(ExternalToolError, match="^web_timeout$"):
        asyncio.run(WebSearch(API_KEY, transport=httpx.MockTransport(blocked)).search("query"))


class Backend:
    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _observation(index, text):
    return Observation(index, 1, None, "message", {"text": text, "sender_label": "short name",
                                                    "chat_secret": API_KEY}, 0)


def test_classifier_requests_small_transcript_without_tools():
    backend = Backend(ModelResponse(content="0.700\n"))
    observations = [_observation(index, f"message {index} " + "z" * 1000) for index in range(12)]
    classifier = ParticipationClassifier(backend, "small-model", 0.7)
    assert asyncio.run(classifier.should_engage(observations)) is True
    request, = backend.requests
    assert request.model == "small-model"
    assert request.purpose == "participation_classifier"
    assert request.max_output_tokens == 32
    assert request.tools == []
    assert [message["role"] for message in request.messages] == ["system", "user"]
    transcript = json.loads(request.messages[1]["content"])
    assert len(transcript) == 8
    assert transcript[0]["text"].startswith("message 4 ")
    assert transcript[-1]["text"].startswith("message 11 ")
    assert all(len(row["text"]) == 320 and row["speaker"] == "short name" for row in transcript)
    assert API_KEY not in request.messages[1]["content"]
    backend.outcome = ModelResponse(content="0.69999999999999999999")
    assert asyncio.run(classifier.should_engage(observations)) is False


def test_classifier_uses_only_recent_bounded_images():
    backend = Backend(ModelResponse(content="0.8"))
    downloaded = []

    async def image(file_id, max_bytes):
        downloaded.append((file_id, max_bytes))
        return b"\xff\xd8\xfftest-image"

    observations = [_observation(index, "") for index in range(3)]
    for observation in observations:
        observation.payload["media"] = {"kind": "photo", "file_id": str(observation.sequence)}
    classifier = ParticipationClassifier(backend, "vision-model", 0.7, image_resolver=image)
    assert asyncio.run(classifier.should_engage(observations)) is True
    assert [item[0] for item in downloaded] == ["2", "1"]
    assert downloaded[1][1] < downloaded[0][1] <= 2 * 1024 * 1024
    content = backend.requests[0].messages[-1]["content"]
    assert len(json.loads(content[0]["text"])) == 3
    assert sum(block["type"] == "image_url" for block in content) == 2


@pytest.mark.parametrize("content", [
    None, "", "0.9 because ...", '"0.8"', "true", "NaN", "Infinity", "1e999", "-1e-999",
    "1.00000000000000000001", "```0.8```", '0.8' + ' ' * 80,
])
def test_classifier_distinguishes_invalid_score_from_a_negative_decision(content):
    classifier = ParticipationClassifier(Backend(ModelResponse(content=content)), "small-model", 0.7)
    with pytest.raises(ParticipationClassifierError, match="^classifier_invalid_score$"):
        asyncio.run(classifier.should_engage([_observation(0, "Question?")]))


def test_classifier_rejects_tool_calls_and_backend_failure_without_leaking_details():
    backend = Backend(ModelResponse(content="1", tool_calls=[ToolCall(id="1", name="send_message", arguments={})]))
    classifier = ParticipationClassifier(backend, "small-model", 0.7)
    with pytest.raises(ParticipationClassifierError, match="^classifier_invalid_score$"):
        asyncio.run(classifier.should_engage([_observation(0, "Question?")]))
    backend.outcome = RuntimeError(API_KEY)
    with pytest.raises(ParticipationClassifierError, match="^classifier_unavailable$"):
        asyncio.run(classifier.should_engage([_observation(0, "Question?")]))
    with pytest.raises(ParticipationClassifierError, match="^classifier_no_transcript$"):
        asyncio.run(classifier.should_engage([_observation(0, " ")]))
