"""Приём списка сохраняет исходный хост и отклоняет IP после нормализации."""

from __future__ import annotations

import pytest

from ahrefs_cases.intake.normalize import DomainRejected, normalize_domain, to_unicode
from ahrefs_cases.intake.rejections import RejectReason


def test_double_slash_in_path_keeps_original_host() -> None:
    assert normalize_domain("a.ru/p//b.ru") == "a.ru"


def test_www_prefix_does_not_hide_ip_address() -> None:
    result = normalize_domain("www.127.0.0.1")

    assert isinstance(result, DomainRejected)
    assert result.reason is RejectReason.IP_ADDRESS
    assert result.detail == "127.0.0.1"


@pytest.mark.parametrize(
    "address",
    [
        "a.ru/p/https://b.ru",
        "a.ru?next=https://b.ru",
        "a.ru#//b.ru",
        "a.ru:8080/p//b.ru",
    ],
)
def test_embedded_address_cannot_replace_host(address: str) -> None:
    assert normalize_domain(address) == "a.ru"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("//b.ru/p", "b.ru"),
        ("HTTPS://WWW.B.RU:443/p", "b.ru"),
        ("b.ru:8080/p", "b.ru"),
        ("www.com", "www.com"),
        ("https://www.пример.рф/путь", "xn--e1afmkfd.xn--p1ai"),
        ("xn--e1afmkfd.xn--p1ai", "xn--e1afmkfd.xn--p1ai"),
    ],
)
def test_existing_host_forms_keep_canonical_name(address: str, expected: str) -> None:
    assert normalize_domain(address) == expected


def test_cyrillic_host_round_trip() -> None:
    host = normalize_domain("ПРИМЕР.РФ")

    assert host == "xn--e1afmkfd.xn--p1ai"
    assert to_unicode(host) == "пример.рф"
