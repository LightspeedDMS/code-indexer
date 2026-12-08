"""The wiki tests mount its router outside a started feature; each runs with
an access projection that restricts nothing unless it installs the core's."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _wiki_library_projection(wiki_library_projection: None) -> None:
    return None
