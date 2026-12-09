"""Error handling of POST /api/image-analysis (no live provider calls)."""
from fastapi.testclient import TestClient

from app import main as app_main
from app.main import app
from app.provider_errors import AllProvidersUnavailable


def test_image_analysis_unavailable_provider_returns_503(monkeypatch):
    async def unavailable(*args, **kwargs):
        raise AllProvidersUnavailable('все модели анализа недоступны', 'provider', 60)
    monkeypatch.setattr(app_main, 'analyze_source_image', unavailable)
    client = TestClient(app)
    r = client.post('/api/image-analysis',
                    json={'document_id': 1, 'image_url': 'https://example.org/a.jpg'})
    assert r.status_code == 503, r.text
    assert 'недоступен' in r.json()['detail']


def test_image_analysis_unknown_document_returns_422():
    client = TestClient(app)
    r = client.post('/api/image-analysis',
                    json={'document_id': 999999,
                          'image_url': 'https://example.org/a.jpg'})
    assert r.status_code == 422, r.text
