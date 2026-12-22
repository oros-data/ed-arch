"""Find the modules of a processor package once, at startup, and look one up by an untrusted name.

Two packages hold one module per name: processor/sources (one module per
platform, which normalizes) and processor/platform_types (one module per
platform type, which stores). Both follow the same rule, kept here so they cannot drift:
discover lists the package directory once with pkgutil and maps each public
module name to its required function; lookup only reads that map, after
replacing each hyphen with an underscore, so an untrusted name such as ../x,
pixel.x or an empty one finds nothing and nothing is ever imported by name.
Names starting with _ are private helpers and are skipped, and a public module
without the required callable stops startup with ValueError, since it would
otherwise drop its work silently.
"""

import importlib
import pkgutil
from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import Any


def discover(package: str, path: Iterable[str], function: str, usage: str, kind: str) -> Mapping[str, Callable]:
    """Import every public module of the package at path and return its name to function map.

    function is the attribute every module must expose, usage how its call
    reads in the error message (for example normalize(receipt)) and kind what
    the module is (for example platform module).
    """
    found = {}
    for module_info in sorted(pkgutil.iter_modules(path), key=lambda item: item.name):
        if module_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{package}.{module_info.name}")
        handler = getattr(module, function, None)
        if not callable(handler):
            raise ValueError(
                f"{kind} {package}.{module_info.name} has no {usage} function; "
                "add one or prefix the module name with _ if it is a helper"
            )
        found[module_info.name] = handler
    return MappingProxyType(found)


def lookup(name: Any, found: Mapping[str, Callable]) -> Callable | None:
    """Return the function of the module named name with hyphens read as underscores, or None."""
    return found.get(name.replace("-", "_")) if isinstance(name, str) else None
