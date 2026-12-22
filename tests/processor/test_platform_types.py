"""Tests for finding platform type modules by sources.type in processor/platform_types/__init__.py."""

import sys

import pytest

from processor import platform_types


def write_package(root, name, modules):
    """Write a package called name under root with the given module sources and return its directory."""
    package = root / name
    package.mkdir()
    (package / "__init__.py").write_text('"""Test package."""\n', encoding="utf-8")
    for module, text in modules.items():
        (package / f"{module}.py").write_text(text, encoding="utf-8")
    return package


STORE_MODULE = '"""Fake."""\n\n\ndef store(connection, stored):\n    """Store nothing."""\n    return None\n'


def test_no_type_has_a_module_yet():
    """The pixel and every other current type are stored by the common core alone."""
    assert dict(platform_types.TYPES) == {}
    assert platform_types.type_store_for("pixel") is None
    assert platform_types.type_store_for("unknown") is None


def test_types_map_is_read_only():
    """The discovered modules cannot be replaced at runtime."""
    with pytest.raises(TypeError):
        platform_types.TYPES["evil"] = print


def test_discover_finds_store_and_skips_private_modules(tmp_path, monkeypatch):
    """A public module exposing store is a type; a module whose name starts with _ is a helper."""
    package = write_package(tmp_path, "fake_types_ok", {"crm": STORE_MODULE, "_helpers": '"""Helper."""\n'})
    monkeypatch.syspath_prepend(str(tmp_path))
    found = platform_types.discover("fake_types_ok", [str(package)])
    assert list(found) == ["crm"]
    assert platform_types.type_store_for("crm", found) is found["crm"]


def test_discover_refuses_a_module_without_store(tmp_path, monkeypatch):
    """A public module without a callable store stops startup instead of silently skipping its tables."""
    package = write_package(tmp_path, "fake_types_bad", {"crm": '"""Fake."""\n\nstore = 1\n'})
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ValueError, match=r"platform type module fake_types_bad.crm has no store\(connection, stored\)"):
        platform_types.discover("fake_types_bad", [str(package)])


def test_type_lookup_follows_the_source_rule(tmp_path, monkeypatch):
    """A hyphenated type reaches its underscore module; hostile or private names reach nothing."""
    package = write_package(tmp_path, "fake_types_rule", {"meta_ads": STORE_MODULE, "_private": STORE_MODULE})
    monkeypatch.syspath_prepend(str(tmp_path))
    found = platform_types.discover("fake_types_rule", [str(package)])
    assert platform_types.type_store_for("meta-ads", found) is found["meta_ads"]
    assert platform_types.type_store_for("meta_ads", found) is found["meta_ads"]
    for name in ["", "-private", "_private", "../meta_ads", "meta.ads", "Meta-Ads", "meta-ads ", None, 5]:
        assert platform_types.type_store_for(name, found) is None


def test_lookup_never_imports():
    """Looking up a type that matches no module imports nothing new."""
    before = set(sys.modules)
    platform_types.type_store_for("processor.platform_types.not_there")
    platform_types.type_store_for("json")
    assert set(sys.modules) == before
