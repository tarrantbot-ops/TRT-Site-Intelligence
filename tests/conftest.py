"""Test-local state even when a developer's shell has deployment variables."""
import os
import tempfile

import pytest

# app.main exposes an ASGI object at import time. Never let collection open a
# developer's chosen data directory or start durable workers.
_import_root = tempfile.TemporaryDirectory(prefix="site-portal-test-import-")
os.environ["SITE_PORTAL_DATA_ROOT"] = _import_root.name
os.environ["TRT_SITE_INTELLIGENCE_ENABLED"] = "0"
os.environ.pop("SITE_PORTAL_IMPORT_USERS_JSON", None)
os.environ.pop("SITE_PORTAL_IMPORT_PROJECTS_JSON", None)


@pytest.fixture
def project_registry(tmp_path):
    from app.auth import Store
    from app.projects import Projects
    return Projects(Store(tmp_path / "portal"))
