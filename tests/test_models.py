"""Tests for flashline/models.py (MAC normalisation)."""
import pytest

from flashline.models import normalize_mac


@pytest.mark.parametrize("raw", [
    "aa-bb-cc-dd-ee-0f",
    "aabbccddee0f",
    "aa:bb:cc:dd:ee:0f",
    "AA:BB:CC:DD:EE:0F",
    "aa bb cc dd ee 0f",
])
def test_normalize_mac_forms(raw):
    expected = "AA:BB:CC:DD:EE:0F"
    assert normalize_mac(raw) == expected


def test_normalize_mac_lowercase_to_upper():
    assert normalize_mac("de:ad:be:ef:00:01") == "DE:AD:BE:EF:00:01"


@pytest.mark.parametrize("raw", ["00:00:00:00:00:00", "00-00-00-00-00-00", "FF:FF:FF:FF:FF:FF"])
def test_normalize_mac_rejects_all_zero_and_all_ff(raw):
    with pytest.raises(ValueError):
        normalize_mac(raw)


@pytest.mark.parametrize("raw", ["AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:FF:00", "AABBCCDDEE", "", None])
def test_normalize_mac_rejects_wrong_length(raw):
    with pytest.raises(ValueError):
        normalize_mac(raw)
