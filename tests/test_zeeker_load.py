"""The resource must load the way zeeker loads it, not only the way pytest does.

Zeeker builds a module from the file with importlib and never registers it
in ``sys.modules``. Code that is fine under a normal import can fail there
(a module-level ``@dataclass`` is the classic case), and only a real build
would show it. This test goes through zeeker's own loader.
"""

from pathlib import Path

from zeeker.core.database.processor import ResourceProcessor
from zeeker.core.schema import SchemaManager

RESOURCES = Path(__file__).resolve().parent.parent / "resources"


def test_zeeker_can_load_the_resource_module():
    processor = ResourceProcessor(RESOURCES, SchemaManager())
    try:
        result = processor._load_resource_module("hansard_reports")
        assert result.is_valid, result.errors
        assert callable(result.data.fetch_data)
    finally:
        processor.clear_build_caches()
