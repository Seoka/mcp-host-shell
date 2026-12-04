# SPDX-License-Identifier: MIT
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("version", ROOT / "tools" / "version.py")
version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(version)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "VERSION").write_text("1.2.3\n")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n\n- next\n\n## 1.2.3\n\n- fix\n- more\n\n## 1.2.2\n\n- old\n")
    monkeypatch.setattr(version, "VERSION_FILE", tmp_path / "VERSION")
    monkeypatch.setattr(version, "CHANGELOG", tmp_path / "CHANGELOG.md")
    monkeypatch.setattr(version, "RELEASE_NOTES", tmp_path / "RELEASE_NOTES.md")
    return tmp_path


def test_get_set(repo):
    assert version.get() == "1.2.3"
    version.put("2.0.0-develop")
    assert (repo / "VERSION").read_text() == "2.0.0-develop\n"
    with pytest.raises(SystemExit):
        version.put("2.0")


def test_next_develop():
    assert version.next_develop("1.2.3") == "1.2.4-develop"
    assert version.next_develop("1.2.4-develop") == "1.2.4-develop"


def test_notes(repo):
    assert version.notes("1.2.3") == "- fix\n- more\n"
    assert version.notes("1.2.2") == "- old\n"
    with pytest.raises(SystemExit):
        version.notes("9.9.9")
    (repo / "RELEASE_NOTES.md").write_text("# Release notes\n\n## 1.2.3 - Title\n\nLong text.\n\n## 1.2.30\n\nx\n")
    assert version.notes("1.2.3") == "Long text.\n"
    assert version.notes("1.2.2") == "- old\n"


def test_cli(repo, capsys):
    version.main(["v", "develop"])
    assert capsys.readouterr().out.strip() == "1.2.4-develop"
    with pytest.raises(SystemExit):
        version.main(["v", "check-release"])
    version.main(["v", "set", "1.2.3"])
    version.main(["v", "check-release"])
    version.main(["v", "notes"])
    assert "- fix" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        version.main(["v", "bogus"])


def test_repository_version_is_valid():
    assert version.VALID.fullmatch((ROOT / "VERSION").read_text().strip())
