import asyncio
import json

import pytest

from app import config, provider_router
from app.codex_provider import ResearchResponse
from app.opencode_provider import collect_text, extract_json
from app.provider_errors import ProviderNotInstalled, QuotaExceeded, quota_snippet

OK = ResearchResponse.model_validate({'institutions':[{'name':'Библиотека','category':'библиотека','locality':'Королёв','address':'ул. Тестовая, 1','sources':['https://example.org/library'],'uncertainty':'тест'}]})

@pytest.fixture(autouse=True)
def auto_mode(monkeypatch):
    monkeypatch.setattr(config, 'RESEARCH_PROVIDER', 'auto')
    monkeypatch.setattr(config, 'CODEX_QUOTA_COOLDOWN', 60)
    provider_router.reset_state()
    yield
    provider_router.reset_state()

class FakeCodex:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0
    async def research(self, task):
        self.calls += 1
        if self.error:
            raise self.error
        return OK

class FakeOpenCode:
    def __init__(self):
        self.calls = 0
    async def research(self, task):
        self.calls += 1
        return OK


def test_quota_detection_matches_codex_messages():
    assert quota_snippet("You've hit your usage limit. Upgrade to Plus to continue using Codex")
    assert quota_snippet('{"error":{"type":"usage_limit_exceeded","message":"x"}}')
    assert quota_snippet('workspace_member_credits_depleted')
    assert quota_snippet('quota_exceeded')
    assert quota_snippet('HTTP status 429: Too Many Requests')
    assert quota_snippet('Codex не создал итоговый JSON') is None


def test_extract_json_skips_prose_and_fences():
    value = extract_json('Вот результат:\n```json\n{"institutions": []}\n```')
    assert value == {'institutions': []}
    assert extract_json('text {"a": {"b": 1}} tail') == {'a': {'b': 1}}
    try:
        extract_json('совсем без json')
    except ValueError:
        pass
    else:
        raise AssertionError('ожидалась ошибка разбора')


def test_collect_text_uses_last_assistant_message():
    def event(kind, **part):
        return json.dumps({'type': kind, 'part': part}, ensure_ascii=False)
    stdout = '\n'.join([
        event('text', messageID='m1', text='Сейчас поищу.'),
        event('text', messageID='m2', text='{"institutions": '),
        event('text', messageID='m2', text='[]}'),
        json.dumps({'type':'error','error':{'message':'служебная ошибка'}}),
    ]).encode()
    text, errors = collect_text(stdout)
    assert text == '{"institutions": []}'
    assert errors == ['служебная ошибка']


def test_router_switches_to_opencode_after_quota():
    provider_router.reset_state()
    codex = FakeCodex(QuotaExceeded('Codex: исчерпан лимит — usage limit'))
    opencode = FakeOpenCode()
    router = provider_router.ResearchProvider('.', codex=codex, opencode=opencode)
    first = asyncio.run(router.research('первое'))
    assert first.institutions[0].name == 'Библиотека'
    assert router.last_provider == 'opencode'
    assert codex.calls == 1 and opencode.calls == 1
    second = provider_router.ResearchProvider('.', codex=codex, opencode=opencode)
    asyncio.run(second.research('второе'))
    assert codex.calls == 1, 'Codex должен оставаться отключённым на время cooldown'
    assert second.last_provider == 'opencode'
    # The durable provider state marks Codex unavailable for the cooldown and
    # records why, so a restarted router reads the same blocked state from SQLite.
    status = provider_router.provider_status()
    codex_rows = [e for e in status['endpoints'] if e['provider'] == 'codex']
    assert codex_rows, 'статус провайдеров должен содержать эндпоинт Codex'
    assert all(e['available'] is False for e in codex_rows), \
        'Codex должен быть помечен недоступным на время cooldown'
    assert any(r['provider'] == 'codex' and r['reason'] == 'quota'
               for r in status['switch_reasons']), \
        'причина переключения на OpenCode — исчерпанный лимит Codex'
    provider_router.reset_state()


def test_router_falls_back_when_codex_is_missing():
    provider_router.reset_state()
    codex = FakeCodex(ProviderNotInstalled('Codex CLI не найден'))
    opencode = FakeOpenCode()
    router = provider_router.ResearchProvider('.', codex=codex, opencode=opencode)
    asyncio.run(router.research('задание'))
    assert router.last_provider == 'opencode'
    provider_router.reset_state()


def test_router_uses_codex_when_it_works():
    provider_router.reset_state()
    codex = FakeCodex()
    opencode = FakeOpenCode()
    router = provider_router.ResearchProvider('.', codex=codex, opencode=opencode)
    asyncio.run(router.research('задание'))
    assert router.last_provider == 'codex'
    assert codex.calls == 1 and opencode.calls == 0
    provider_router.reset_state()
