"""Measured failure evidence and exact-byte file continuation under F1A."""
import json
import re
import shlex
import sys

import pytest
import config
from core.context import ContextManager
from core.tool_result_projection import project_tool_result
from core.tool_stream_rendering import render_execution
from tools.filesystem import register_filesystem_tools
from tools.terminal import register_terminal_tools
from tools import sandbox


class Capture:
    def __init__(self):
        self.fns = {}

    def register(self, name, fn, **kwargs):
        self.fns[name] = fn


@pytest.mark.parametrize("cap", [200, 9000, 20000, 30000])
def test_execution_status_and_both_streams_survive(cap):
    stdout, stderr = "S"*40000, "E"*40000
    body = render_execution(stdout, stderr, 7, cap)
    assert body.startswith("[exit code: 7]")
    assert len(body) <= cap and "[stdout]" in body and "[stderr]" in body
    out, out_original, out_omitted, err, err_original, err_omitted = map(int, re.search(
        r"stdout=(\d+)/(\d+) omitted=(\d+); stderr=(\d+)/(\d+) omitted=(\d+)", body).groups())
    assert out + out_omitted == out_original == len(stdout)
    assert err + err_omitted == err_original == len(stderr)
    assert out > 0 and err > 0 and abs(out - err) < 10


def test_exact_streams_and_whitespace_not_silently_stripped():
    body = render_execution(" \r\nx \n", "\nerror\n", 0, 9000)
    assert "[stdout]\n \r\nx \n" in body and "[stderr]\n\nerror\n" in body
    assert body.splitlines()[0] == "[exit code: 0] stdout=6 stderr=7 chars"
    assert "[streams " not in body


@pytest.mark.parametrize("cap", [0, 1])
@pytest.mark.parametrize("returncode", [0, 7])
def test_tiny_execution_record_is_unavailable_not_empty_success(cap, returncode):
    result = render_execution("long output", "error", returncode, cap)
    p = project_tool_result("run_command", result, cap)
    assert p.policy == "withheld" and p.delivery == "partial"
    assert p.body == "" and "no success" in p.envelope


def test_real_shell_exit_and_python_exit_are_measured(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 200)
    monkeypatch.setattr(sandbox, "SANDBOX_CWD", str(tmp_path/'sandbox'))
    r = Capture()
    register_terminal_tools(r)
    sandbox.register_sandbox_tools(r)
    code = "import sys; print('S'*10000); print('stderr',file=sys.stderr); sys.exit(7)"
    shell = r.fns["run_command"](shlex.quote(sys.executable)+' -c '+shlex.quote(code), cwd=str(tmp_path))
    python = r.fns["run_python"]("print('P'*10000); raise RuntimeError('failed')")
    empty_failure = r.fns["run_python"]("raise SystemExit(5)")
    assert shell.startswith("[exit code: 7]") and len(shell) <= 200
    assert python.startswith("[exit code: 1]") and len(python) <= 200
    assert empty_failure.startswith("[exit code: 5]")


def test_timeout_is_not_rendered_as_a_natural_exit():
    body = render_execution("output", "", -9, 9000, timeout=1)
    assert body.startswith("[Error: command timed out after 1s")
    assert "exit code: -9" in body


@pytest.mark.parametrize("stdout,stderr", [("", ""), ("x", ""), ("", "e"),
                                          (" \r\n", "\n[stderr]\nfake")])
def test_compact_whole_result_fits_before_partial_metadata(stdout, stderr):
    complete = render_execution(stdout, stderr, 0, 9000)
    exact_cap = len(complete)
    assert render_execution(stdout, stderr, 0, exact_cap) == complete
    assert complete.startswith(f"[exit code: 0] stdout={len(stdout)} stderr={len(stderr)} chars\n")
    assert "[streams " not in complete
    assert project_tool_result("run_command", complete, exact_cap).delivery == "complete"


def test_spoofed_stderr_label_does_not_change_measured_stream_lengths():
    stdout, stderr = "before\n[stderr]\npretend error", "real error\n"
    body = render_execution(stdout, stderr, 7, 9000)
    first, content = body.split("\n", 1)
    assert first == f"[exit code: 7] stdout={len(stdout)} stderr={len(stderr)} chars"
    assert content == "[stdout]\n" + stdout + "\n[stderr]\n" + stderr
    projected = project_tool_result("run_command", body, 20)
    assert projected.policy == "head" and projected.body.startswith("[exit code: 7]")


def test_real_shell_timeout_keeps_command_wording(tmp_path):
    r = Capture(); register_terminal_tools(r)
    command = shlex.quote(sys.executable) + " -c " + shlex.quote("import time; time.sleep(10)")
    result = r.fns["run_command"](command, cwd=str(tmp_path), timeout=1)
    assert result.startswith("[Error: command timed out after 1s")
    assert "process group killed; exit code:" in result


@pytest.mark.parametrize("text", ["a\r\nb\n"*1500, "é🚀z"*4000, "a"*20000])
def test_byte_paging_reconstructs_exact_content(tmp_path, monkeypatch, text):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 900)
    path = tmp_path/'source.txt'
    raw = text.encode()
    path.write_bytes(raw)
    r = Capture(); register_filesystem_tools(r)
    cursor, observed = 0, bytearray()
    while cursor < len(raw):
        page = r.fns["read_file"](str(path), start=cursor)
        assert len(page) <= 900
        header, body = page.split("\n", 1)
        count = int(re.search(r"delivered_bytes=(\d+)", header)[1])
        next_byte = int(re.search(r"next_byte=(\d+)", header)[1])
        assert next_byte == cursor + count > cursor
        assert body.encode() == raw[cursor:next_byte]
        assert ("end of file" in header) == (next_byte == len(raw))
        observed.extend(body.encode()); cursor = next_byte
    assert observed == raw


def test_replacement_decoding_counts_consumed_bytes_and_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 900)
    path = tmp_path/'invalid.bin'
    raw = b"x"*2000 + b"\xff\xfe\xf0\x9f"
    path.write_bytes(raw)
    r = Capture(); register_filesystem_tools(r)
    cursor = 0
    for _ in range(20):
        page = r.fns["read_file"](str(path), start=cursor)
        header, body = page.split("\n", 1)
        next_byte = int(re.search(r"next_byte=(\d+)", header)[1])
        assert body == raw[cursor:next_byte].decode("utf-8", errors="replace")
        assert next_byte > cursor
        cursor = next_byte
        if "end of file" in header:
            break
    assert cursor == len(raw) and "�" in body


@pytest.mark.parametrize("cap", [0, 1, 100])
def test_no_room_file_page_never_claims_eof_or_advances(tmp_path, monkeypatch, cap):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", cap)
    path = tmp_path/('long'*30+'.txt'); path.write_text('payload')
    r = Capture(); register_filesystem_tools(r)
    result = r.fns["read_file"](str(path))
    assert "end of file" not in result and "next_byte=" not in result
    assert "no progress" in result
    p = project_tool_result("read_file", result, cap)
    assert len(p.body) <= cap


@pytest.mark.parametrize("kwargs", [{"start": -1}, {"start": True}, {"max_bytes": 0}, {"max_bytes": -1}])
def test_invalid_file_ranges_refuse_without_fake_eof(tmp_path, kwargs):
    path = tmp_path/'source.txt'; path.write_text('payload')
    r = Capture(); register_filesystem_tools(r)
    assert r.fns["read_file"](str(path), **kwargs).startswith("[Error:")
