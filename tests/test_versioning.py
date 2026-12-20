"""Tests for flashline/versioning.py (semantic version parsing and comparison)."""
import pytest

from flashline.versioning import Version, compare_versions, is_valid_version, read_version_file


@pytest.mark.parametrize("text, expected", [
    ("1.2.3", (1, 2, 3, None)),
    ("v1.2.3", (1, 2, 3, None)),
    ("1.2", (1, 2, 0, None)),
    ("1.2.3-rc.1", (1, 2, 3, "rc.1")),
    ("1.2.3+build5", (1, 2, 3, None)),  # build metadata is accepted and ignored
])
def test_parse_forms(text, expected):
    v = Version(text)
    assert (v.major, v.minor, v.patch, v.pre) == expected


def test_ordering_release_and_prerelease():
    assert Version("1.2.3-rc.1") < Version("1.2.3")
    assert Version("1.2.3") < Version("1.2.4")
    assert Version("1.2.9") < Version("1.10.0")
    assert Version("1.10.0") > Version("1.9.0")


def test_prerelease_identifier_ordering():
    assert Version("1.0.0-alpha") < Version("1.0.0-beta")
    assert Version("1.0.0-rc.2") < Version("1.0.0-rc.10")  # numeric identifiers compare as numbers
    assert Version("1.0.0-1") < Version("1.0.0-alpha")      # numeric sorts before alphanumeric


def test_equality_short_form_matches_full():
    assert Version("1.2") == Version("1.2.0")
    assert hash(Version("1.2")) == hash(Version("1.2.0"))
    assert Version("v1.2.0") == Version("1.2.0")


@pytest.mark.parametrize("bad", ["", "abc", "1.2.3.4", "1.x", "1.2.3-", "x1.2.3"])
def test_invalid_strings_raise(bad):
    with pytest.raises(ValueError):
        Version(bad)
    assert is_valid_version(bad) is False


def test_invalid_none_raises():
    with pytest.raises(ValueError):
        Version(None)


def test_compare_versions():
    assert compare_versions("1.2.0", "1.3.0") == -1
    assert compare_versions("1.2", "1.2.0") == 0
    assert compare_versions("1.3.0", "1.2.9") == 1
    assert compare_versions("1.2.3-rc.1", "1.2.3") == -1


def test_read_version_file(tmp_path):
    f = tmp_path / "version.txt"
    f.write_text("1.2.0\n", encoding="utf-8")
    assert read_version_file(f) == "1.2.0"


def test_read_version_file_rejects_garbage(tmp_path):
    f = tmp_path / "version.txt"
    f.write_text("not a version\n", encoding="utf-8")
    with pytest.raises(ValueError):
        read_version_file(f)
