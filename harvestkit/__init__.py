"""harvestkit — resumable bulk-dataset harvesting engine.

Checkpoint/dedup/paginate/throttle skeleton for source-specific scraper
clients, plus a HuggingFace dataset publisher. See :mod:`harvestkit.engine`
for the full API description.
"""

from harvestkit.engine import (
    MissingParameterError,
    PaginatedHTMLSource,
    PaginatedJSONSource,
    PartitionedJSONSource,
    ReplyError,
    Source,
    MissingDataError,
    Throttle,
    all_sources,
    deep_get,
    get_source,
    redact,
    register,
    run_cli,
)
from harvestkit.manifest import read_manifest
from harvestkit.publish import publish
from harvestkit.version import __version__

__all__ = [
    "Source", "MissingDataError", "ReplyError",
    "PaginatedJSONSource",
    "PartitionedJSONSource",
    "PaginatedHTMLSource",
    "MissingParameterError",
    "register",
    "get_source",
    "all_sources",
    "run_cli",
    "deep_get",
    "redact",
    "Throttle",
    "publish",
    "read_manifest",
    "__version__",
]
