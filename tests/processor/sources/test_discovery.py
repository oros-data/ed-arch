"""Tests for finding platform modules by source name in processor/sources/__init__.py."""

import sys

import pytest

from lib.domain.events import UNMAPPED
from processor import normalize, sources
from processor.sources import pixel


def test_pixel_is_discovered_from_the_package_directory():
    """The package directory lists the pixel module and nothing private or shared."""
    assert dict(sources.SOURCES) == {"pixel": pixel.normalize}


def test_sources_map_is_read_only():
    """The discovered modules cannot be replaced at runtime."""
    with pytest.raises(TypeError):
        sources.SOURCES["evil"] = pixel.normalize


@pytest.mark.parametrize(
    "name",
    [
        "",
        "../x",
        "../pixel",
        "pixel/../pixel",
        "pixel.x",
        ".pixel",
        "processor.sources.pixel",
        "os",
        "payload",
        "__init__",
        "_private",
        "Pixel",
        "pixel ",
        "pixel\x00",
        None,
        5,
    ],
)
def test_hostile_or_unknown_names_find_no_module(name, make_receipt):
    """Only an exact module name finds a module; anything else gives the single unmapped event."""
    assert sources.normalizer_for(name) is None
    if isinstance(name, str):
        [event] = normalize.normalize_receipt(make_receipt({"data": {}}, source=name))
        assert event.event.name == UNMAPPED


def test_lookup_never_imports(monkeypatch):
    """Looking up a name that matches no module imports nothing new."""
    before = set(sys.modules)
    sources.normalizer_for("processor.sources.not_there")
    sources.normalizer_for("json")
    assert set(sys.modules) == before


def write_package(root, name, modules):
    """Write a package called name under root with the given module sources and return its directory."""
    package = root / name
    package.mkdir()
    (package / "__init__.py").write_text('"""Test package."""\n', encoding="utf-8")
    for module, text in modules.items():
        (package / f"{module}.py").write_text(text, encoding="utf-8")
    return package


def test_discover_skips_private_modules(tmp_path, monkeypatch):
    """A module whose name starts with _ is a helper and is not a source."""
    package = write_package(
        tmp_path,
        "fake_sources_ok",
        {
            "crm": '"""Fake."""\n\n\ndef normalize(receipt):\n    """Return nothing."""\n    return []\n',
            "_helpers": '"""Helper."""\n',
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    found = sources.discover("fake_sources_ok", [str(package)])
    assert list(found) == ["crm"]
    assert found["crm"]({}) == []


def test_discover_refuses_a_module_without_normalize(tmp_path, monkeypatch):
    """A public module without a callable normalize stops startup instead of dropping its events."""
    package = write_package(tmp_path, "fake_sources_bad", {"crm": '"""Fake."""\n\nnormalize = 1\n'})
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ValueError, match="fake_sources_bad.crm has no normalize"):
        sources.discover("fake_sources_bad", [str(package)])


def test_hyphenated_slug_reaches_the_underscore_module(tmp_path, monkeypatch, make_receipt):
    """The slug google-ads and its underscore twin reach google_ads, and nothing else does."""
    package = write_package(
        tmp_path,
        "fake_sources_hyphen",
        {"google_ads": '"""Fake."""\n\n\ndef normalize(receipt):\n    """Return nothing."""\n    return []\n'},
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    found = sources.discover("fake_sources_hyphen", [str(package)])
    expected = found["google_ads"]
    assert sources.normalizer_for("google-ads", found) is expected
    assert sources.normalizer_for("google_ads", found) is expected
    assert normalize.normalize_receipt(make_receipt({"data": {}}, source="google-ads"), found) == []
    for name in ["google-ads-", "-google_ads", "google--ads", "google-ads/..", "google.ads", "Google-Ads"]:
        assert sources.normalizer_for(name, found) is None


def test_hyphen_does_not_reach_private_modules(tmp_path, monkeypatch):
    """A hyphen cannot be used to reach a module whose name starts with _."""
    package = write_package(
        tmp_path,
        "fake_sources_private",
        {"_helper": '"""Helper."""\n\n\ndef normalize(receipt):\n    """Return nothing."""\n    return []\n'},
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    found = sources.discover("fake_sources_private", [str(package)])
    assert sources.normalizer_for("-helper", found) is None
