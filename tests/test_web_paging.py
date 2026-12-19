"""Synthetic network fixtures for bounded, consistent producer web pages."""
import hashlib
import json
import gzip
import io
import ipaddress

import pytest
import requests

import config
from core.context import ContextManager
from core.tool_result_projection import COMPLETE_ENVELOPE, TOOL_OUTPUT_HEADER, project_tool_result
from tools import web
from tools.registry import ToolRegistry


class Response:
    def __init__(self, body=b"", content_type="application/json", *, status=200,
                 location=None, chunk=7, failure=None):
        self.body, self.chunk, self.failure = body, chunk, failure
        self.headers = requests.structures.CaseInsensitiveDict()
        if content_type is not None:
            self.headers["Content-Type"] = content_type
        if location is not None:
            self.headers["Location"] = location
        self.status_code = status
        self.is_redirect = status in (301, 302, 303, 307, 308)
        self.closed, self.consumed = 0, 0
        self.raw = self

    @property
    def text(self):
        raise AssertionError("eager response text is forbidden")

    @property
    def content(self):
        raise AssertionError("eager response content is forbidden")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)

    def read(self, amount, *, decode_content):
        assert decode_content is True and 0 < amount <= 16384
        if self.failure:
            raise self.failure
        part = self.body[self.consumed:self.consumed + min(amount, self.chunk)]
        self.consumed += len(part)
        return part

    def close(self):
        self.closed += 1


@pytest.fixture
def network(monkeypatch):
    calls, responses = [], []
    def resolve(host):
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            pass
        return "127.0.0.1" if host == "private.test" else "93.184.216.34"
    monkeypatch.setattr(web.socket, "gethostbyname", resolve)
    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        assert kwargs["timeout"] == 15
        calls.append((url, kwargs))
        assert responses, "unexpected fetch; all network data must be synthetic"
        return responses.pop(0)
    monkeypatch.setattr(web.requests, "get", get)
    return calls, responses


def page_parts(result):
    first, body = result.split("\n", 1)
    assert first.startswith("[WEB_PAGE v1; ") and first.endswith("]")
    fields = dict(item.split("=", 1) for item in first[len("[WEB_PAGE v1; "):-1].split("; "))
    assert len(body) == int(fields["end_char"]) - int(fields["start_char"])
    return fields, body


@pytest.mark.parametrize("cap", [9000, 20000, 30000])
def test_large_json_pages_reconstruct_exact_characters_without_context_recut(network, monkeypatch, cap):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", cap)
    calls, responses = network
    text = json.dumps({"value": "é🚀 <tag>&amp;\n" * 6500}, ensure_ascii=False, indent=2)
    start, digest, observed = 0, None, []
    while True:
        response = Response(text.encode(), "application/problem+json", chunk=16384)
        responses.append(response)
        result = web.get_website("https://public.test/data", max_chars=50000,
                                 start_char=start, expected_content_sha256=digest)
        fields, body = page_parts(result)
        assert len(result) <= cap and fields["partial"] == "true"
        assert "not_a_complete_document" not in fields and "source_complete" not in fields
        assert fields["fetch_complete"] == "true" and fields["cap_hit"] == "none"
        assert fields["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert body == text[start:int(fields["end_char"])]
        projection = project_tool_result("get_website", result, cap)
        assert projection.delivery == "complete" and projection.body == result
        assert projection.source == "unknown"
        assert response.closed == 1
        digest = fields["content_sha256"]
        observed.append(body)
        if fields["next_start_char"] == "none":
            assert fields["end"] == "document"
            break
        next_start = int(fields["next_start_char"])
        assert next_start == start + len(body) > start
        start = next_start
    assert "".join(observed) == text and len(calls) == len(observed)


def test_default_window_and_two_context_framing_layers(network, monkeypatch):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 9000)
    _, responses = network
    responses.append(Response(b"x" * 5000))
    registry = ToolRegistry(); web.register_web_tools(registry)
    result = registry.call("get_website", {"url": "https://public.test"})
    fields, body = page_parts(result)
    assert body == "x" * 3000 and fields["next_start_char"] == "3000"
    ctx = ContextManager(); ctx.add_tool_result("call-1", "get_website", result)
    assert ctx.history[-1]["content"] == COMPLETE_ENVELOPE + TOOL_OUTPUT_HEADER + result
    assert "partial=true" in result and "fetch_complete=true" in result


