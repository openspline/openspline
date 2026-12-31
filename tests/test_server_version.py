from importlib.metadata import version

from fastapi.testclient import TestClient

from openspline_server import __version__
from openspline_server.app import create_app
from openspline_server.config import Settings


def test_openapi_reports_installed_server_version(tmp_path):
    client = TestClient(create_app(Settings(backend="test", runtime_dir=str(tmp_path))))
    response = client.get("/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["version"] == __version__ == version("openspline-server")
