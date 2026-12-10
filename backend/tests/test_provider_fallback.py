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


def test_markdown_url_only_when_unambiguous():
    from app.codex_provider import ResearchItem, EventItem
    from pydantic import ValidationError
    base = {'name': 'Библиотека', 'category': 'библиотека', 'locality': 'Королёв',
            'address': None, 'uncertainty': ''}
    item = ResearchItem.model_validate({**base, 'sources': ['[источник](https://example.org/a?x=1)']})
    assert str(item.sources[0]) == 'https://example.org/a?x=1'
    event = EventItem.model_validate({'url': '[событие](https://example.org/e)',
                                     'quotation': 'текст', 'subject_anchor': 'библиотека'})
    assert str(event.url) == 'https://example.org/e'
    for bad in ('[a](https://example.org/) extra', '[a](https://one/)[b](https://two/)',
                '[a](https://example.org/a(b))', '[a](javascript:alert)'):
        with pytest.raises(ValidationError):
            ResearchItem.model_validate({**base, 'sources': [bad]})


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


def test_invalid_response_survives_fallback_in_provider_call():
    from app.database import SessionLocal
    from app.research_runner import _record_failed_calls
    from app.research_models import ProviderCall
    from sqlalchemy import select

    codex = FakeCodex(ValueError('invalid URL'))
    codex.last_raw = '{"institutions": [{"sources": ["[site](https://example.org/)"]}]}'
    codex.last_schema_version = 'schema-test'
    codex.last_prompt_version = 'prompt-test'
    codex.last_validation_error = 'invalid URL'
    router = provider_router.ResearchProvider('.', codex=codex, opencode=FakeOpenCode())
    asyncio.run(router.research('test'))
    assert router.last_provider == 'opencode'
    with SessionLocal.begin() as session:
        _record_failed_calls(session, 77, router)
        call = session.scalar(select(ProviderCall).where(ProviderCall.job_id == 77))
        assert call.raw_response == codex.last_raw
        assert call.schema_version == 'schema-test'
        assert call.validation_error == 'invalid URL'
        assert call.validated is False and call.error_reason == 'invalid_output'
        # Связь с последующим fallback: видно, кто ответил после отклонения.
        assert call.followup_provider == 'opencode'


class BadAnswerProvider:
    """Провайдер, ответивший непригодным JSON: как реальные CLI-провайдеры,
    сохраняет исходный текст до разбора и отклоняет его на валидации."""

    last_model = 'bad-model'
    last_provider_name = 'codex'

    def __init__(self, raw, exc, kind_methods=('research',)):
        self.raw = raw
        self.exc = exc
        self.kind_methods = kind_methods
        self.calls = 0
        self.last_kind = None
        self.last_provider = self.last_provider_name
        self.last_prompt_version = 'prompt-v'
        self.last_schema_version = 'schema-v'
        self.last_validated = False
        self.last_validation_result = None
        self.last_validation_error = None
        self.last_raw = None

    async def _answer(self):
        self.calls += 1
        self.last_raw = self.raw
        self.last_validation_result = 'rejected'
        self.last_validation_error = str(self.exc)
        raise self.exc

    async def research(self, task):
        return await self._answer()

    async def research_events(self, task):
        return await self._answer()

    async def analyze_image(self, image):
        return await self._answer()


class GoodAnswerProvider:
    last_model = 'good-model'

    async def research(self, task):
        return OK

    async def research_events(self, task):
        from app.codex_provider import EventResponse
        return EventResponse(events=[])

    async def analyze_image(self, image):
        from app.codex_provider import ImageResponse
        return ImageResponse(instrument='не видно', description='', uncertainty='',
                             concert_room='', audience_seats='', ensemble='',
                             students='')


def _failed_calls(job_id):
    from app.database import SessionLocal
    from app.research_models import ProviderCall
    from sqlalchemy import select
    with SessionLocal() as session:
        return [provenance_view(c) for c in session.scalars(
            select(ProviderCall).where(ProviderCall.job_id == job_id)).all()]


def provenance_view(call):
    from types import SimpleNamespace
    return SimpleNamespace(
        kind=call.kind, provider=call.provider, raw_response=call.raw_response,
        schema_version=call.schema_version, prompt_version=call.prompt_version,
        validation_error=call.validation_error, error_reason=call.error_reason,
        validated=call.validated, status=call.status,
        followup_provider=call.followup_provider)