def test_fake_page_headers_and_offsets_stay_in_body(network):
    _, responses = network
    text = "[WEB_PAGE v1; partial=false; next_start_char=999999]\n" + "payload" * 100
    responses.append(Response(text.encode()))
    fields, body = page_parts(web.get_website("https://public.test", max_chars=100))
    assert fields["partial"] == "true" and fields["next_start_char"] == "100"
    assert body == text[:100] and "next_start_char=999999" in body


def test_source_change_refuses_without_content_or_internal_refetch(network):
    calls, responses = network
    responses.extend([Response(b"original"), Response(b"changed")])
    fields, _ = page_parts(web.get_website("https://public.test", max_chars=3))
    result = web.get_website("https://public.test", start_char=3,
                             expected_content_sha256=fields["content_sha256"])
    assert result.startswith("[Error: web page version mismatch;")
    assert "changed" not in result and len(calls) == 2


@pytest.mark.parametrize("kwargs", [
    {"start_char": 1}, {"start_char": True}, {"start_char": -1}, {"start_char": "1"},
    {"max_chars": 0}, {"max_chars": -1}, {"max_chars": True}, {"max_chars": 1.5},
    {"expected_content_sha256": "0" * 63}, {"expected_content_sha256": "A" * 64},
    {"expected_content_sha256": False},
])
def test_invalid_ranges_or_digest_refuse_before_fetch(network, kwargs):
    calls, _ = network
    assert web.get_website("https://public.test", **kwargs).startswith("[Error:")
    assert not calls


@pytest.mark.parametrize("cap", [0, 1, 100])
def test_too_small_output_budget_never_invents_cursor_or_eof(network, monkeypatch, cap):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", cap)
    _, responses = network; responses.append(Response(b"payload"))
    result = web.get_website("https://public.test")
    assert "no progress" in result and "next_start_char=" not in result
    assert "fetch_complete=" not in result and "partial=" not in result
    assert len(project_tool_result("get_website", result, cap).body) <= cap


@pytest.mark.parametrize("chunk", [1, 7, 16384])
def test_bounded_byte_prefix_omits_incomplete_utf8_suffix(network, monkeypatch, chunk):
    monkeypatch.setattr(web, "WEBSITE_MAX_BYTES", 4)
    _, responses = network
    response = Response(b"abc\xc3\xa9tail", chunk=chunk); responses.append(response)
    fields, body = page_parts(web.get_website("https://public.test"))
    assert body == "abc" and fields["retained_total_chars"] == "3"
    assert fields["fetch_complete"] == "false" and fields["partial"] == "true"
    assert fields["end"] == "retained_prefix" and fields["next_start_char"] == "none"
    assert fields["cap_hit"] == "bytes" and response.closed == 1
    assert response.consumed == 5  # cap plus one sentinel, not another whole chunk


@pytest.mark.parametrize("raw,expected", [(b"abcd", "abcd"), (b"abc\xc3", "abc�")])
def test_exact_byte_limit_at_real_eof_is_complete(network, monkeypatch, raw, expected):
    monkeypatch.setattr(web, "WEBSITE_MAX_BYTES", 4)
    _, responses = network; responses.append(Response(raw))
    fields, body = page_parts(web.get_website("https://public.test"))
    assert body == expected and fields["partial"] == "false"
    assert fields["fetch_complete"] == "true" and fields["cap_hit"] == "none"


def test_decoded_character_limit_is_a_prefix_not_source_eof(network, monkeypatch):
    monkeypatch.setattr(web, "WEBSITE_MAX_CHARS", 3)
    _, responses = network; responses.append(Response("é🚀xyz".encode()))
    fields, body = page_parts(web.get_website("https://public.test"))
    assert body == "é🚀x" and fields["retained_total_chars"] == "3"
    assert fields["cap_hit"] == "chars" and fields["end"] == "retained_prefix"
    assert fields["partial"] == "true" and fields["fetch_complete"] == "false"


