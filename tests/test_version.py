from importlib.metadata import version

from openspline_server import __version__
from openspline_server.app import create_app
from openspline_server.config import Settings


def test_server_version_matches_package_metadata(tmp_path):
    assert __version__ == version("openspline-server")

    app = create_app(Settings(backend="test", runtime_dir=str(tmp_path)))

    assert app.openapi()["info"]["version"] == __version__
