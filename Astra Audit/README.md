# Astra Audit v1.0

Аудит завершён 30 ноября 2026 года. Рабочий код, настройки, БД и логи бота не редактировались. Все созданные материалы находятся в этой папке.

Начать с [основного отчёта](<E:/Projects/tgbot-claude/Astra Audit/Astra_Audit_v1.0.md>). В нём разобраны реальные правила допуска, 92 сигнала, причины отрицательного результата, ошибки измерения и последовательность исправлений. Отдельно подготовлено [сравнение с MTT](<E:/Projects/tgbot-claude/Astra Audit/MTT_comparison_v1.0.md>) по 103 опубликованным сигналам.

## Ключевые границы результата

- Локальный журнал нашего бота охватывает сигналы 15–20 октября и проверки исходов до 21 октября 2026. Это не текущая выписка с биржи. В базе 87 закрытых модельных исходов и 5 OPEN на момент среза.
- Результат закрытых: −67,40R после модельных издержек, 15 положительных из 87, PF по R=0,249. Сумма R и сумма ценовых процентов не являются доходностью счёта.
- Выборка смешивает разные настройки. Для последнего сохранённого набора есть только один закрытый исход; нынешний `.env` задаёт только 4h.
- Подтверждены ошибки обработки TP1, исторического кэша и несовпадение live/backtest. По несогласованному кэшу не заявляется новый достоверный backtest.
- Внешний файл MTT — экспорт Telegram, не исходный код. Четыре сообщения о TP не позволяют установить его прибыльность.

## Состав материалов

| Файл | Назначение |
|---|---|
| [Astra_Audit_v1.0.md](<E:/Projects/tgbot-claude/Astra Audit/Astra_Audit_v1.0.md>) | Основной аудит с исходниками, сделками и приоритетами |
| [MTT_comparison_v1.0.md](<E:/Projects/tgbot-claude/Astra Audit/MTT_comparison_v1.0.md>) | Реконструкция опубликованной логики MTT и варианты заимствования |
| [audit_overview.png](<E:/Projects/tgbot-claude/Astra Audit/audit_overview.png>) | Визуальная сводка; график проверен визуально |
| [trades.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/trades.json>) | 92 сигнала, их outcome, признаки и пересчитанные R |
| [metrics.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/metrics.json>) | Общие показатели, срезы по TF, типу, направлению, конфигурации и др. |
| [linked_traces.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/linked_traces.json>) | Связанные со всеми 92 сигналами decision traces |
| [historical_configs.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/historical_configs.json>) | Три конфигурации, сохранённые в trace |
| [current_config_safe.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/current_config_safe.json>) | Текущие параметры стратегии без ключей и Telegram-реквизитов |
| [schema.sql](<E:/Projects/tgbot-claude/Astra Audit/evidence/schema.sql>) | Схема прочитанной БД |
| [reproductions.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/reproductions.json>) | Офлайн-примеры, подтверждающие конкретные свойства и ошибки кода |
| [diagnostics.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/diagnostics.json>) | Сверка цен, задержки входа, портфельная концентрация и счётчики логов |
| [candle_checks.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/candle_checks.json>) | Диагностика несогласованного кэша; ограничения ниже |
| [cache_inventory.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/cache_inventory.json>) | Однократная инвентаризация 34 локальных parquet-файлов |
| [log_events.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/log_events.json>) | Выбранные диагностические события без URL и токенов |
| [mtt_signals.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/mtt_signals.json>) | 103 разобранных сообщения, цены и ссылки на строки исходника |
| [mtt_summary.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/mtt_summary.json>) | Статистика MTT и хеш файла |
| [mtt_other_messages.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/mtt_other_messages.json>) | Восемь несигнальных сообщений экспорта: четыре закрытия и четыре объявления |
| [pytest_sync_result.txt](<E:/Projects/tgbot-claude/Astra Audit/evidence/pytest_sync_result.txt>) | 129 passed, 10 deselected, 3 warnings |
| [manifest_initial.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/manifest_initial.json>) | SHA проекта, исходные хеши tracked-файлов и БД, прежний Git status |
| [manifest_latest.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/manifest_latest.json>) | Состояние при последнем запуске сборщика |
| [validation.json](<E:/Projects/tgbot-claude/Astra Audit/evidence/validation.json>) | Итоговая проверка ссылок, чисел, отсутствия изменений исходников и секретов |

