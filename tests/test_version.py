from importlib.metadata import version

from fastapi.testclient import TestClient
from openspline_server import __version__
from openspline_server.app import create_app
from openspline_server.config import Settings


def test_openapi_version_matches_installed_package(tmp_path):
    package_version = version("openspline-server")
    assert __version__ == package_version

    client = TestClient(
        create_app(Settings(backend="test", runtime_dir=str(tmp_path / "runtime")))
    )
    response = client.get("/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["version"] == package_version
