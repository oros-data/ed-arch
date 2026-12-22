"""Platform modules: one module per source, named after the source slug, found at startup.

Each module processor/sources/<source>.py exposes a pure function
normalize(receipt) that takes a receipt document as the receiver stores it and
returns its list of lib.domain.normalized.NormalizedEvent. The module holds
everything about its platform: the JSON paths, the time format, whether a list
in the payload becomes one event per element or stays inside one event, and
which values are identifiers. It builds each event with
processor.payload.build_event.

The source name comes from the receiver's request path, so it is untrusted and
is never imported: discover lists this package's directory once, at import,
and SOURCES maps each module name to its normalize function. normalizer_for
only looks a name up in that map, after replacing each hyphen with an
underscore (the rule lives in processor/modules.py and is shared with the
platform type modules of processor/platform_types), so a name such as ../x,
pixel.x or an empty one finds nothing. A module name must be a Python
identifier, so the slug google-ads is served by google_ads.py, and a slug with
underscores and its hyphenated twin (google_ads and google-ads) reach the same
module. Names starting with _ are private helpers and are skipped; a module
without a callable normalize stops startup with ValueError, since it would
otherwise drop that source's events silently.
"""

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from lib.domain.normalized import NormalizedEvent
from processor import modules

Normalizer = Callable[[Mapping[str, Any]], list[NormalizedEvent]]


def discover(package: str, path: Iterable[str]) -> Mapping[str, Normalizer]:
    """Import every public module of the package at path and return its name to normalize function map."""
    return modules.discover(package, path, "normalize", "normalize(receipt)", "platform module")


SOURCES = discover(__name__, __path__)


def normalizer_for(source: Any, sources: Mapping[str, Normalizer] = SOURCES) -> Normalizer | None:
    """Return the normalize function of the module named source with hyphens read as underscores, or None."""
    return modules.lookup(source, sources)