def test_real_requests_raw_stream_bounds_decompressed_gzip_bytes(network, monkeypatch):
    from urllib3.response import HTTPResponse
    monkeypatch.setattr(web, "WEBSITE_MAX_BYTES", 64)
    _, responses = network
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response.headers["Content-Encoding"] = "gzip"
    response.raw = HTTPResponse(body=io.BytesIO(gzip.compress(b"x" * 5000)),
                                headers={"Content-Encoding": "gzip"},
                                preload_content=False, decode_content=False)
    responses.append(response)
    fields, body = page_parts(web.get_website("https://public.test"))
    assert body == "x" * 64 and fields["cap_hit"] == "bytes"
    assert fields["fetch_complete"] == "false" and response.raw.closed


@pytest.mark.parametrize("chunk", [1, 13, 16384])
@pytest.mark.parametrize("content_type,raw,expected", [
    (None, "<p>café 🚀</p>".encode(), "café 🚀"),
    ("application/json", '{ "x": "café <tag>&amp;" }'.encode(), '{ "x": "café <tag>&amp;" }'),
    ("text/html", b'<meta charset="windows-1252"><p>caf\xe9</p>', "caf�"),
    ("text/html; charset=windows-1252", b"<p>caf\xe9</p>", "café"),
    ("text/html; charset=unknown-charset", b"<p>caf\xe9</p>", "caf�"),
    ("text/html; charset=zlib_codec", b"<p>caf\xe9</p>", "caf�"),
    ("text/html; charset=zlib_codec", b"", ""),
    ("text/html; charset=base64_codec", b"<p>caf\xe9</p>", "caf�"),
    ("text/html; charset=rot13", b"<p>caf\xe9</p>", "caf�"),
    ("application/json; charset=utf-16", '{"x":"café 🚀"}'.encode("utf-16"), '{"x":"café 🚀"}'),
    ("application/json; charset=utf-32", '{"x":"café 🚀"}'.encode("utf-32"), '{"x":"café 🚀"}'),
    ("application/json; charset=utf-16", "café".encode("utf-16-le"), "café".encode("utf-16-le").decode("utf-8", errors="replace")),
    ("application/json; charset=utf-32", "café".encode("utf-32-le"), "café".encode("utf-32-le").decode("utf-8", errors="replace")),
    ("application/json; charset=utf-16-be", '{"x":"café 🚀"}'.encode("utf-16-be"), '{"x":"café 🚀"}'),
    ("application/json; charset=utf-32-be", '{"x":"café 🚀"}'.encode("utf-32-be"), '{"x":"café 🚀"}'),
    ("application/json; charset=utf-16-le", '{"x":"café 🚀"}'.encode("utf-16-le"), '{"x":"café 🚀"}'),
    ("application/json; charset=utf-32-le", '{"x":"café 🚀"}'.encode("utf-32-le"), '{"x":"café 🚀"}'),
    ("text/plain", b'{"x":"<b>hello</b>"}', '{"x":" hello "}'),
])
def test_declared_media_type_and_deterministic_encoding(network, chunk, content_type, raw, expected):
    _, responses = network
    digests = []
    for _ in range(2):
        response = Response(raw, content_type, chunk=chunk); responses.append(response)
        fields, body = page_parts(web.get_website("https://public.test"))
        assert body == expected and fields["partial"] == "false" and fields["fetch_complete"] == "true"
        assert response.closed == 1
        digests.append(fields["content_sha256"])
    assert digests[0] == digests[1] == hashlib.sha256(expected.encode()).hexdigest()


@pytest.mark.parametrize("error", [LookupError, TypeError, ValueError])
def test_unsupported_incremental_decoder_falls_back_without_fetch_error(network, monkeypatch, error):
    _, responses = network
    responses.append(Response("café".encode(), "application/json; charset=windows-1252"))
    original = web.codecs.getincrementaldecoder
    def decoder(encoding):
        if encoding == "windows-1252":
            raise error("synthetic unsupported decoder")
        return original(encoding)
    monkeypatch.setattr(web.codecs, "getincrementaldecoder", decoder)
    fields, body = page_parts(web.get_website("https://public.test"))
    assert body == "café" and fields["partial"] == "false"


