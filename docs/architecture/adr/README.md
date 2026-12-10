# ADR — Architecture Decision Records

Формат: Markdown, секции «Статус / Контекст / Решение / Последствия».
Статус: `Принято` (реализовано в коде). ADR не переписываются: изменение
решения — новый ADR со ссылкой на предыдущий.

| № | Решение | Статус |
|---|---|---|
| [ADR-001](ADR-001-sqlite-single-store.md) | SQLite как единое персистентное хранилище | Принято |
| [ADR-002](ADR-002-external-cli-providers.md) | Внешние CLI-провайдеры с внешней авторизацией | Принято |
| [ADR-003](ADR-003-durable-queue-park-not-fail.md) | Персистентная очередь; парковка вместо FAILED при исчерпании ресурсов | Принято |
| [ADR-004](ADR-004-batch-semantics.md) | MAX_RESEARCH_ITEMS — размер партии обработки, переполнение в backlog | Принято |
| [ADR-005](ADR-005-independent-counters.md) | Независимые счётчики попыток, повторов, квоты и переключений | Принято |
| [ADR-006](ADR-006-context-builder-structured-data.md) | Research Context Builder как подготовленные структурированные данные | Принято |
| [ADR-007](ADR-007-provenance-for-model-results.md) | Провенанс каждого результата модели | Принято |
| [ADR-008](ADR-008-conservative-identification.md) | Консервативная идентификация и обратимые слияния | Принято |
| [ADR-009](ADR-009-wmi-detached-processes.md) | WMI-запуск изолированных дочерних процессов на Windows | Принято |
| [ADR-010](ADR-010-timezone-aware-utc.md) | Timezone-aware UTC с наивным UTC в SQLite и нормализацией | Принято |
| [ADR-011](ADR-011-env-config.md) | Конфигурация: .env из корня, приоритет окружения, валидация | Принято |
| [ADR-012](ADR-012-frontend-relative-api.md) | Frontend: относительный /api через Vite proxy | Принято |
| [ADR-015](ADR-015-claim-aware-auto-close.md) | Claim-осведомлённое автозакрытие ручных проверок | Принято |
| [ADR-016](ADR-016-discovery-without-prompt-quota.md) | Полнота discovery без промпт-квоты; партия = обработка | Принято |
| [ADR-017](ADR-017-query-limit-persisted.md) | Лимит запросов поисковой сессии сохраняется и проверяем | Принято |
| [ADR-018](ADR-018-hard-server-limits.md) | Жёсткие серверные лимиты отдельно от рекомендаций модели | Принято |
| [ADR-019](ADR-019-managed-discovery-continuation.md) | Управляемое продолжение discovery; объём ≠ полнота | Принято |
| [ADR-020](ADR-020-contact-candidates.md) | Контакты-кандидаты: обнаружение отдельно от подтверждения | Принято |
| [ADR-021](ADR-021-centralized-research-budget.md) | Централизованный контроль исследовательского бюджета | Принято |
| [ADR-022](ADR-022-discovery-lifecycle.md) | Жизненный цикл discovery и итерации внутри направления | Принято |
| [ADR-023](ADR-023-composite-review-tasks.md) | Составные задачи ручной проверки и вопросы | Принято |
| [ADR-024](ADR-024-pdf-source-routing.md) | Маршрутизация источников по типу содержимого | Принято |
| [ADR-025](ADR-025-app-network-profile.md) | Явно настраиваемый сетевой профиль приложения | Принято |
