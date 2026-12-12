"""Shared test setup.

Zeeker puts the resources/ directory on sys.path while it loads a resource
module, so resource files import their siblings by bare name
(``import openhansard``). Tests need the same directory on sys.path.

No test touches the network: every client is built on ``FakeApi``, an
httpx mock transport, and ``no_network`` fails any test that builds a
client without one.
"""

import sys
from pathlib import Path

import httpx
import pytest

RESOURCES_DIR = Path(__file__).resolve().parent.parent / "resources"
if str(RESOURCES_DIR) not in sys.path:
    sys.path.insert(0, str(RESOURCES_DIR))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(self, request, *args, **kwargs):
        raise AssertionError(f"test tried to reach the network: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