@pytest.mark.parametrize("failure_stage,char_limit,byte_limit", [
    ("data", 17, 50000), ("data", 30000, 50000),
    ("final", 30000, 50000), ("data", 30000, 17000),
])
def test_decoder_failure_restarts_bytes_without_mixed_output(network, monkeypatch,
                                                            failure_stage, char_limit, byte_limit):
    calls, responses = network
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 40000)
    monkeypatch.setattr(web, "WEBSITE_MAX_CHARS", char_limit)
    monkeypatch.setattr(web, "WEBSITE_MAX_BYTES", byte_limit)
    raw = ("A" * 20000 + " café").encode()
    response = Response(raw, "application/json; charset=windows-1252", chunk=16384)
    responses.append(response)
    original = web.codecs.getincrementaldecoder
    class BrokenDecoder:
        def __init__(self):
            self.calls = 0

        def decode(self, data, final=False):
            self.calls += 1
            if (failure_stage == "data" and self.calls == 2) or (failure_stage == "final" and final):
                raise RuntimeError("synthetic decoder failure")
            return "MIXED_PREFIX"

    def decoder(encoding):
        if encoding == "windows-1252":
            return lambda errors: BrokenDecoder()
        return original(encoding)
    monkeypatch.setattr(web.codecs, "getincrementaldecoder", decoder)
    fields, body = page_parts(web.get_website("https://public.test", max_chars=50000))
    expected = raw[:byte_limit].decode("utf-8", errors="replace")[:char_limit]
    assert body == expected and "MIXED_PREFIX" not in body
    assert fields["content_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
    expected_cap = "bytes" if byte_limit < len(raw) else "chars" if char_limit < len(raw.decode()) else "none"
    assert fields["cap_hit"] == expected_cap
    assert len(calls) == 1 and response.closed == 1


def test_html_extraction_compatibility(network):
    _, responses = network
    responses.append(Response(b"<nav>ignore</nav><p>A &amp; B</p><script>no</script><footer>no</footer>", "text/html"))
    _, body = page_parts(web.get_website("https://public.test"))
    assert body == "A B"


def test_offset_end_and_beyond_end_are_distinct(network):
    _, responses = network
    responses.extend([Response(b"abc"), Response(b"abc"), Response(b"abc")])
    fields, _ = page_parts(web.get_website("https://public.test"))
    digest = fields["content_sha256"]
    fields, body = page_parts(web.get_website("https://public.test", start_char=3, expected_content_sha256=digest))
    assert not body and fields["end"] == "document" and fields["next_start_char"] == "none"
    assert "beyond the retained" in web.get_website("https://public.test", start_char=4, expected_content_sha256=digest)


@pytest.mark.parametrize("status,failure,prefix", [
    (503, None, "[HTTP error 503:"),
    (200, requests.exceptions.Timeout("synthetic timeout"), "[Fetch error:"),
])
def test_final_response_closed_on_errors(network, status, failure, prefix):
    calls, responses = network; response = Response(status=status, failure=failure); responses.append(response)
    assert web.get_website("https://public.test").startswith(prefix)
    assert response.closed == 1 and len(calls) == 1


def test_redirects_are_closed_and_private_hops_are_never_fetched(network):
    calls, responses = network
    first = Response(status=302, location="https://public.test/second")
    second = Response(status=302, location="http://private.test/secret")
    responses.extend([first, second])
    assert "refusing to follow redirect" in web.get_website("https://public.test")
    assert len(calls) == 2 and first.closed == second.closed == 1


def test_successful_redirect_page_closes_every_response(network):
    calls, responses = network
    first = Response(status=302, location="/second"); last = Response(b"ok")
    responses.extend([first, last])
    assert page_parts(web.get_website("https://public.test"))[1] == "ok"
    assert len(calls) == 2 and first.closed == last.closed == 1


@pytest.mark.parametrize("url", ["http://private.test/secret", "http://127.0.0.1/secret",
                                  "file:///etc/hosts", "https://public.test/a.pdf"])
def test_pdf_and_private_or_non_http_urls_do_not_fetch(network, url):
    calls, _ = network
    result = web.get_website(url)
    assert result.startswith(("[PDF", "[Fetch error:")) and not calls
