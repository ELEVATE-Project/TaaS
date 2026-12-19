from tests.conftest import make_settings
from translation_service.main import create_app


def test_the_app_builds_from_valid_settings():
    app = create_app(make_settings())
    assert app.title == "translation-service"
