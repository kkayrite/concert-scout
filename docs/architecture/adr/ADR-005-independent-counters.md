# ADR-005: Независимые счётчики попыток, повторов, квоты и переключений

## Статус
Принято (реализовано; дефект `_park` устранён в коммите `9554fb4`).

## Контекст
Прежняя реализация считала и парковку квоты, и технические повторы одним
`attempt_count` и переводила задание в FAILED после `max_attempts` циклов
ожидания — против ТЗ: «ожидание лимита не должно расходовать бюджет обычных
повторов». Требования разделения ситуаций: исчерпание квоты; временная
недоступность; отсутствие провайдеров; временная ошибка выполнения; ошибка
валидации; неисправимая ошибка.

## Решение
Независимые счётчики в `research_jobs` (аддитивные колонки, миграция
совместима):
- `attempt_count` — фактические попытки выполнения (инкремент при захвате
  задания в RUNNING);
- `technical_retries` — технические повторы (единственный потребитель бюджета
  `max_attempts` → FAILED);
- `quota_waits` — переходы в ожидание квоты (без бюджета, backoff
  `retry_base·2^min(k−1,16)` ≤ `retry_max`, max с Retry-After);
- `provider_switches` — смены фактического провайдера (`_note_provider`).

Классификация исходов роутера (`provider_router._call`):
- `QuotaExceeded` → 'quota' (cooldown, групповые лимиты при `shared`);
- `ProviderNotInstalled` → 'not_installed';
- `ProviderUnavailable` → `failure_reason` ('unavailable'/'invalid_output'/
  'timeout'/'error');
- `ValueError` (схема/JSON) → 'invalid_output' (охлаждение эндпоинта);
- прочие `Exception` → 'error'/'timeout' (охлаждение + переключение, бюджет
  задания не тратится);
- все недоступны → `AllProvidersUnavailable(reason=quota|validation|provider,
  retry_after)`; классификация наследует причины заблокированных эндпоинтов.

Неисправимые ошибки (`PERMANENT_ERRORS`: TypeError, AttributeError, NameError,
UnboundLocalError, ImportError, SyntaxError, NotImplementedError) → немедленный
FAILED без расхода бюджета.

## Последствия
- (+) Ожидание квоты не «убивает» задание; статистика честна и разборчива
  (`/api/provider-stats`, счётчики в карточке задания).
- (+) Временные сбои CLI не сжигают бюджет задания (fallback провайдера).
- (−) Семантика `attempt_count` изменилась; легаси-строки не пересчитаны —
  статистика по старым заданиям приблизительна (принято, техдолг №2).
