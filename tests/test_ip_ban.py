"""
Unit tests for the webserver IP banlist (bot.services.ip_ban_service).

Covers the pure logic only — address validation, the private-space guard and
duration parsing. The Cloudflare client and the DB layer are exercised against
the live services.

The private-space guard is the important one here: every request arriving
through the reverse proxy has a docker-internal socket peer, so a
misconfiguration that loses the forwarded header would make the proxy itself
look like the abuser. Banning it takes the whole site down.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ip_ban.py -v
"""

import os
import sys
from datetime import timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ip_ban_service import (  # noqa: E402
    format_ban_line,
    is_bannable,
    normalize_ip,
    parse_duration,
)

# --------------------------------------------------------------------------- #
# normalize_ip
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("8.8.8.8", "8.8.8.8"),
        ("  1.2.3.4  ", "1.2.3.4"),
        ("2001:db8::1", "2001:db8::1"),
        ("203.0.113.0/24", "203.0.113.0/24"),
    ],
)
def test_valid_addresses_pass_through(raw, expected):
    assert normalize_ip(raw) == expected


def test_ipv6_is_canonicalised():
    """
    Two spellings of one address must collapse, or a ban on one form would let
    the other straight through.
    """
    assert normalize_ip("2001:DB8:0:0:0:0:0:1") == normalize_ip("2001:db8::1")


def test_cidr_host_bits_are_normalised():
    assert normalize_ip("203.0.113.55/24") == "203.0.113.0/24"


@pytest.mark.parametrize(
    "bad", [None, "", "   ", "not-an-ip", "999.1.1.1", "1.2.3", "1.2.3.4/99", "; DROP TABLE"]
)
def test_garbage_is_rejected(bad):
    assert normalize_ip(bad) is None


# --------------------------------------------------------------------------- #
# is_bannable — the site-outage guard
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111"])
def test_public_addresses_are_bannable(ip):
    assert is_bannable(ip) is True


@pytest.mark.parametrize("ip", ["203.0.113.7", "198.51.100.1", "2001:db8::1"])
def test_documentation_ranges_are_not_bannable(ip):
    """
    TEST-NET and the 2001:db8:: documentation prefix are reserved, so real
    traffic never originates there. Anything claiming to is spoofed, and
    banning it would only bloat the list.
    """
    assert is_bannable(ip) is False


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # loopback
        "10.0.0.5",  # private
        "172.17.0.2",  # docker bridge — what the reverse proxy looks like
        "192.168.1.1",  # private
        "169.254.1.1",  # link-local
        "::1",  # ipv6 loopback
        "fe80::1",  # ipv6 link-local
        "0.0.0.0",  # unspecified
    ],
)
def test_infrastructure_addresses_are_never_bannable(ip):
    assert is_bannable(ip) is False


def test_private_cidr_is_not_bannable():
    assert is_bannable("10.0.0.0/8") is False


def test_garbage_is_not_bannable():
    assert is_bannable("nonsense") is False
    assert is_bannable(None) is False


# --------------------------------------------------------------------------- #
# parse_duration
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,seconds",
    [("30m", 1800), ("1h", 3600), ("24h", 86400), ("7d", 604800), ("2w", 1209600)],
)
def test_durations_parse(text, seconds):
    assert parse_duration(text) == timedelta(seconds=seconds)


def test_uppercase_and_spacing_tolerated():
    assert parse_duration("  12H  ") == timedelta(hours=12)


@pytest.mark.parametrize("text", ["perm", "permanent", "forever", "trvale", None, ""])
def test_permanent_forms_return_none(text):
    assert parse_duration(text) is None


@pytest.mark.parametrize("bad", ["abc", "10x", "-5h", "0d", "h", "5"])
def test_unparseable_input_falls_back_to_permanent(bad):
    """
    A typo must not silently produce a short ban that quietly lapses — a
    permanent ban is visible and a human will correct it.
    """
    assert parse_duration(bad) is None


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def test_ban_line_marks_edge_enforcement():
    on_edge = format_ban_line(
        {"ip": "8.8.8.8", "reason": "spam", "cf_rule_id": "abc", "hits_blocked": 3}
    )
    local_only = format_ban_line(
        {"ip": "8.8.8.8", "reason": "spam", "cf_rule_id": None, "hits_blocked": 3}
    )
    assert on_edge != local_only
    assert "☁️" in on_edge
    assert "🖥️" in local_only


def test_ban_line_handles_missing_reason():
    assert "bez důvodu" in format_ban_line({"ip": "8.8.8.8", "reason": "", "hits_blocked": 0})


def test_permanent_ban_says_so():
    line = format_ban_line({"ip": "8.8.8.8", "reason": "x", "expires_at": None})
    assert "trvale" in line
