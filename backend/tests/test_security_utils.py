"""Filename sanitization (upload validation lives in test_upload_safety.py)."""
from __future__ import annotations

from security_utils import sanitize_filename


class TestSanitizeFilename:
    def test_strips_directory_components(self):
        out = sanitize_filename("../../etc/passwd")
        assert ".." not in out
        assert "/" not in out
        assert "\\" not in out

    def test_replaces_special_chars(self):
        out = sanitize_filename("evil$file;name?.csv")
        # Special chars collapsed to underscores
        assert "$" not in out
        assert ";" not in out
        assert "?" not in out
        assert out.endswith(".csv")

    def test_prepends_uuid_prefix(self):
        out = sanitize_filename("report.pdf")
        assert "_report.pdf" in out
        # 12-char hex prefix
        prefix = out.split("_", 1)[0]
        assert len(prefix) == 12
        int(prefix, 16)  # hex parseable

    def test_handles_empty_input(self):
        out = sanitize_filename("")
        assert out.endswith("upload.bin")

    def test_two_calls_produce_different_names(self):
        a = sanitize_filename("x.pdf")
        b = sanitize_filename("x.pdf")
        assert a != b