`candle_checks.json` содержит исследовательские поля возраста BOS и касаний целей после SL. **Они не являются достоверной переоценкой сделок:** 87 из 92 цен close отличаются от live-snapshot. В `diagnostics.json` это явно отмечено полем `cache_probe_valid_for_exact_replay=false`. Эти поля не использованы для обещаний, что другой стоп спас бы конкретное число сделок.

Доверительные интервалы в `metrics.json` подписаны `iid_only`: связанные сделки не удовлетворяют предположению о полной независимости. Brier и сравнение P(TP) с частотами сохранены как диагностика; из-за различия целевых событий и ошибок трекера это не завершённая оценка калибровки. `sum_fixed_base_equity_proxy_pct` — условная сумма `risk_pct × R`, не реальная equity-кривая.

## Воспроизведение

Команды выполнялись из `E:\Projects\tgbot-claude` существующим Python 3.12.9 и установленными зависимостями. Пакеты не обновлялись. Скрипты пишут только в папку аудита; SQLite открывается `mode=ro` и копируется в память. Они не запускают `main.py`, scheduler, Telegram или торговые ордера. При повторном запуске на другой БД результаты изменятся; первоначальный manifest не перезаписывается, остальные выходные JSON могут обновиться.

Последовательно:

```powershell
python -B 'Astra Audit\evidence\collect_evidence.py'
python -B 'Astra Audit\evidence\reproduce_findings.py'
python -B 'Astra Audit\evidence\market_evidence.py'
python -B 'Astra Audit\evidence\mtt_analysis.py'
python -B 'Astra Audit\evidence\validate_audit.py'
```

`mtt_analysis.py` читает фиксированный предоставленный пользователем путь `E:\Projects\mtt intra\mtt.txt`. Исходник MTT не копировался и не изменялся.

`reproduce_findings.py` вызывает реальный Pattern Engine, Risk Engine и функции структуры. Для outcome tracker и cache updater функции извлекаются из AST, внешние зависимости подменены биржей и хранилищем в памяти. Проверяется логика переходов, а не интеграция с действующей биржей. Короутины исполняются без внешнего I/O; Windows event loop не создаётся. Numba JIT отключён в процессе проверки, байткод не записывается.

Для выбранных существующих синхронных тестов использовался такой режим; переменные относятся только к процессу оболочки, `.env` не меняется:

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:NUMBA_DISABLE_JIT = '1'
$env:NUMBA_CACHE_DIR = 'E:\Projects\tgbot-claude\Astra Audit\evidence\numba_cache'
$env:OMP_NUM_THREADS = '1'
$env:OPENBLAS_NUM_THREADS = '1'
$env:TELEGRAM_BOT_TOKEN = ''
$env:TELEGRAM_CHANNEL_ID = ''
$env:TELEGRAM_ERROR_CHANNEL_ID = ''
$env:TELEGRAM_ADMIN_IDS = ''
$env:EXCHANGE_API_KEY = ''
$env:EXCHANGE_API_SECRET = ''
python -B -m pytest tests/test_new_pipeline.py tests/test_entry_quality_gates.py tests/test_kelly_sizing.py tests/test_market_structure.py tests/test_backtest_parity.py -q -m 'not asyncio' -p no:cacheprovider --basetemp 'Astra Audit/evidence/pytest_sync_tmp'
```

Полный набор async/integration tests не заявляется пройденным: создание внутреннего loopback socket для event loop зависало в ограниченной среде Windows. Предупреждение pytest о неизвестном `asyncio_mode` связано с отключённой автозагрузкой плагинов; два других — предупреждения зависимостей. Это ограничение проверки, а не обнаруженный сбой торгового сервиса.

## Как использовать выводы

Сначала устранить три P0: потерю событий после TP1, сохранение незавершённых свечей и расхождение моделей исполнения. Затем проверить причинный POI, свежий LTF-триггер, экономику SL и совокупный риск. Порядок и критерии готовности описаны в основном отчёте. Изменения стратегии в рамках аудита не внедрялись.