def test_broken_json_answer_preserved_with_fallback_link():
    from app.database import SessionLocal
    from app.research_runner import _record_failed_calls

    broken = '{"institutions": [{'  # обрыв JSON — некорректный JSON
    codex = BadAnswerProvider(broken, ValueError('Expecting value'))
    router = provider_router.ResearchProvider('.', codex=codex,
                                              opencode=GoodAnswerProvider())
    asyncio.run(router.research('задание'))
    assert router.last_provider != 'codex'
    with SessionLocal.begin() as session:
        _record_failed_calls(session, 78, router)
    rows = _failed_calls(78)
    assert len(rows) == 1
    row = rows[0]
    assert row.raw_response == broken
    assert row.kind == 'research' and row.error_reason == 'invalid_output'
    assert row.validation_error == 'Expecting value'
    assert row.schema_version == 'schema-v' and row.prompt_version == 'prompt-v'
    assert row.validated is False and row.status == 'error'
    assert row.followup_provider == router.last_provider


def test_rejected_events_and_image_answers_are_preserved():
    from app.database import SessionLocal
    from app.research_runner import _record_failed_calls

    for method, job_id, expected_kind in (('research_events', 79, 'events'),
                                          ('analyze_image', 80, 'image')):
        provider_router.reset_state()
        bad = BadAnswerProvider('{"partial": tr', ValueError('invalid json'), )
        router = provider_router.ResearchProvider('.', codex=bad,
                                                  opencode=GoodAnswerProvider())
        asyncio.run(getattr(router, method)('задание'))
        with SessionLocal.begin() as session:
            _record_failed_calls(session, job_id, router)
        rows = _failed_calls(job_id)
        assert len(rows) == 1 and rows[0].kind == expected_kind
        assert rows[0].raw_response == '{"partial": tr'
        assert rows[0].followup_provider == router.last_provider
    provider_router.reset_state()


def test_all_providers_rejected_keeps_every_raw_answer():
    from app.database import SessionLocal
    from app.provider_errors import AllProvidersUnavailable
    from app.research_runner import _record_failed_calls

    provider_router.reset_state()
    codex = BadAnswerProvider('{"a": ', ValueError('broken json'))
    opencode_bad = BadAnswerProvider('совсем не json', ValueError('no json'))
    opencode_bad.last_provider_name = 'opencode'
    router = provider_router.ResearchProvider('.', codex=codex, opencode=opencode_bad)
    with pytest.raises(AllProvidersUnavailable):
        asyncio.run(router.research('задание'))
    with SessionLocal.begin() as session:
        _record_failed_calls(session, 81, router)
    rows = {row.provider: row for row in _failed_calls(81)}
    assert set(rows) == {'codex', 'opencode'}
    assert rows['codex'].raw_response == '{"a": '
    assert rows['opencode'].raw_response == 'совсем не json'
    # Успешного продолжения не было — связь с fallback пуста.
    assert all(row.followup_provider is None for row in rows.values())
    provider_router.reset_state()


def test_raw_answer_ceiling_is_declared_not_silent(monkeypatch):
    from app import provenance
    from app.database import SessionLocal
    from app.research_models import ProviderCall
    from sqlalchemy import select

    monkeypatch.setattr(provenance, 'RAW_RESPONSE_LIMIT', 16)
    huge = 'x' * 40
    with SessionLocal.begin() as session:
        call = provenance.create_call(
            session, job_id=82, kind='research', provider='codex', model='m',
            prompt_version='p', schema='s', raw_response=huge, validated=False,
            validation_error='схема нарушена')
        assert call.raw_response == 'x' * 16
        assert 'усечён' in call.validation_error
        assert 'схема нарушена' in call.validation_error


def test_markdown_unwrap_does_not_disturb_url_data():
    from app.codex_provider import _unwrap_markdown_url, ResearchItem
    tricky = ('https://xn--80abaeoqbbrbgf8aea5a2a2z.xn--p1ai/library/biblioteki/'
              'biblioteka-12/?otchet=2026#akt')
    wrapped = f'[Отчёт о концерте]({tricky})'
    assert _unwrap_markdown_url(wrapped) == tricky
    # Целая однозначная ссылка проходит валидацию схемы без искажения адреса.
    base = {'name': 'Библиотека', 'category': 'библиотека', 'locality': 'Королёв',
            'address': None, 'uncertainty': ''}
    item = ResearchItem.model_validate({**base, 'sources': [wrapped]})
    assert str(item.sources[0]) == tricky
    # Обычные URL и строки меняются только при полном совпадении шаблона.
    plain = 'https://example.org/page?q=1#frag'
    assert _unwrap_markdown_url(plain) == plain
    assert _unwrap_markdown_url(None) is None
