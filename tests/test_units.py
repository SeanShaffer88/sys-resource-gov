import pytest

from sysgov.units import format_bytes, parse_percent, parse_size


@pytest.mark.parametrize(
    "text,expected",
    [
        ("512", 512),
        ("1B", 1),
        ("1K", 1024),
        ("512k", 512 * 1024),
        ("2M", 2 * 1024**2),
        ("2G", 2 * 1024**3),
        ("1.5G", int(1.5 * 1024**3)),
        ("1TB", 1024**4),
        ("256MiB", 256 * 1024**2),
        (" 3g ", 3 * 1024**3),
    ],
)
def test_parse_size_valid(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "abc", "10XB", "0", "-5G", "G"])
def test_parse_size_invalid(text):
    with pytest.raises(ValueError):
        parse_size(text)


@pytest.mark.parametrize(
    "text,expected",
    [("50", 50.0), ("0.5", 0.5), ("100", 100.0), ("33.3", 33.3)],
)
def test_parse_percent_valid(text, expected):
    assert parse_percent(text) == expected


@pytest.mark.parametrize("text", ["0", "-1", "100.1", "abc", ""])
def test_parse_percent_invalid(text):
    with pytest.raises(ValueError):
        parse_percent(text)


@pytest.mark.parametrize(
    "num,expected",
    [
        (0, "0 B"),
        (512, "512 B"),
        (2048, "2.0 KiB"),
        (5 * 1024**2, "5.0 MiB"),
        (2 * 1024**3, "2.0 GiB"),
    ],
)
def test_format_bytes(num, expected):
    assert format_bytes(num) == expected
