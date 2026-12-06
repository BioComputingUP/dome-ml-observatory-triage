"""Tests for scripts/check_no_absolute_paths.py: what counts as a machine-specific path.

The check is step 1 of every refresh, so a false positive stops the refresh as surely as a real
path would, and a false negative lets a repository that runs on one laptop be committed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import check_no_absolute_paths as check  # noqa: E402


def hits(tmp_path: Path, text: str) -> list[str]:
    path = tmp_path / "file.yaml"
    path.write_text(text, encoding="utf-8")
    return [label for _, label, _ in check.scan(path)]


@pytest.mark.parametrize("line", [
    "input: " + "/ho" + "me/someone/PhD_Code/data.csv",
    'path = "' + "/ho" + 'me/someone/x"',
    "DATA=" + "/ho" + "me/someone/x",
    "a:" + "/ho" + "me/someone/bin",
    "file://" + "/ho" + "me/someone/x",
    "root: " + "/Us" + "ers/someone/x",
])
def test_a_home_directory_is_caught_wherever_a_path_can_start(tmp_path, line):
    assert hits(tmp_path, line)


@pytest.mark.parametrize("line", [
    # The data-resources vocabulary's PanoramaWeb address: the false positive of 2026-11-25.
    '"url": "https://panoramaweb.org/project' + "/ho" + 'me/begin.view"',
    "see https://example.org/docs" + "/Us" + "ers/guide.html",
    "container path /app/data/x.csv",
])
def test_a_url_or_container_path_is_not_a_home_directory(tmp_path, line):
    assert hits(tmp_path, line) == []


def test_this_repository_is_clean():
    assert [(str(p), n) for p in check.tracked_files() for n, _, _ in check.scan(p)] == []
