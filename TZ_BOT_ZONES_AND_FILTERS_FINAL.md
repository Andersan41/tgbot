# Диапазоны, зоны и фильтры торгового бота · итоговое ТЗ 1.2

**Для Mimo в OpenCode.** Начать с [TICKET-0A](#ticket-0a). Первая поставка — чистое ядро и модульные тесты. Генераторы, подготовка данных и визуальная приёмка идут отдельным [TICKET-0B](#ticket-0b). Далее каждый этап требует зафиксированного допуска. Документ не разрешает запуск, перезапуск, торговлю, публикацию изменений или изменение работающего экземпляра.

**Статус документа.** Это единая редакция после повторного аудита. Она заменяет прежнее ТЗ и дополнение Neon v1.1. Для чтения и постановки задач достаточно этого файла. Все предлагаемые изменения, команды, опыты и критерии относятся к будущей реализации. Наличие пункта в ТЗ не означает, что он уже реализован, прошёл тест или получил допуск.

Опорный срез — [Andersan41/tgbot, ветка tgbot-claude, 71df5ca](https://github.com/Andersan41/tgbot/commit/71df5cabedae52b8594a205470c5ce33b8697259). Рабочая спецификация предназначена для этого среза и содержит проверки для другой развёрнутой версии. Все имена новых объектов далее являются требованиями к разработке. Ветка повторно сверена при аудите, её вершина не изменилась. Значения настроек по умолчанию не доказывают текущие значения на сервере.

[1. Архитектура](#step-1) · [2. Контракты](#step-2) · [3. Алгоритм](#step-3) · [4. Фильтры и аудит](#step-4) · [5. Проверки](#step-5) · [6. Тикеты](#step-6)

## Итоги повторного аудита

| Наблюдение | Итоговая норма | Где проверить |
|---|---|---|
| Прежний обратный тест мог отклонять 70% и принимать 105% одной зоны | Допустить только непрерывный интервал глубин. Положительный допуск за край совместим лишь с полным заполнением. | [Раздел 3.4](#flip), T0A |
| Потеря одной 15m обрывала недельный прогрев | Отдельно считать долю полученных свечей и длину непрерывного пропуска. Различать неполную корзину, недоступный результат и сброс. | [Раздел 3.1](#time), T0A |
| Слишком много независимых задач в первой поставке | Чистый подпакет с раздельной проверкой ядра и прикладного слоя. | [Раздел 1.2](#architecture), [Раздел 6](#step-6) |
| У команд нет начальных входов, значения шага цены и происхождения объёма | Ввести построитель манифестов, проверки источников и отдельный статус при недоступных данных. Не определять шаг по будущим ценам. | [Раздел 5.2](#inputs), T0B |
| Предположение о замедлении из-за Decimal | Зафиксировать точный эталон, измерить на одном символе и разрешить ускорение лишь при совпадении решений. Предложенная оценка ускорения пока не подтверждена замерами. | [Раздел 2.1](#numbers), [Раздел 4.3](#costs) |

В ранее выпущенном HTML поиск действительно разбивал запрос по букве `s`. В этой поставке только Markdown. Ошибка интерфейса не влияет на торговые условия. Если отдельно возобновится выпуск HTML, в исполняемом JavaScript разделитель должен быть `/\s+/`. Проверка — запросы `status` и `tick_size` остаются целыми, слова в `risk   stop` разделяются пробелами.

## Реестр требований из справочника

Номера повторяют 25 пунктов `astra_check_list.md`. Ссылки открывают соответствующие разделы этого документа. T0 состоит из двух последовательных заданий T0A и T0B, за ним идут T1–T3. Учебные цифры JP225 проверяют геометрию. Для допуска стратегий используются отдельные данные. Варианты справочника остаются проверяемыми гипотезами, статус подтверждения видео не меняется.

| Пункт справочника и тема | Где реализовать | Проверяемый результат |
|---|---|---|
| [1-1 · Цикл и пробой старого экстремума](#detectors) | `RangeEngine` · опора и подтверждение BOS | T0 · равенство, тело, тень |
| [1-2 · Импульс и трёхсвечный FVG](#detectors) | `ZoneLifecycleEngine` · тройка FVG | T0 · пропуск среднего бара |
| [1-3 · Свип на ребалансе и нижняя граница](#detectors) | `RangeEngine` · фрактал и свип | T0 · задержка правого окна |
| [1-4 · Якорь без ребаланса](#ranges) | `no_rebalance_fallback` | T0 · четыре основания и запрет после теста |
| [1-5 · Проверка левой стороны на обоих краях](#ranges) | `left_low_id, left_high_id` | T0 · разные объекты с обеих сторон |
| [1-6 · Воспроизводимый выбор двух якорей](#ranges) | `RangeSnapshot` · выбор и версия | T0 · совпадение журнала на префиксах |
| [1-7 · OB и FVG внутри рабочей половины](#scenarios) | OB и FVG как раздельные зоны | T0 · одновременные события и все глубины |
| [1-8 · Внутренний свип в Discount или Premium](#detectors) | `INTERNAL_SWEEP` | T0 · двойное снятие и дедлайн |
| [1-9 · Гипотеза 4H и вход на 1H](#scenarios) | `entry_mode` · подтверждение на 1h | T1 · отсутствие ретроактивного входа |
| [1-10 · Расширение, девиация и слом DR](#ranges) | `WICK_EXPANSION` и отмена гипотезы | T0 · перенос центра и версия |
| [1-11 · JP225 · точки A и B, фиксация H4](#ranges) | Старший контекст и `anchor_ref_ts` | T0 · учебный ряд отдельно от криптопар |
| [1-12 · JP225 · триггер около середины](#scenarios) | `eq_policy` и `d1_zone_aligned` | T1 · H-003, равенство середине |
| [1-13 · JP225 · план входа, SL и TP](#plans) | Защита, ограничение цели, доли выхода | T1 · пересчёт от цены исполнения |
| [1-14 · JP225 · часовой OB и фактическая глубина](#scenarios) | `h1_ob_basis` и `h1_ob_entry` | T1 · счётчики часового OB |
| [2-1 · Несколько тестов перед одним BOS](#ranges) | `last_interaction_stretch` | T0 · три теста одного импульса |
| [2-2 · Два шортовых H1 внутри лонгового H4](#scenarios) | Две самостоятельные структуры 1h | T0 · потеря родителя и запрет пересчёта ID |
| [2-3 · Откуда отсчитывать уровень 0.6](#scenarios) | `fib_origin` | T0 · контроль цен 106 и 104 |
| [2-4 · Медвежий FVG после снятия хая](#scenarios) | `post_sweep_fvg` | T0 · третья свеча и срок |
| [2-5 · Слом X и ребаланс X+1](#ranges) | `escalate_x_plus_1` | T0 · слом 4h внутри действующего 1d |
| [2-6 · JP · последнее взаимодействие на 4H](#ranges) | `anchor_min_fill` и `h4_bos_buf_atr` | T0 · мелкий тест и точное равенство буферу |
| [2-7 · JP · OB против лимита 0.6](#scenarios) | `counter_entry`, цель и конфликт | T1 · сравнение OB и сетки до движения |
| [2-8 · PENDING_STRETCH при отсутствии левого контакта](#ranges) | `PENDING_STRETCH` | T0 · выход, таймаут, новый BOS |
| [2-9 · JP · небольшой FVG и выход выше 0.6](#scenarios) | `max_fib_depth`, малый FVG | T0 · откат выше 0.6 без подмены заявки |
| [X-1 · Автомат теста, девиации, пробоя и ретеста](#flip) | Автомат зон и смена роли | T0–T1 · H-005, H-006, H-007 |
| [X-2 · Поглощение, объём и возможное истощение](#x2) | `CandleVolumeEvaluator` | T0–T1 · H-004, нулевой объём и кульминация |

<a id="step-1"></a>

## Шаг 1. Архитектурная карта интеграции

### 1.1. Проверка исходной версии

Файлы `scanner.py`, `pattern_engine.py`, `sl_policy.py`, `execution_model.md` и `AGENTS.md` из архива совпали с соответствующими файлами среза после нормализации строк. `STE_AUDIT_REPORT.md` и справочник также сверены. Описание развёрнутой версии в поручении содержит дополнительные механизмы. Ниже приведён порядок работы с расхождениями.

| Узел | Наблюдение по коду | Решение до подключения |
|---|---|---|
| Источник сигналов | `strategy/pattern_engine.py:174–307`, `scheduler/scanner.py:498–659` поддерживают `reversal`, `continuation` и `poi_entry`. Режим `confluence` блокирует `reversal`. `displacement_gate` в проверенной ветке регистрирует прохождение. | Целевой поток первого контура — только `reversal`. Не переписывать остальное. `[VERIFY_IN_CODE: SHA развёртывания, STRATEGY_MODE, CONTINUATION_ENABLED=false и реальная запись continuation в тень]`. Не считать этот переключатель существующим в проверенном срезе. |
| Время | `config/settings.py:82–88` задаёт список `1h,4h` по умолчанию. `data/exchange_client.py:321–369` передаёт `drop_last=True`, затем удаляет строки с пропусками. | Структурный график нового ядра — `4h`. Не заменять список штатного обхода. `CONFIRM_TF_GATE` остаётся отключённым. Не добавлять его в `scan_symbol_v2`. `15m` служит для времени и симуляции. |
| Реестр проверок | `monitoring/gate_taxonomy.py:34–78` задаёт `LIVE_GATES` и `GATE_ORDER`. `storage/trace.py:211–215` сохраняет только зарегистрированные ключи. | Правило B-016 сохраняется. Новые причины хранятся отдельно. Не проталкивать их через произвольные имена проверок. |
| Теневой аудит | В дереве `scheduler/` на этом SHA отсутствует `audit_resolver.py`. В проверенных сканере и хранилище нет готового контракта `synthetic_plan`, `AUDIT_DEDUP` и `as_of_utc` для такого аудита. Штатный `scheduler/outcome_tracker.py:495` обслуживает реальные открытые исходы. | `[VERIFY_IN_CODE: путь и схема аудита на целевом сервере, ключи уникальности, правила TTL и SL]`. При наличии адаптировать, при отсутствии создать изолированный журнал и разрешитель на этапе 2. Не направлять теневые записи в штатный трекер. |
| Версия и откат | В `config/settings.py:15,1013–1029,1108` есть `VERSION="2.7.0"`, пересоздание объекта и снимок настроек. Счётчик `_CONFIG_VERSION` в проверенном контуре отсутствует. | `[VERIFY_IN_CODE: владелец и текущее значение _CONFIG_VERSION в целевой сборке]`. При наличии увеличить на 1 до первой записи с новой семантикой. Иначе ввести отдельный счётчик контракта зон с 0 до 1. Любая последующая смена логики аудита или допуска увеличивает его ещё раз. Не менять базовый снимок при выключенных флагах. |
| Поступление заявок | `scheduler/scanner.py:666–753` строит план и может перестроить его по текущей котировке. `storage/database.py:689–813` при сохранении сигнала открывает исход и фиксирует период блокировки. | Запланированный лимит ещё не является позицией. Перед этапом 3 проверить, как подтверждается фактическое исполнение и кто владеет открытыми заявками. До этого самостоятельные сценарии остаются в тени. |

Перед работой записать `git rev-parse HEAD`, ветку, перечень локальных изменений, фактические несекретные настройки стратегии, версии среды и контрольные суммы входов. Сверить каждый узел по названию функции, затем по номеру строки. Источники расхождений приложить к протоколу. Не копировать секреты, БД сигналов, логи или личные данные. Неизвестный серверный контракт не препятствует T0 и изолированной проверке T1. При несовпадении адаптера запретить его подключение к боевому процессу.

<a id="architecture"></a>

### 1.2. Две независимые задачи

| Контур | Вход и результат | Граница ответственности |
|---|---|---|
| 1. Существующий разворот ICT | Событие `setup.detected` с типом `reversal`, закрытые свечи и неизменяемая копия плана. Сначала только метки положения в 1w, 1d, 4h, взаимодействия и X-2. | Сравнивать с тем же решением без фильтра. Запрещены добавление сигналов, изменение оценки вероятности, сдвиг SL или целей, подмена исходного OB/FVG. Только прошедший проверки фильтр может запретить сделку на этапе 3. |
| 2а. `SCENARIO_DEVIATION_RECLAIM` | Действующая граница или зона, выход за дальний край, ограниченный возврат. Новый план в исходной роли. | Самостоятельный кандидат даже без обнаруженного ICT. Снятие без возврата не даёт входа. |
| 2б. `SCENARIO_BREAK_AND_RETEST` | Подтверждённый пробой, смена роли и последующий возврат с реакцией в направлении пробоя. | Открывать возможность только после смены роли. Не использовать свечу пробоя как ретест. |
| 2в. `SCENARIO_DR_V2_CASCADE` | Последнее взаимодействие, растяжение, родительский контекст и две структуры 1h для отката к середине 4h. | Вести раздельные признаки `trend` и `counter`. Проверять по отдельным заранее зарегистрированным вариантам. Один слом младшего масштаба не разворачивает всю структуру. |

**Существующий путь.** `scheduler/tasks.py` вызывает `run_scan_cycle`, затем `scan_symbol_v2`. Событие `setup.detected and setup.setup_type == "reversal"` определяет область первого контура. После штатной фильтрации `strategy/signal_evaluator.py:108` предоставляет `estimate_p_tp`, затем `risk/engine.py` проверяет план. Успешное сохранение создаёт основу для уведомления в Telegram и сопровождения исхода. `scheduler/outcome_tracker.py` обрабатывает его позднее. Теневой разрешитель идёт параллельно. Он не является передаточным звеном между сохранением и оповещением.

**Новый подпакет `market_structure/range_zones/`.** Один шаг принимает неизменяемое состояние, закрытые бары и параметры. Возвращает следующее состояние и упорядоченные события. Внутри нет системных часов, чтения файлов и окружения, сетевых вызовов, БД, случайных чисел, логирования или импорта глобального `config`. Состояния разных инструментов не разделяют изменяемые коллекции. Все пути следующей таблицы относительны подпакету.

| Файл | Ответственность | Этап |
|---|---|---|
| `__init__.py` | Только экспорт уже существующих моделей и функций. Не запускать вычисления при импорте. | T0A, затем расширить в T0B |
| `contracts.py` | Перечисления, 10 неизменяемых классов данных, проверки, каноническая сериализация и идентификаторы | T0A |
| `time_gaps.py` | Слоты UTC, качество данных, закрытие старших интервалов, `detect_time_gaps`, прогрев ATR | T0A |
| `range_engine.py` | Свинги, BOS, `RangeEngine`, растяжение, потеря и восстановление родителя | T0A |
| `zone_engine.py` | OB, FVG, `ZoneLifecycleEngine`, смена роли и повторный тест X-1 | T0A |
| `candle_volume.py` | `CandleVolumeEvaluator`, признаки X-2, трёхзначные решения и ожидание одной свечи | T0A |
| `scenarios.py` | Согласование событий, генераторы четырёх типов кандидатов, `ScenarioFilterPipeline` и чистые расчёты плана по переданным величинам | T0B |

Общий модуль контрактов ни от кого внутри пакета не зависит. Движки обмениваются записями и ссылками. Внешние данные, расходы существующего API, файловые отчёты и доступ к работающему процессу принадлежат адаптерам. T0A проверяет последовательность событий на синтетических данных без `scenarios.py`. T0B соединяет готовые компоненты через `on_close`. Единая реализация принятия решений используется и при воспроизведении, и в наблюдении.

**Изоляция импорта.** `market_structure/__init__.py` загружает `structure.py:22` и `tp_path.py:18` с импортом настроек. Не менять родительский инициализатор. Тестировать подпакет по пути через `importlib.util.spec_from_file_location("_rz_test", init_path, submodule_search_locations=[str(pkg_dir)])`. Зарегистрировать модуль в `sys.modules` до `exec_module`. Использовать относительные импорты. В `finally` восстановить таблицу импортов для тестового имени и дочерних модулей. Проверять отсутствие загрузки `config` и родительского пакета в чистом интерпретаторе. Обычный импорт в адаптере проверять отдельным тестом с учётом существующих побочных эффектов.

### 1.3. Защищённые файлы и места подключения

На этапах 0–1 разрешено создание файлов по спискам тикетов. T0B также дополняет экспорт нового подпакета, T1 дописывает записи в `docs/hypotheses.md`. Защищены `strategy/**`, в том числе `strategy/dealing_range.py`, `market_structure/__init__.py` и все прежние модули структуры, `scheduler/**`, `risk/**`, `execution/**`, `storage/**`, `monitoring/**`, `backtest/**`, `config/**`, `bot/**`, `data/**`, `main.py`, `.env`, `.env.example`, развёртывание, прежние тесты и измерители, базы, кэш и отчёты предшествующих экспериментов. Прежний движок DR остаётся только для чтения на всех этапах.

| Место на этапе 2 | Действие строго под новым флагом |
|---|---|
| `scheduler/scanner.py:1423–1453`, `run_scan_cycle` после выбора инструментов и `tfs` | Выдать одно задание на символ и последний закрытый интервал 15m до параллельного обхода таймфреймов. Своя ограниченная очередь без ожидания в семафоре сканера. Восстановить недостающие закрытия по сохранённой отметке. Отдельный контур не зависит от раннего `return None` у ICT. |
| `scan_symbol_v2:320–430` | Сохранить исходные проверки паузы и портфеля. После `_df_clean` зафиксировать время последнего закрытия и признаки разрыва. Не добавлять запросов сети в штатную ветку. |
| `466–527` | Оставить `_filter_swept_levels` перед `pattern_engine.detect`. После положительного обнаружения скопировать только причинные поля разворота. Связать наблюдение с временем его собственного графика. |
| `666–753` и `1049–1054` | Сохранить исходный и окончательный варианты плана раздельно. После проверок старшего направления и половины диапазона отправить копию финального плана, не изменяя его. Время котировки отдельно от времени сигнала. |
| `1104–1179`, `1239–1262`, `1289–1345` и `1400–1402` | Наблюдать результат `estimate_p_tp`, `risk_engine.evaluate`, дедупликации и атомарного допуска. Отмечать окончательный исход базового кандидата. Теневая ветвь не вызывает сохранение сигнала, отметку снятых уровней, уведомления или исполнение. |
| `scheduler/tasks.py:20–80` | Подключить отдельную задачу расчёта теневых исходов с проверкой флага. Не изменять расписание сканирования и `outcome_tracker`. |

**Приёмка шага 1.** Есть карта версий, список новых и защищённых файлов, две независимые последовательности вызовов и тест отсутствия импорта настроек в ядре. На отрезке без `setup.detected` контур 2 всё ещё выдаёт свои события. При выключенном расширении нет ни задания очереди, ни снимка, ни нового обращения к БД.

<a id="step-2"></a>

## Шаг 2. Контракты данных и матрица конфигурации

<a id="numbers"></a>

### 2.1. Численные типы и сериализация

Это проект интерфейса `contracts.py` для Python 3.10 и новее. Два блока Python в этом шаге образуют один контракт. Их можно импортировать вместе. Полную валидацию всех строк матрицы реализовать в T0A, ниже показаны обязательные проверки, добавленные после аудита. `D` означает `Decimal`. Цены передавать из исходного десятичного представления, проверять на конечность и соответствие шагу котировки. Доли равны единице при 100%. Уровни наблюдения не округлять. Приказы округлять только по правилу шага 4. Для сериализации переводить перечисления в `.value`, время в UTC с суффиксом `Z`, десятичные числа в нормализованные строки без экспоненты. Канонический JSON сортировать по ключам. Списки упорядочивать до сериализации, пропуски обозначать `null`. Для идентификаторов использовать SHA-256 канонического представления в UTF-8, не `hash()` процесса. Единый порядок ключей и разделители `(",", ":")`, ноль представлять как `"0"`. Сохранить значения без зависимости от локали.

| Граница | Представление и обязательная проверка |
|---|---|
| Контракты и эталон | Публичные записи используют `Decimal`. Вход из текста читать без промежуточного `float`. Для числовых значений Parquet допустим `D(str(value))` после проверки конечности. Хранить источник и точность. Контекст вычислений — 34 значащие цифры, `ROUND_HALF_EVEN`, для приказов отдельные направленные правила. |
| Быстрый путь | Для рабочих массивов признаков, ATR и OHLCV внутри движка допустим `float64`. Когда источник позволяет, цены сравнивать в целых тиках. Код на границе с планом возвращает канонические значения эталона. Быстрый путь допустим после проверки в T0B. |
| Сравнения | `eps_price=float(tick_size)·10⁻⁶` применим только в единицах цены. Если расстояние до порога не больше допуска или погрешность нельзя ограничить, повторить сравнение в Decimal по исходным данным и эталонному состоянию. Не заменять строгое неравенство нестрогим. Для порога глубины сравнивать расстояние в цене с произведением порога на ширину. Время, объём, доли, счётчики, целочисленные пороги полноты и денежные лимиты никогда не сравнивать через `eps_price`. |
| План и итог | `Plan`, SL, цели, лимит, `cost_r` и `netR` вычислять на границе в Decimal. Для любого шага `τ` округлять количество тиков и затем умножать на `τ`. Одного `quantize(τ)` недостаточно при шаге 0.05. Преобразование для существующих функций см. в [Раздел 4.3](#costs). |
| Идентичность при добавлении истории | `config_hash` фиксирует известные в момент решения эффективные параметры и версию алгоритма. Версия шага цены и единицы объёма действует от указанного времени. Хеш всего будущего файла, дата прогона и число будущих строк относятся к отчёту воспроизведения. Они не должны менять прежние ID на неизменном префиксе. |

`partial_htf_bucket` в базовом `Stamp` передавать только по имени через `field(default=False, kw_only=True)`. Обычное позиционное поле с умолчанием перед обязательными полями наследников нарушило бы [правило порядка полей dataclasses](https://docs.python.org/3/library/dataclasses.html#dataclasses.dataclass).

```python
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal as D
from enum import Enum
from typing import Optional

class TF(str, Enum):
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"

class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"

class RangeState(str, Enum):
    SEEK = "SEEK"
    PENDING_STRETCH = "PENDING_STRETCH"
    WAIT_PIVOT = "WAIT_PIVOT"
    ACTIVE = "ACTIVE"
    DEVIATING = "DEVIATING"
    COMPLETED = "COMPLETED"
    INVALIDATED = "RANGE_INVALIDATED"
    WAIT_PARENT = "WAIT_PARENT"
    EXPIRED = "EXPIRED"

class ZoneKind(str, Enum):
    OB = "OB"
    FVG = "FVG"
    LEVEL = "LEVEL"
    EDGE = "DR_EDGE"
    IFVG = "iFVG"
    BREAKER = "BREAKER"
    FLIP = "FLIP_ZONE"

class ZoneState(str, Enum):
    ACTIVE = "ACTIVE"
    TESTED = "TESTED"
    PARTIAL = "MITIGATED_PARTIAL"
    DEVIATING = "DEVIATING"
    RECLAIMED = "SWEPT_AND_RECLAIMED"
    BROKEN = "BREAK_CONFIRMED"
    FLIP_ACTIVE = "FLIP_ACTIVE"
    RETESTED = "FLIP_RETESTED"
    INVALID = "FLIP_INVALIDATED"
    WAIT_EXIT = "WAIT_EXIT"
    SUSPENDED = "SUSPENDED"
    EXPIRED = "EXPIRED"

class Interaction(str, Enum):
    CONTACT = "CONTACT"
    TOUCH = "TOUCH_REJECT"
    DEEP = "DEEP_FILL"
    SWEEP = "INTERNAL_SWEEP"
    DEV = "DEVIATION_RECLAIM"
    BREAK = "BREAK_CONFIRMED"
    RETEST = "BREAK_AND_RETEST"
    EXPAND = "WICK_EXPANSION"
    RANGE_DEV = "RANGE_DEVIATION_RECLAIM"
    INVALID = "RANGE_INVALIDATED"
    EXPIRED = "EXPIRED"

class Scenario(str, Enum):
    ICT = "ICT_REVERSAL"
    DEV = "SCENARIO_DEVIATION_RECLAIM"
    RETEST = "SCENARIO_BREAK_AND_RETEST"
    CASCADE = "SCENARIO_DR_V2_CASCADE"

class Mode(str, Enum):
    OFF = "off"
    SHADOW = "shadow"
    VETO = "veto"
    LIVE = "live"

class Decision(str, Enum):
    PASS = "PASS"
    SKIP = "SKIP"
    WOULDBLOCK = "WOULD_BLOCK"
    BLOCK = "BLOCK"
    UNKNOWN = "UNKNOWN"

class Entry(str, Enum):
    LIMIT = "limit"
    NEXT_OPEN = "next_15m_open"
    BASE = "base_ict"

@dataclass(frozen=True)
class RangeZoneConfig:
    tick_size: D
    session_calendar: str = "crypto_utc"
    atr_len: int = 14
    fvg_gap_policy: str = "strict"
    impulse_atr: D | None = None
    order_ttl: int = 4
    min_stop_atr: D = D("1")
    max_stop_atr: D = D("3")
    cost: str = "execution_costs"
    sweep_min_atr: D = D("0")
    pullback_frac: D = D("0")
    sweep_return: str = "close"
    h1_stop_anchor: str = "sweep"
    zone_break_price: str = "close"
    reclaim_entry: str = "inside"
    retest_fill_max: D = D("1")
    retest_tol_atr: D = D("0.10")
    zone_entry: str = "retest_close"
    vol_sma_len: int = 20
    volume_kind: str = "unavailable"
    close_third: bool = False
    min_body_ratio: D = D("0.5")
    small_body: D = D("0.25")
    long_wick: D = D("0.6")
    spike_mult: D = D("2")
    spike_policy: str = "off"
    bos_ref: str = "wick_close"
    bos_buf_atr: D = D("0")
    cycle_bos_count: int = 1
    fvg_basis: str = "wick"
    fvg_min_atr: D = D("0.05")
    fvg_min_pct: D = D("0")
    fractal_lr: tuple[int, int] = (2,2)
    anchor_basis: str = "wick"
    equal_pivot: str = "strict"
    no_rebalance_fallback: str = "first_fvg"
    fallback_exempt: bool = False
    leg_lookback: int = 20
    left_mode: str = "touch"
    left_interaction_tol_atr: D = D("0")
    anchor_confirm: str = "both_pivots"
    extreme_tie: str = "last"
    ob_shape: str = "full_candle"
    ob_require_fvg: bool = False
    entry_fill_frac: D = D("0")
    internal_lr: tuple[int, int] = (1,1)
    sweep_min_frac: D = D("0")
    reclaim_bars: int = 0
    entry_mode: str = "h1_edge"
    sl_buf_atr: D = D("0.05")
    confirm_ttl: int = 8
    dr_break_mode: str = "immediate"
    both_wicks: str = "pause"
    max_dev_bars: int = 2
    context_tf: str = "1d"
    gap_bos: str = "close_allowed"
    eq_policy: str = "strict"
    eq_band: D = D("0.05")
    min_rr: D = D("1.5")
    tp_mode: str = "split_capped"
    partial_frac: D = D("0.5")
    max_rr_cap: D | None = D("6")
    h1_ob_basis: str = "full_candle"
    h1_ob_entry: str = "limit"
    reaction_bars: int = 2
    test_selector: str = "last"
    anchor_event: str = "sweep_or_fvg"
    impulse_window: int = 3
    pair_rule: str = "close_below"
    pair_location: str = "high_gt_0.5"
    pair_ttl: int = 24
    fib_origin: str = "low"
    fib_entry: D = D("0.6")
    require_h1_premium: bool = True
    post_sweep_fvg: str = "soft"
    post_sweep_window: int = 5
    fvg_timing: str = "after"
    invalidation_policy: str = "escalate_x_plus_1"
    parent_contact: str = "fresh_only"
    tf_ladder: str = "standard"
    anchor_min_fill: D = D("0")
    h4_bos_buf_atr: D | None = None
    counter_entry: str = "fib_only"
    ob_wait: int = 4
    counter_tp: str = "parent_mid"
    stretch_side: str = "missing_only"
    stretch_ttl: int = 12
    stretch_exit: str = "expire"
    max_fib_depth: D = D("0.786")
    fib_reaction: str = "hold_limit"
    max_dev_atr: D = D("0.25")
    break_buf_atr: D = D("0.05")
    max_zone_retests: int = 2
    engulf_mode: str = "body_close"
    volume_mode: str = "previous"
    vol_mult: D = D("1.5")
    detect_time_gaps: bool = True
    anchor_policy: str = "last_interaction_stretch"
    range_atr_floor_pct: D = D("0.01")
    micro_stop_pct: D = D("0.006")
    zone_ttl: int = 120
    shadow_ttl_days: int = 7
    execution_rule: str = "same_15m_sl_first"
    flip_rule: str = "confirmed_only"
    htf_min_completeness: D = D("0.95")
    d1_gap_reset_bars_15m: int = 16
    w1_gap_reset_bars_15m: int = 96

    def __post_init__(self) -> None:
        values = (self.tick_size, self.retest_fill_max, self.retest_tol_atr,
                  self.htf_min_completeness)
        if any(not isinstance(v, D) or not v.is_finite() for v in values):
            raise ValueError("RZ_DECIMAL_REQUIRED")
        if self.tick_size <= 0:
            raise ValueError("RZ_BAD_TICK")
        if self.retest_fill_max not in (D("0.25"), D("0.5"), D("1")):
            raise ValueError("RZ_BAD_DEPTH")
        if self.retest_tol_atr not in (D("0"), D("0.05"), D("0.10"), D("0.20")):
            raise ValueError("RZ_BAD_TOLERANCE")
        if self.retest_tol_atr > 0 and self.retest_fill_max < 1:
            raise ValueError("RZ_DISCONTINUOUS_RETEST")
        limits = (self.d1_gap_reset_bars_15m, self.w1_gap_reset_bars_15m)
        if (self.detect_time_gaps is not True or self.htf_min_completeness != D("0.95")
                or any(type(n) is not int for n in limits) or limits != (16, 96)):
            raise ValueError("RZ_GAP_POLICY")
```

### 2.2. Матрица значений

Всего 107 полей конфигурации. К 96 полям справочника и 8 правилам исходного ТЗ добавлены 3 фиксированных параметра старших интервалов. Признаки качества в `Bar` и `Stamp` к настройкам не относятся. `FIXED` означает зафиксированную механику, ограничение безопасности или обязательный параметр источника. `ABLATION_CANDIDATE` разрешает изменять **один фактор в отдельном зарегистрированном опыте**. Эти значения не оптимизируются по сетке. Предложенные начальные числа не являются результатом теста. Наличие варианта в матрице не разрешает повторять отвергнутую стратегию или нарушать ограничения.

| Поле | Область и назначение | Тип | По умолчанию | Допустимые значения | Статус |
|---|---|---|---|---|---|
| `tick_size` | Общее · τ, шаг цены из спецификации инструмента | `D` | `обязателен` | `положительное число` | FIXED |
| `session_calendar` | Общее · Календарь, часовой пояс, начало и конец интервалов | `str` | `"crypto_utc"` | `crypto_utc` | FIXED |
| `atr_len` | Общее · n для RMA истинного диапазона | `int` | `14` | `10, 14, 20` | ABLATION_CANDIDATE |
| `fvg_gap_policy` | Общее · Для непрерывного рынка криптовалют | `str` | `"strict"` | `strict` | FIXED |
| `impulse_atr` | Общее · Минимальное направленное тело в ATR | `Optional[D]` | `None` | `None, 0.5, 1, 1.5` | ABLATION_CANDIDATE |
| `order_ttl` | Общее · Жизнь лимита в следующих барах 15m | `int` | `4` | `1, 3, 4, 6, 12` | ABLATION_CANDIDATE |
| `min_stop_atr` | Общее · Минимум стопа в ATR 4h | `D` | `D("1")` | `1` | FIXED |
| `max_stop_atr` | Общее · Предел стопа в ATR 4h | `D` | `D("3")` | `3` | FIXED |
| `cost` | Общее · Источник издержек, внешний адаптер | `str` | `"execution_costs"` | `execution_costs` | FIXED |
| `sweep_min_atr` | Общее · Глубина снятия в ATR | `D` | `D("0")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `pullback_frac` | Общее · Откат до внутреннего свипа как доля DR | `D` | `D("0")` | `0, 0.02, 0.05, 0.10` | ABLATION_CANDIDATE |
| `sweep_return` | Общее · Возврат из свипа | `str` | `"close"` | `close, full_body` | ABLATION_CANDIDATE |
| `h1_stop_anchor` | Общее · Защита после подтверждения на H1 | `str` | `"sweep"` | `sweep, parent_edge` | ABLATION_CANDIDATE |
| `zone_break_price` | Общее · Цена, подтверждающая пробой зоны в X-1 | `str` | `"close"` | `close, full_body` | ABLATION_CANDIDATE |
| `reclaim_entry` | Общее · Вход при возврате из девиации | `str` | `"inside"` | `inside, beyond_near_edge` | ABLATION_CANDIDATE |
| `retest_fill_max` | Общее · Максимум проникновения при обратном тесте | `D` | `D("1")` | `0.25, 0.5, 1` | ABLATION_CANDIDATE |
| `retest_tol_atr` | Общее · Разрешённый выход за дальний край ретеста | `D` | `D("0.10")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `zone_entry` | Общее · Точка входа после пробоя | `str` | `"retest_close"` | `break_close, retest_close, observe` | ABLATION_CANDIDATE |
| `vol_sma_len` | Общее · Длина N в X-2 без текущей свечи | `int` | `20` | `10, 20, 30, 50` | ABLATION_CANDIDATE |
| `volume_kind` | Общее · Тип объёма согласно источнику | `str` | `"unavailable"` | `trades, ticks, unavailable` | FIXED |
| `close_third` | Общее · Требовать положение закрытия в крайней трети | `bool` | `False` | `false, true` | ABLATION_CANDIDATE |
| `min_body_ratio` | Общее · Минимум доли тела для импульса | `D` | `D("0.5")` | `0, 0.5, 0.6, 0.7` | ABLATION_CANDIDATE |
| `small_body` | Общее · Максимум доли малого тела | `D` | `D("0.25")` | `0.15, 0.25, 0.35` | ABLATION_CANDIDATE |
| `long_wick` | Общее · Минимум доли одной длинной тени | `D` | `D("0.6")` | `0.5, 0.6, 0.7` | ABLATION_CANDIDATE |
| `spike_mult` | Общее · Порог аномального объёма к среднему | `D` | `D("2")` | `1.5, 2, 3` | ABLATION_CANDIDATE |
| `spike_policy` | Общее · Реакция на аномалию | `str` | `"off"` | `off, veto, wait_one` | ABLATION_CANDIDATE |
| `bos_ref` | 1-1 · Опора и цена подтверждения | `str` | `"wick_close"` | `wick_close, body_close, wick_full_body, body_full_body` | ABLATION_CANDIDATE |
| `bos_buf_atr` | 1-1 · Запас за уровнем, доли ATR | `D` | `D("0")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `cycle_bos_count` | 1-1 · Число разных пробитых целей подряд | `int` | `1` | `1, 2` | ABLATION_CANDIDATE |
| `fvg_basis` | 1-2 · Форма зазора | `str` | `"wick"` | `wick, body` | ABLATION_CANDIDATE |
| `fvg_min_atr` | 1-2 · Минимальная ширина в ATR | `D` | `D("0.05")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `fvg_min_pct` | 1-2 · Минимум как доля цены | `D` | `D("0")` | `0, 0.0002, 0.0005, 0.001` | ABLATION_CANDIDATE |
| `fractal_lr` | 1-3 · Окно опорного фрактала (left,right) | `tuple[int, int]` | `(2,2)` | `(1,1), (2,2), (3,3)` | ABLATION_CANDIDATE |
| `anchor_basis` | 1-3 · Координата границы | `str` | `"wick"` | `wick, body` | ABLATION_CANDIDATE |
| `equal_pivot` | 1-3 · Совпадающие экстремумы | `str` | `"strict"` | `strict, rightmost` | ABLATION_CANDIDATE |
| `no_rebalance_fallback` | 1-4 · Опора до первого возврата | `str` | `"first_fvg"` | `last_opposite, first_fvg, bos_bar, leg_base, off` | ABLATION_CANDIDATE |
| `fallback_exempt` | 1-4 · Заменить проверку левого контакта основания | `bool` | `False` | `false, true` | ABLATION_CANDIDATE |
| `leg_lookback` | 1-4 · Максимум баров поиска основания и OB до m | `int` | `20` | `5, 10, 20, 40` | ABLATION_CANDIDATE |
| `left_mode` | 1-5 · Тип взаимодействия | `str` | `"touch"` | `touch, pierce_reclaim, near, ce` | ABLATION_CANDIDATE |
| `left_interaction_tol_atr` | 1-5 · Максимальный недоход | `D` | `D("0")` | `0, 0.02, 0.05, 0.10` | ABLATION_CANDIDATE |
| `anchor_confirm` | 1-6 · Момент фиксации DR | `str` | `"both_pivots"` | `on_bos, both_pivots` | ABLATION_CANDIDATE |
| `extreme_tie` | 1-6 · Индекс при равном экстремуме | `str` | `"last"` | `last, first` | ABLATION_CANDIDATE |
| `ob_shape` | 1-7 · Границы OB, одна свеча или серия | `str` | `"full_candle"` | `full_candle, body, series_wick, series_body` | ABLATION_CANDIDATE |
| `ob_require_fvg` | 1-7 · Требовать зазор после OB | `bool` | `False` | `true, false` | ABLATION_CANDIDATE |
| `entry_fill_frac` | 1-7 · Глубина лимита, отдельно от замера | `D` | `D("0")` | `0, 0.25, 0.5, 1` | ABLATION_CANDIDATE |
| `internal_lr` | 1-8 · Внутренний фрактал | `tuple[int, int]` | `(1,1)` | `(1,1), (2,2)` | ABLATION_CANDIDATE |
| `sweep_min_frac` | 1-8 · Минимальное снятие как доля W | `D` | `D("0")` | `0, 0.0025, 0.005, 0.01` | ABLATION_CANDIDATE |
| `reclaim_bars` | 1-8 · Дополнительные бары для возврата | `int` | `0` | `0, 1, 2, 3` | ABLATION_CANDIDATE |
| `entry_mode` | 1-9 · Основание приказа | `str` | `"h1_edge"` | `direct, h1_edge, h1_quarter, h1_ce, h1_close, h1_zone` | ABLATION_CANDIDATE |
| `sl_buf_atr` | 1-9 · Запас за фитилём | `D` | `D("0.05")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `confirm_ttl` | 1-9 · Ожидание подтверждения в младших барах | `int` | `8` | `4, 8, 12, 24` | ABLATION_CANDIDATE |
| `dr_break_mode` | 1-10 · Закрытие за границей | `str` | `"immediate"` | `immediate, reclaim_window` | ABLATION_CANDIDATE |
| `both_wicks` | 1-10 · Обе тени вышли за DR | `str` | `"pause"` | `pause, expand_both` | ABLATION_CANDIDATE |
| `max_dev_bars` | 1-10 · Допустимые закрытия снаружи до возврата | `int` | `2` | `1, 2, 3` | ABLATION_CANDIDATE |
| `context_tf` | 1-11 · Старший план A/B над H4 | `str` | `"1d"` | `1d, 1w` | ABLATION_CANDIDATE |
| `gap_bos` | 1-11 · Разрешение BOS после планового гэпа | `str` | `"close_allowed"` | `close_allowed, require_cross` | ABLATION_CANDIDATE |
| `eq_policy` | 1-12 · Допуск около середины | `str` | `"strict"` | `strict, exclude_band, observe, relaxed` | ABLATION_CANDIDATE |
| `eq_band` | 1-12 · Полуширина полосы как доля DR | `D` | `D("0.05")` | `0, 0.02, 0.05` | ABLATION_CANDIDATE |
| `min_rr` | 1-12 · Минимум чистого RR | `D` | `D("1.5")` | `1, 1.5, 2, 2.5` | ABLATION_CANDIDATE |
| `tp_mode` | 1-13 · Схема выхода | `str` | `"split_capped"` | `boundary, split, capped, split_capped` | ABLATION_CANDIDATE |
| `partial_frac` | 1-13 · Доля на EQ | `D` | `D("0.5")` | `0.25, 0.5, 0.75` | ABLATION_CANDIDATE |
| `max_rr_cap` | 1-13 · Ограничение цели в единицах R | `Optional[D]` | `D("6")` | `None, 2, 3, 4, 6` | ABLATION_CANDIDATE |
| `h1_ob_basis` | 1-14 · Границы часового OB | `str` | `"full_candle"` | `full_candle, body, series_wick, series_body` | ABLATION_CANDIDATE |
| `h1_ob_entry` | 1-14 · Исполнение по часовому OB | `str` | `"limit"` | `limit, reaction_close` | ABLATION_CANDIDATE |
| `reaction_bars` | 1-14 · Максимум дополнительных баров после теста | `int` | `2` | `0, 1, 2, 3` | ABLATION_CANDIDATE |
| `test_selector` | 2-1 · Выбор опорного эпизода | `str` | `"last"` | `last, extreme, strongest_first` | ABLATION_CANDIDATE |
| `anchor_event` | 2-1 · Что допускается как основание | `str` | `"sweep_or_fvg"` | `sweep_after_test, sweep_or_fvg` | ABLATION_CANDIDATE |
| `impulse_window` | 2-1 · Горизонт оценки силы, баров | `int` | `3` | `2, 3, 5, 8` | ABLATION_CANDIDATE |
| `pair_rule` | 2-2 · Условия двух H1 | `str` | `"close_below"` | `close_below, lower_structure, weak_first` | ABLATION_CANDIDATE |
| `pair_location` | 2-2 · Порог старта внутри родителя | `str` | `"high_gt_0.5"` | `high_gt_0.5, high_gt_0.6, high_gt_0.7, whole_half` | ABLATION_CANDIDATE |
| `pair_ttl` | 2-2 · Расстояние между подтверждениями в H1 | `int` | `24` | `8, 16, 24, 48` | ABLATION_CANDIDATE |
| `fib_origin` | 2-3 · Нулевая отметка сетки | `str` | `"low"` | `low, high` | ABLATION_CANDIDATE |
| `fib_entry` | 2-3 · Доля второго диапазона | `D` | `D("0.6")` | `0.6, 0.705, 0.786` | ABLATION_CANDIDATE |
| `require_h1_premium` | 2-3 · Для шорта требовать p2(E)>0.5 | `bool` | `True` | `true, false` | ABLATION_CANDIDATE |
| `post_sweep_fvg` | 2-4 · Статус фильтра | `str` | `"soft"` | `off, soft, hard` | ABLATION_CANDIDATE |
| `post_sweep_window` | 2-4 · N младших баров до подтверждения | `int` | `5` | `3, 5, 8` | ABLATION_CANDIDATE |
| `fvg_timing` | 2-4 · Расположение свипа | `str` | `"after"` | `after, overlap, either` | ABLATION_CANDIDATE |
| `invalidation_policy` | 2-5 · Политика слома X | `str` | `"escalate_x_plus_1"` | `escalate_x_plus_1, flip, hybrid` | ABLATION_CANDIDATE |
| `parent_contact` | 2-5 · Что делать при уже достигнутой зоне | `str` | `"fresh_only"` | `fresh_only, active_known` | ABLATION_CANDIDATE |
| `tf_ladder` | 2-5 · 1w → 1d → 4h → 1h → 15m | `str` | `"standard"` | `standard` | FIXED |
| `anchor_min_fill` | 2-6 · Минимальная глубина опорного FVG | `D` | `D("0")` | `0, 0.25, 0.5` | ABLATION_CANDIDATE |
| `h4_bos_buf_atr` | 2-6 · Переопределение bos_buf_atr для H4 | `Optional[D]` | `None` | `None, 0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `counter_entry` | 2-7 · Арбитраж заявок | `str` | `"fib_only"` | `ob_only, fib_only, ob_first, best_known_rr` | ABLATION_CANDIDATE |
| `ob_wait` | 2-7 · Ожидание OB в H1 | `int` | `4` | `0, 2, 4, 8` | ABLATION_CANDIDATE |
| `counter_tp` | 2-7 · Цель для OB | `str` | `"parent_mid"` | `parent_mid, capped_lower_low` | ABLATION_CANDIDATE |
| `stretch_side` | 2-8 · Что можно растягивать | `str` | `"missing_only"` | `missing_only, both_until_contact` | ABLATION_CANDIDATE |
| `stretch_ttl` | 2-8 · Ожидание после BOS в барах X | `int` | `12` | `4, 8, 12, 24` | ABLATION_CANDIDATE |
| `stretch_exit` | 2-8 · Действие при дедлайне | `str` | `"expire"` | `expire, try_fallback` | ABLATION_CANDIDATE |
| `max_fib_depth` | 2-9 · Верхняя граница отката для входа по возврату | `D` | `D("0.786")` | `0.705, 0.786, 1.0` | ABLATION_CANDIDATE |
| `fib_reaction` | 2-9 · Работа с превышением 0.6 | `str` | `"hold_limit"` | `hold_limit, deeper_limit, reclaim_close` | ABLATION_CANDIDATE |
| `max_dev_atr` | X-1 · Допустимый выход за дальний край | `D` | `D("0.25")` | `0.10, 0.25, 0.50` | ABLATION_CANDIDATE |
| `break_buf_atr` | X-1 · Буфер закрытия для пробоя | `D` | `D("0.05")` | `0, 0.05, 0.10, 0.20` | ABLATION_CANDIDATE |
| `max_zone_retests` | X-1 · Число отдельных эпизодов на роль | `int` | `2` | `1, 2, 3` | ABLATION_CANDIDATE |
| `engulf_mode` | X-2 · Геометрия подтверждения | `str` | `"body_close"` | `body_close, body_cover, wick_close, range_cover` | ABLATION_CANDIDATE |
| `volume_mode` | X-2 · Сравнение при включённой проверке X-2 | `str` | `"previous"` | `previous, sma, both, off` | ABLATION_CANDIDATE |
| `vol_mult` | X-2 · Множитель базы | `D` | `D("1.5")` | `1, 1.2, 1.5, 2` | ABLATION_CANDIDATE |
| `detect_time_gaps` | Защита · Выявлять пропуски для всех ТФ по разделу 3.1 | `bool` | `True` | `true` | FIXED |
| `anchor_policy` | Защита · Порядок построения цепочки | `str` | `"last_interaction_stretch"` | `last_interaction_stretch` | FIXED |
| `range_atr_floor_pct` | Защита · Нижняя граница от цены, доля | `D` | `D("0.01")` | `0.01` | FIXED |
| `micro_stop_pct` | Защита · Граница микро-стопа, доля | `D` | `D("0.006")` | `0.006` | FIXED |
| `zone_ttl` | Защита · Срок жизни роли, баров зоны | `int` | `120` | `60, 120, 240` | ABLATION_CANDIDATE |
| `shadow_ttl_days` | Защита · Срок наблюдения позиции, суток | `int` | `7` | `7` | FIXED |
| `execution_rule` | Защита · Правило конфликтов на 15m | `str` | `"same_15m_sl_first"` | `same_15m_sl_first` | FIXED |
| `flip_rule` | Защита · Разрешить смену роли только после пробоя | `str` | `"confirmed_only"` | `confirmed_only` | FIXED |
| `htf_min_completeness` | Минимальная доля наблюдаемых 15m в завершённой 1d или 1w | `D` | `D("0.95")` | `0.95` | FIXED |
| `d1_gap_reset_bars_15m` | Длина непрерывного пропуска для сброса 1d | `int` | `16` | `16` | FIXED |
| `w1_gap_reset_bars_15m` | Длина непрерывного пропуска для сброса 1w | `int` | `96` | `96` | FIXED |

**Сопоставление имён.** Входной преобразователь один раз переводит `min_fvg_atr → fvg_min_atr`, `min_fvg_pct → fvg_min_pct`, настройку `fill_pct → entry_fill_frac`, `single_wick → full_candle` и `single_body → body`. Совпадающие старое и новое имя с разными значениями отклонить. Измеренный `ZoneEvent.fill_pct` всегда содержит непрерывную долю. `None` у порога импульса выключает фильтр величины, у запаса 4h наследует общий запас, у ограничения цели снимает дополнительный предел, сохраняя обязательный предел действующей политики.

**Обязательная проверка до расчёта.** Реализовать `RangeZoneConfig.__post_init__` по таблице. Отвергать неизвестные ключи, неверные типы, нечисловые значения, нулевой тик и комбинации из следующего списка. Проверять до построения состояния. Объект конфигурации замораживать на весь прогон.

| Противоречие | Реакция |
|---|---|
| `retest_tol_atr>0` и `retest_fill_max<1` | `ValueError("RZ_DISCONTINUOUS_RETEST")`. Старый профиль с 0.5 и 0.10 не переносить автоматически. Узкий режим требует нулевой допуск. Выбор другой допустимой пары порождает новую версию профиля. |
| `detect_time_gaps=False`, снижение защитного минимума, увеличение предела риска, `max_dev_bars` вне 1–3 | Ошибка конфигурации. Ухудшение защиты не является экспериментом. |
| `bos_ref` требует целое тело за уровнем и `gap_bos=require_cross` требует открытия по другую сторону | Отклонить несовместимую пару условий. |
| `entry_mode=h1_close` вместе с `h1_ob_entry=limit` | Для `h1_close` требовать `reaction_close`. Для `h1_edge, h1_quarter, h1_ce` требовать `limit`. Эти режимы задают глубину явно. `entry_fill_frac` применяется только для нефиксированной глубины. |
| `fib_origin=high` при обязательном Premium и продаже с долей ≥0.5 | Сохранить диагностическую цену и `RZ_WRONG_HALF`. Не формировать сделку. Для сравнения ориентаций заранее фиксировать общий профиль без этого запрета только в исследовании. |
| `min_body_ratio>0` и `small_body≥min_body_ratio` при включённом отсечении кульминации | Ошибка конфигурации. Полный объёмный фильтр с неопределённым источником даёт `UNKNOWN`, без замены объёма нулём. |
| Выбор `zone_entry=break_close` для `SCENARIO_BREAK_AND_RETEST` | Только аналитическая метка пробоя. Для самостоятельного сценария обязателен ретест. |
| Несколько способов измерения одной величины | Ветви взаимоисключающие. Фиксировать эффективные значения после наследования и хешировать именно их. При `tp_mode=split_capped` и выключенном штатном частичном выходе сравнение с боевым профилем остановить до сверки. |

### 2.3. Неизменяемые записи

```python
@dataclass(frozen=True)
class Bar:
    symbol: str
    tf: TF
    idx: int
    open_ts: datetime
    o: D
    h: D
    l: D
    c: D
    v: Optional[D]
    partial_htf_bucket: bool = field(default=False, kw_only=True)
    present_15m: int = field(kw_only=True)

@dataclass(frozen=True)
class Stamp:
    symbol: str
    tf: TF
    created_idx: int
    observed_idx: int
    observed_at_utc: datetime
    as_of_utc: datetime
    segment_id: str
    config_hash: str
    partial_htf_bucket: bool = field(default=False, kw_only=True)

@dataclass(frozen=True)
class RangeSnapshot(Stamp):
    range_id: str
    version: int
    state: RangeState
    side: Optional[Side]
    parent_ref: Optional[tuple[str, int]]
    dr_low: Optional[D]
    dr_high: Optional[D]
    eq: Optional[D]
    anchor_ref_ts: Optional[datetime]
    low_idx: Optional[int]
    high_idx: Optional[int]
    bos_idx: Optional[int]
    left_low_id: Optional[str]
    left_high_id: Optional[str]
    pending_since: Optional[int]
    expires_idx: Optional[int]
    transition: Optional[Interaction]
    cause_id: str

@dataclass(frozen=True)
class ZoneObject(Stamp):
    zone_id: str
    role_version: int
    origin_kind: ZoneKind
    zone_kind: ZoneKind
    side: Side
    state: ZoneState
    lo: D
    hi: D
    anchor_ref_ts: datetime
    source_indices: tuple[int, ...]
    range_ref: Optional[tuple[str, int]]
    first_active_idx: int
    expires_idx: int
    test_no: int
    test_start: Optional[int]
    deviation_start: Optional[int]
    extreme: Optional[D]
    frozen_atr: Optional[D]
    break_run: int
    break_idx: Optional[int]
    rearmed: bool

@dataclass(frozen=True)
class ZoneEvent(Stamp):
    event_id: str
    zone_id: str
    role_version: int
    zone_kind: ZoneKind
    side: Side
    before: ZoneState
    after: ZoneState
    interaction_type: Interaction
    test_no: int
    first_contact_idx: Optional[int]
    extreme: Optional[D]
    fill_pct: Optional[D]
    fill_bucket: str
    crossed_levels: tuple[D, ...]
    excursion_atr: Optional[D]
    eligible: bool
    reason_code: str

@dataclass(frozen=True)
class CandleEvidence(Stamp):
    reference_idx: int
    body_engulf: Optional[bool]
    body_cover: Optional[bool]
    wick_close: Optional[bool]
    range_cover: Optional[bool]
    close_in_third: Optional[bool]
    body_ratio: Optional[D]
    vol_vs_prev: Optional[D]
    vol_vs_sma: Optional[D]
    climax: Optional[bool]
    volume_engulf_confirm: Optional[bool]

@dataclass(frozen=True)
class Plan:
    entry_kind: Entry
    reference_entry: D
    limit_price: Optional[D]
    earliest_open_utc: datetime
    limit_deadline_utc: Optional[datetime]
    sl_raw: D
    sl_source: str
    atr_4h: D
    structural_target: D
    sl: D
    tp1: Optional[D]
    tp2: D
    partial_share: D
    min_rr: D
    max_rr_cap: Optional[D]
    cost_snapshot_id: str

@dataclass(frozen=True)
class ScenarioCandidate(Stamp):
    candidate_id: str
    scenario_id: Scenario
    variant_id: str
    side: Side
    signal_bar_open_utc: datetime
    base_key: Optional[str]
    range_refs: tuple[tuple[str, int], ...]
    zone_refs: tuple[tuple[str, int], ...]
    event_ids: tuple[str, ...]
    evidence: Optional[CandleEvidence]
    ref_price: D
    d1_zone_aligned: Optional[bool]
    h4_zone_depth: Optional[D]
    plan: Optional[Plan]

@dataclass(frozen=True)
class FilterDecision(Stamp):
    candidate_id: str
    stage: str
    filter_id: str
    mode: Mode
    result: Decision
    reason_code: str
    measured: Optional[D]
    threshold: Optional[D]
    would_block: bool
    blocks_live: bool
    synthetic_plan: bool
    plan_ref: Optional[str]
```

| Проверка контракта | Обязательное правило |
|---|---|
| Качество `Bar` | `present_15m` — число фактических уникальных 15m. Для исходного бара передавать 1. Для строгих 1h и 4h обязательны 4 и 16. Частичный бар допустим только по разделу 3.1 для 1d и 1w. При непригодности запись `Bar` не создаётся. |
| Передача качества | У `Bar` признак характеризует только саму корзину. В `Stamp` вычислять логическое ИЛИ флагов реально использованных корзин, снимков и состояний индикаторов. Передавать через кандидата в решения и `metadata.rz`, сохранять ТФ и ID источников. `Plan` наследует происхождение через обязательные ссылки на кандидата и версию плана. Неполный источник и отсутствующий источник различать. |
| Время в `Stamp` | `created_idx` — индекс происхождения объекта. `observed_idx` — последний закрытый бар собственного `tf`, на котором эта версия известна. `0≤created_idx≤observed_idx`. `observed_at_utc=open_ts[observed_idx]+duration(tf)≤as_of_utc=T`. Все даты со смещением UTC. Не использовать позицию строки плавающего окна как постоянный индекс. |
| Индексы между графиками | Назначать стабильный номер временного слота относительно 1970-01-01 UTC, для недели относительно понедельника 1970-01-05. Пропуски остаются пропусками. Связь между масштабами только по закрытию UTC и версии. Кандидат и решение используют график последнего подтверждения. Объект из другого ТФ связывать по ссылке с собственной меткой доступности. |
| Происхождение | Для FVG начало тройки, для OB первый бар блока, для диапазона первая опора, для события начало контакта или при его отсутствии первый бар серии пробоя либо бар истечения, для кандидата локальный бар последней причины, для решения происхождение кандидата. `anchor_ref_ts` — открытие якорной свечи. Позднее подтверждение записывать новой версией. `as_of_utc` — граница доступных данных, `recorded_at_utc` в журнале — фактическое время записи. |
| Идентичность | `range_id` образовать из символа, графика, сегмента, направления, времени основания и цели BOS. `zone_id` дополнительно различает исходный тип, набор исходных времён и геометрию. `event_id` включает версию роли, номер теста, событие и время наблюдения. `candidate_id` включает сценарий, вариант, направление, упорядоченные ссылки, время и хеш конфигурации. Время фактической записи в ключ не входит. |
| Области значений | `ACTIVE` требует `0<dr_low<dr_high`, `eq=(dr_low+dr_high)/2` в цене. Пустые границы только у незавершённого состояния. Для зоны `0<lo≤hi`, нулевая ширина допустима только у уровня или границы. Ссылки разрешать по неизменяемым версиям. |
| Стадии | `plan=None` разрешено до проверки геометрии или при отказе до плана. Тогда нет симуляции исхода. `synthetic_plan=True` требует сохранённый план и `plan_ref`, не может сопровождать реальную заявку. Для строгой изоляции у новых записей без плана `synthetic_plan=False` и `record_kind=observation`. |
| Совместимость | Внутри `LONG/SHORT`. Для `setup.direction` и `risk_engine.evaluate` отображать в `buy/sell`, для хранилища сигнала и расчёта расходов в `BUY/SELL`. Неизвестное значение отклонить, не считать его продажей. |

### 2.4. Переключатели и возврат к штатной работе

Добавлять только на этапе 2. Все перечисленные имена с префиксом `RZ_` новые. В `config/settings.py` определить типизированный снимок с именами полей в нижнем регистре. Динамически перечитываемую часть вынести в новый `config/range_zone_runtime.py`. Таблица задаёт полный набор управляющих ключей, числовые профили загружаются отдельно по утверждённому хешу.

| Ключ | Тип и начальное значение | Назначение |
|---|---|---|
| `RZ_ENABLED` | `bool=false` | Общая отсечка обеих ветвей. При выключении новые сигналы и теневые задания запрещены. |
| `RZ_SHADOW_AUDIT` | `bool=false` | Запись и расчёт гипотетических исходов в отдельном хранилище. Требуется для любого активного профиля. |
| `RZ_REVERSAL_TAGS` | `bool=false` | Разрешить обогащение базового разворота. |
| `RZ_FILTER_D1`, `RZ_FILTER_H4_DEPTH` | По одному `Mode=off` | Допустимы `off, shadow, veto`. Положение в дневном и четырёхчасовом DR соответственно. |
| `RZ_FILTER_VOLUME`, `RZ_FILTER_ANTI_CLIMAX` | По одному `Mode=off` | Объём и кульминация независимы. Те же три режима. |
| `RZ_FILTER_RECLAIM`, `RZ_FILTER_MIN_RR`, `RZ_FILTER_RETESTS` | По одному `Mode=off` | Отдельные фильтры возврата, запаса до цели и числа тестов. |
| `RZ_SCENARIO_DEVIATION_RECLAIM`, `RZ_SCENARIO_BREAK_AND_RETEST`, `RZ_SCENARIO_DR_V2_CASCADE` | По одному `Mode=off` | Для каждого разрешены `off, shadow, live`. `live` недоступен в сборке T2. |
| `RZ_LIVE_ALLOWED` | `bool=false` | Общий допуск запретов и самостоятельных сигналов. Одного флага недостаточно. |
| `RZ_PROFILE_SHA256` | `str=""` | Идентификатор неизменяемого проверенного профиля с перечнем допущенных гипотез, версий и символов. Пустой или не совпавший хеш отключает расширение. |
| `RZ_H4_DEPTH_LIMIT` | `Decimal=0.25` | Порог направленной глубины, область от 0 до 0.5 исключительно. Только для выделенного опыта. |
| `RZ_QUEUE_MAX`, `RZ_SHADOW_MIN_N` | `int=256` и `int=100` | Размер отдельной очереди и минимум завершённых теневых позиций на вариант. Положительные целые. |

`AUDIT_DEDUP=true` — обязательное свойство нового журнала. Если в целевой ветке уже есть одноимённый ключ, проверить его без изменения глобального поведения. При его отсутствии реализовать уникальность на уровне схемы, без выключаемой защиты. Не использовать `CONTINUATION_ENABLED` как переключатель новых сценариев.

**Откат.** Для процесса, который стартовал с расширением, читать только список разрешённых ключей из явно указанного файла `.env` через `dotenv_values(..., interpolate=False)` до цикла, перед созданием задания и непосредственно перед допуском в транзакцию. Стартовая конфигурация задаёт верхнюю границу полномочий. Изменённый файл может немедленно уменьшить их. При конфликте источников, пропуске обязательных ключей, ошибке или смене версии считать расширение выключенным. При старте с `RZ_ENABLED=false` весь путь чтения и обмена данными расширения не создаётся. Для последующего первого подключения нужен согласованный выпуск. Не полагаться на повторный `load_dotenv()` и старые ссылки на глобальный объект. См. [правила загрузки python-dotenv](https://github.com/theskumar/python-dotenv/blob/main/README.md).

**Приёмка шага 2.** Конструкторы и сериализация проходят проверку типов, неизменяемости, отрицательных примеров и повторяемости ключей. Все поля матрицы имеют единственный смысл. Нулевой профиль сохраняет штатные настройки, контрольную сумму базового снимка и порядок вызовов. Невалидное включение запрещает только расширение.

<a id="step-3"></a>

## Шаг 3. Сканирование по закрытым свечам

<a id="time"></a>

### 3.1. Единая шкала времени

`T` — граница последнего доступного закрытия 15m. Все следующие блоки алгоритма являются псевдокодом. Обозначения `O,H,L,C,V` относятся к открытию, максимуму, минимуму, закрытию и объёму. `BH=max(O,C)`, `BL=min(O,C)`. Индексные интервалы с двумя точками включают концы. Индексация с двоеточием использует правила Python. `τ` — шаг котировки. `s=+1` для покупки и `s=-1` для продажи.

| График | Длительность | Ожидаемые 15m | Начало корзины UTC |
|---|---:|---:|---|
| `15m` | 900 с | 1 | 00, 15, 30, 45 минут часа |
| `1h` | 3 600 с | 4 | Начало часа |
| `4h` | 14 400 с | 16 | 00, 04, 08, 12, 16, 20 часов |
| `1d` | 86 400 с | 96 | 00:00 |
| `1w` | 604 800 с | 672 | Понедельник 00:00 |

1. Проверить инструмент, источник, часовой пояс, положительные цены, конечность, порядок и сетку времени. Для торговых данных требовать `0<L≤min(O,C)≤max(O,C)≤H`. Отрицательный объём недопустим. Отсутствующий объём помечать неизвестным. Не выдавать заполненную нулём свечу за настоящую. При конфликтующих дубликатах изолировать сегмент. Повторную доставку полностью идентичного события погасить по ключу до изменения состояния.
2. Ограничить исходные свечи условием `open_ts+15m≤T`. Проверить пропуски по ожидаемой сетке UTC, включая её хвост до T. Длина серии отсутствующих завершённых слотов увеличивается только по мере их фактического закрытия. При одном вызове на несколько слотов пройти их строго по времени. Отсутствие вызова планировщика не равно отсутствию рыночных данных.
3. Зафиксировать отдельные состояния 15m, 1h, 4h, 1d и 1w. Адаптер сверяет строгие агрегаты с `backtest/resampler.py:71–116`, `resample_ohlcv(df_15m, target_tf, source_tf="15m")`. Штатная функция проверяет количество, первую и последнюю метки и отбрасывает неполные корзины. Её не менять. В `time_gaps.py` собирать каждый график непосредственно из исходных слотов 15m. Никогда не собирать неделю из уже отфильтрованных дней. Не импортировать адаптер из чистого ядра.
4. Не публиковать корзину, пока `start+duration(tf)>T`, даже при достаточном числе наблюдений. Прогрев начинается с первой границы, покрытой входным интервалом. Обрезанный при чтении первый интервал не считать полной историей. Неполный правый край не считать разрывом до наступления срока. Для каждого пропуска учитывать зависимости немедленно, не ждать следующей имеющейся строки.
5. Для признания слота полученным требовать уникальную метку UTC и допустимые цены. В проверяемом биржевом наборе требовать также валидный столбец объёма согласно разделу 5.2. Повреждённые записи, противоречивые дубли, поддельные заполнители и неподтверждённая история не покрываются послаблением 95%. Зафиксировать ошибку источника. Синтетическая свеча без V годится для ценового модульного теста, её объёмные признаки неизвестны.

**Политика пропусков.** Непрерывная серия отсутствующих 15m проходит через границы часа, дня, понедельника и вызовов. Сброс соответствующего масштаба выполнить один раз, при первом достижении порога каждой серии. Сбросить счётчик на первой годной 15m. Обновлять его отдельно для каждого инструмента. Различать пропуск рыночного слота и нарушение целостности данных. В последнем случае остановить зависимую ветвь. Долю заполнения считать отдельно по каждой закрытой корзине. Нельзя округлять процент перед сравнением.

| Событие | Результат и судьба состояния |
|---|---|
| Пропущен хотя бы один завершённый слот | Для 15m, 1h, 4h сразу `RZ_DATA_GAP`. Новый сегмент, сброс окон, ATR, объёмного среднего, фракталов, зон, BOS, пары 1h и ожиданий. Отменить неисполненные намерения. Открытый модельный исход получает `CENSORED_GAP`. Активные реальные позиции продолжает обслуживать штатный трекер. Строгие неполные агрегаты не выпускать. |
| 1d, непрерывная серия достигла 16 слотов | Сбросить дневной сегмент и его прогрев при первом достижении 4 часов. До свежего контекста запретить выводы по нему. Сам по себе сброс дня неделю не сбрасывает. |
| 1w, непрерывная серия достигла 96 слотов | Сбросить недельный сегмент и прогрев после суток отсутствия. Для обоих старших графиков приоритет у сброса. Не создавать агрегат из цен по обе стороны сброса. Возобновлять сбор с первой новой границы после разрыва, допустима сама граница при наличии на ней первого годного слота. |
| Завершённый старший интервал со всеми слотами | `partial_htf_bucket=False` на самом баре. При отсутствии сброса обновить индикаторы и состояние штатно. |
| Неполный 1d или 1w, порог пройден и нет сброса | `partial_htf_bucket=True`. Достаточно 92–95 из 96 либо 639–671 из 672. Сохранить сегмент и обновить ATR на принятом агрегате. Отдельно хранить долю, число и расположение пропусков. |
| Меньше 95%, но без непрерывного пропуска требуемой длины | `RZ_HTF_INSUFFICIENT`. Корзина недоступна, `Bar` не выпускать. Сохранить `segment_id` и численное состояние ATR без обновления. Снять прежние ссылки допуска. Старый снимок не считать текущим. Погасить дискретные окна и незавершённые гипотезы. Для следующего пригодного агрегата взять предыдущий принятый C для TR, пометить возобновление и заново подтвердить структуру. |

У принятой частичной корзины открытие и закрытие — первая и последняя наблюдаемые цены O и C, максимум и минимум — по имеющимся слотам. Объём суммировать без масштабирования. Сохранить `first_seen_open_utc` и `last_seen_open_utc`, не подменять ими время доступности. Номинальное время закрытия остаётся концом календарной корзины. Пониженная полнота не доказывает отсутствие теста, свипа или касания цели в пропущенное время.

Частичный 1d или 1w служит контекстом. Его можно использовать для помеченного положения в DR. Не подтверждать им непрерывный путь цены, исполнение, отсутствие взаимодействия или обязательный контакт с родителем. Не формировать FVG, OB, свинги и подтверждение X-2 по окну с пропущенными исходными участками. В точке пропуска разорвать только соответствующее дискретное окно. На старшем графике при одном пропуске не сбрасывать весь прогрев. Если для структурного решения требуется недоказанный факт, вернуть `UNKNOWN`. Никакого переноса исключений на торговые графики. Для сценария, зависящего от сброшенного родителя, отменить неисполненную заявку, любые последующие решения требуют новой ссылки.

**ATR.** Использовать сглаживание Уайлдера. Первое значение — среднее `atr_len` принятых истинных диапазонов с известным предыдущим закрытием. База события — значение перед сигнальным баром его ТФ. Заморозить при первом контакте на весь эпизод. Для защиты плана брать последний доступный закрытый ATR 4h на момент решения. До прогрева, при нулевом ATR или недоступном обязательном родителе не подставлять константу. В метаданных отдельно хранить качество текущего бара и накопленного состояния. Если рекуррентный ATR зависит от частичного бара, не стирать флаг происхождения ATR при поступлении одной полной свечи.

```python
def advance_missing_run(previous_run, slot_ok, cfg):
    run = 0 if slot_ok else previous_run + 1
    resets = []
    if run == 1:
        resets.extend((TF.M15, TF.H1, TF.H4))
    if run == cfg.d1_gap_reset_bars_15m:
        resets.append(TF.D1)
    if run == cfg.w1_gap_reset_bars_15m:
        resets.append(TF.W1)
    return run, tuple(resets)

def htf_quality(tf, present, closed, reset_in_bucket, cfg):
    if not closed:
        return "FORMING"
    expected = {TF.D1: 96, TF.W1: 672}[tf]
    if type(present) is not int or not 0 <= present <= expected:
        raise ValueError("RZ_BAD_SLOT_COUNT")
    if reset_in_bucket:
        return "RESET"
    if D(present) < D(expected) * cfg.htf_min_completeness:
        return "MISSING"
    return "FULL" if present == expected else "PARTIAL"

def on_close(T, slot, previous, cfg):
    # Один вызов на каждую границу 15m. slot отсутствует, если свеча потеряна.
    assert T == floor_15m_utc(T)
    state = copy_state(previous)
    valid = unique_complete_slot_or_missing(slot, T)
    state.run, resets = advance_missing_run(state.run, valid, cfg)
    apply_resets_and_record_missing_slot(state, T, resets, valid)
    if valid:
        settle_existing_orders_only(state.orders_eligible_before(T), slot)
    else:
        cancel_pending_and_censor_model_positions(state, T)
    # Пропуск последней 15m не должен отменить закрытие дня или недели.
    for tf in (TF.W1, TF.D1, TF.H4, TF.H1, TF.M15):
        bucket = advance_bucket_from_slot(state, tf, slot, T)
        if not bucket.closed:
            continue
        quality = classify_with_reset_priority(bucket, tf, cfg)
        if quality in ("RESET", "MISSING"):
            suppress_unavailable_context_and_dependents(state, tf, T)
            continue
        k = materialize_bar(bucket, quality)
        assert k.open_ts + duration(tf) == T
        left = snapshot_known_at_or_before(state, tf, k.open_ts)
        update_existing_zones_and_ranges(state, k, left)
        confirm_pivots_fvg_ob_and_bos_on_valid_windows(state, k, left)
        publish_new_versions_and_volume_tags(state, k)
        invalidate_or_escalate_children(state, k)
    if valid:
        decide_with_frozen_data(state, T)
    return freeze_state_and_events(state, T)

def true_range(k, previous_accepted_close):
    return max(k.h-k.l, abs(k.h-previous_accepted_close),
               abs(k.l-previous_accepted_close))

def next_atr(old_atr, tr, n):
    return ((n-1) * old_atr + tr) / n
```

`classify_with_reset_priority` применяет `htf_quality` к 1d и 1w, на остальных графиках допускает только полную корзину без разрыва. Флаг сброса относится ко всей затронутой корзине. Непрерывный разрыв, начавшийся в предыдущей корзине, учитывать при проверке достижения порога в текущей. Старые результаты после нового сброса задним числом не менять. Адаптер записывает события и отметку времени одной транзакцией даже при отсутствии слота. Исправленные данные порождают новую версию набора и отдельный прогон.

Обрабатывать пропущенный вызов планировщика проходом по всем доступным T последовательно. После наверстывания не отправлять в работу старые входы. При общем закрытии сначала обновить старшие ограничения. Свеча подтверждения на младшем графике должна открыться после появления предпосылки или точно в этот момент. Контекст для метки положения можно читать на самом T. Например, новое условие 4h известно в 12:00. Свеча 1h 11:00–12:00 не является его реакцией. Первой может быть 12:00–13:00. Входы, исполненные до отмены, не исчезают из истории.

<a id="detectors"></a>

### 3.2. Детекторы структуры, OB и FVG

| Признак | Вверх, поддержка или LONG | Вниз, сопротивление или SHORT | Момент доступности |
|---|---|---|---|
| Фрактал с окном `(l,r)` | `L[i]<min(min(L[i-l:i]),min(L[i+1:i+r+1]))` по объединению соседей | `H[i]>max(max(H[i-l:i]),max(H[i+1:i+r+1]))` | Закрытие `i+r`. Использовать как левый объект только с `i+r+1`. В `rightmost` разрешить равенство только слева, справа строго. |
| Уровень BOS | Предыдущий подтверждённый верх `F=H[i]` либо `BH[i]` | Предыдущий подтверждённый низ `F=L[i]` либо `BL[i]` | Фиксировать последний доступный непогашенный уровень до открытия импульса `m` и не менять в пределах этой ноги. Для одиночного пробоя `m=k`. |
| BOS | `C[k]>F+δ`, при полном теле `BL[k]>F+δ` | `C[k]<F-δ`, при полном теле `BH[k]<F-δ` | `δ=bos_buf_atr·ATR[k-1]`. Приоритет у переопределения 4h. Равенство не проходит. Цель потребляется однажды. При `require_cross` дополнительно требовать `O[k]≤F` вверх или `O[k]≥F` вниз. Перешедший гэп без пересечения погашает цель без сигнала. |
| Свип опоры | `L[a]<F` и первое `C[t]>F` при `a≤t≤a+reclaim_bars` | `H[a]>F` и первое `C[t]<F` в тот же срок | По закрытию `t`. Для `full_body` проверять `BL[t]>F` либо `BH[t]<F`. До возврата держать экстремум всего эпизода. Новый выход не продлевает срок. |
| FVG по теням | `L[k]>H[k-2]`, зона `[H[k-2],L[k]]` | `H[k]<L[k-2]`, зона `[H[k],L[k-2]]` | Только на закрытии `k` при трёх непрерывных слотах. |
| FVG по телам | `BL[k]>BH[k-2]`, зона `[BH[k-2],BL[k]]` | `BH[k]<BL[k-2]`, зона `[BH[k],BL[k-2]]` | То же. Равенство не создаёт зазор. |
| Встречная свеча OB | Последняя `j<m` с `C[j]<O[j]` | Последняя `j<m` с `C[j]>O[j]` | Искать от `m-1` влево не более `leg_lookback`, до разрыва или противоположного BOS. `m` — первая свеча направленного выхода за блок. |
| Подтверждение OB | `C[m]>O[m]` и `C[m]>hi` | `C[m]<O[m]` и `C[m]<lo` | Без требования FVG на `m`. С ним на `m+1` после зазора направления на `m-1,m,m+1`. Отмена при закрытии за защитной границей до подтверждения. |
| Внутренний свип | `D<F<M` и `D≤x<F`, `F-x≥ε`, `max(H[i+1:a])-F≥pullback_frac·W` | `M<F<U` и `U≥x>F`, `x-F≥ε`, `F-min(L[i+1:a])≥pullback_frac·W` | Внутреннее окно `internal_lr`, `x` — край эпизода, возврат по правилу свипа. `ε=max(τ,sweep_min_atr·A,sweep_min_frac·W)`. Свип внешней границы имеет приоритет. |

Для FVG требовать `hi-lo≥max(τ,fvg_min_atr·ATR[k-1],fvg_min_pct·abs(C[k-1]))`. Если включён порог импульса, для средней свечи `m=k-1` или свечи выхода OB требовать `s·(C[m]-O[m])>0` и `s·(C[m]-O[m])≥impulse_atr·ATR[m-1]`. Для OB с режимом всей свечи брать `[L[j],H[j]]`, для тела `[BL[j],BH[j]]`. В серии объединять подряд идущие встречные свечи в пределах окна до первой смены знака или доджи. Требовать минимум две. Нижняя граница — минимум выбранных нижних точек, верхняя — максимум верхних. Нулевую ширину отвергать.

Новый объект становится доступен по закрытию подтверждения. Тест разрешён со следующего бара. Сохранить одновременно **все** FVG, OB, уровни и события. Для одного касания нескольких зон выпускать отдельные записи по каждому `zone_id`. Не завершать поиск при первой найденной неэффективности. Если цена проходит три глубины сразу, хранить три пересечённых порога вместе с одной максимальной глубиной эпизода. Наблюдения не равны независимым сделкам.

<a id="ranges"></a>

### 3.3. Автомат диапазонов RangeEngine

Пусть `D=dr_low`, `U=dr_high`, `W=U-D>0`, `M=eq=(D+U)/2`. Начальный цикл нейтрален. После `cycle_bos_count` последовательных пробоев разных целей одного направления включить соответствующий цикл. Противоположный BOS обнуляет серию и начинает новую. При отсутствии подтверждённого направления и действующего DR не выдавать направленный план.

**Последнее взаимодействие.** В режиме `sweep_after_test` нужен порядок `k<r≤a0≤t<b`. Здесь `k` подтверждает FVG, `r` — вход в него, `a0` — начало свипа, `t` — возврат, `b` — BOS. Далее в формулах границ `a` — индекс экстремума на `[a0,t]`, а для контакта FVG без свипа на `[r,t]`. В режиме `sweep_or_fvg` достаточно валидного возврата от ранее известного FVG или снятия фрактала. В обоих режимах опорный эпизод должен завершиться до `b`. У FVG завершение означает закрытие со стороны подхода за ближним краем. Для структурного журнала следующее касание после выхода — новый эпизод. Торговый лимит повторов ведётся отдельно.

| Правило | Детерминированное решение в момент `b` |
|---|---|
| `last_interaction_stretch` | Из эпизодов после подтверждения опорной цели, завершённых до пробоя, исключить сломанные опоры и тесты мельче `anchor_min_fill`. Базово выбрать самый поздний `t`, затем поздний бар экстремума и минимальный канонический ID. Граница берётся по экстремуму выбранного эпизода, не по его последнему закрытию. |
| `extreme` и `strongest_first` | Для первого выбрать самый низкий минимум или самый высокий максимум. Для второго вычислить `(max H-L[a])/ATR[t-1]` либо `(H[a]-min L)/ATR[t-1]` на отрезке после возврата до ближайшего из следующего теста исключительно, `b` и `t+impulse_window` включительно. Пустое окно пропустить. При равной силе выбрать ранний эпизод. |
| Нет ребаланса | При росте все `L[j]>hi` для `k<j≤b`, при снижении все `H[j]<lo`. При `k=b` окно пустое. `last_opposite` выбирает последнюю встречную свечу, `first_fvg` — `k-2`, `bos_bar` — `b`, `leg_base` — край между последним известным основанием ноги и `m`, `off` даёт отказ. Любой тест до BOS включительно исключает запасную ветвь. Пробой до формирования FVG сюда не попадает. |
| Границы | Вверх `D=L[a]`, `U=max(H[a..b])`. Вниз `U=H[a]`, `D=min(L[a..b])`. В режиме тела заменить `L,H` на `BL,BH`. Индекс равного экстремума выбирать по `extreme_tie`. Для `bos_bar` единственный бар разрешён только при `on_bos`. |
| Левая сторона | Отдельно у обоих краёв искать объект, известный к открытию свечи экстремума, с подходом с нужной стороны. Для нижнего края `F` — старый минимум или верх бычьего FVG, для верхнего — максимум или низ медвежьего FVG. `touch` требует `L≤F≤H` либо фактического пересечения зоны. `pierce_reclaim` требует `L<F<C` снизу либо `H>F>C` сверху. Для `near` добавить `0<L-F≤tol` либо `0<F-H≤tol`, `tol=left_interaction_tol_atr·A`. `ce` требует достижения середины зоны и закрытия не за дальним краем, у фрактала использовать `touch`. Недоход не исполняет лимит. |
| Момент фиксации | Для `on_bos` не раньше закрытия `b`. Для `both_pivots` не раньше `max(b,low_idx+r,high_idx+r)` и только при истинности обоих окон. Заново проверить заменённый экстремум по состоянию на его собственное время. `fallback_exempt` заменяет только проверку левого контакта запасного основания. |

| Текущее состояние | Условие на закрытом баре | Переход и эффект |
|---|---|---|
| `SEEK` | Есть BOS и опоры в правильном порядке | При двух контактах и полном подтверждении → `ACTIVE`. Если не хватает правых баров → `WAIT_PIVOT`. Если отсутствует контакт → `PENDING_STRETCH`. Зафиксировать исходный `b`. |
| `PENDING_STRETCH` | Отсутствует верх или низ | Сохранять известный край. Для отсутствующего верха `U*=max(U*,H[k])`, для низа `D*=min(D*,L[k])`, при отсутствии обоих обновлять оба. При режиме тела использовать `BH,BL`. Контакт проверять у нового экстремума или допустимого равенства. Если после BOS заменено начало движения, требовать свежий BOS за новой целью. |
| `PENDING_STRETCH` либо `WAIT_PIVOT` | Новая связка подтверждена, либо `k=b+stretch_ttl` | Сначала отмена при потере родителя или обратном BOS. Затем проверка последнего допустимого контакта. При успехе → `ACTIVE`. В срок можно один раз применить `try_fallback` при доказанном отсутствии возврата и разрешённом исключении. Иначе → `EXPIRED`. Новые экстремумы не продлевают таймер. |
| Ожидание | Нарушена фиксированная сторона | Выход закрытием отменяет гипотезу. При выходе только тенью `missing_only` отменяет, `both_until_contact` сбрасывает связь этой стороны и проверяет новый экстремум. До `ACTIVE` нет ни сделки, ни счёта диапазона в паре. |
| `ACTIVE` | `D≤O≤U` и `D≤C≤U`, одна тень ниже `D` или выше `U` | Событие `WICK_EXPANSION`. Перенести только задетый край на тень, пересчитать M, увеличить версию, снять ожидающие заявки старой версии. Прежний SL не отодвигать. Две тени → `pause` с возвратом в `SEEK` либо `expand_both` без входа на этом баре. |
| `ACTIVE` | При росте `C<D`, при снижении `C>U` | При `immediate` сразу `RANGE_INVALIDATED`. При `reclaim_window` → `DEVIATING` со старыми краями и проверками одиночного уровня из 3.4. Выход по направлению `C>U` при росте либо `C<D` при снижении означает возможное завершение по той же политике подтверждения. |
| `DEVIATING` | Допустимый возврат к прежнему диапазону в срок | `RANGE_DEVIATION_RECLAIM` → `ACTIVE` с новой версией и экстремумом эпизода. Буфер пробоя и срок считать от старой границы. При подтверждённом пробое → `RANGE_INVALIDATED` против гипотезы или `COMPLETED` по направлению. При недопустимом возврате без доказанного пробоя → `SEEK`, запрет сделки. |
| `COMPLETED` | Перебитие по направлению | Искать следующую опору до первого пробойного бара, затем учесть экстремумы до подтверждения. Сохранить снимок завершённой структуры. Новый ID только за новую цель. |
| `RANGE_INVALIDATED` | Пробой против направления | Погасить планы этой версии, передать событие в правила каскада. Возврат старую версию не оживляет. |

Если открытие за краем и закрытие внутри, пометить гэп. В режиме немедленного слома приостановить новые входы до новой разметки. В оконной модели для возврата нужен реально пересечённый уровень. При возврате через весь DR за противоположную сторону отменить текущую гипотезу без сделки. Равенство закрытия краю не подтверждает BOS.

**Каскад.** При `escalate_x_plus_1` после слома бычьего 4h сохранить снимок и состояние `WAIT_PARENT`. Пока живы бычьи 1d и 1w, смотреть только известный триггер в нижней половине 1d. Нужен закрытый контакт на 1d, затем новый свип и BOS на следующих 4h. Создать новый 4h ID, вход на последующем тесте его зоны. При `fresh_only` требовать свежий контакт, при `active_known` разрешить ещё активный контакт с доказанным временем. При потере 1d поднять проверку к 1w. Если пригодного родителя нет, ждать. При достижении старшей цели завершить цепочку. Для медвежьего контекста использовать верхнюю половину и зеркальные условия. `flip` требует самостоятельной встречной структуры с обоими контактами. `hybrid` разрешает после слома 4h два новых 1h внутри действующего 1d только до середины 1d. Этот вариант учитывается отдельно от обычной пары внутри 4h.

<a id="flip"></a>

### 3.4. Автомат зон ZoneLifecycleEngine

Роль LONG означает поддержку, SHORT означает сопротивление. `a=lo`, `b=hi`, `w=b-a`. В начале эпизода заморозить `A=ATR[j-1]`, `u=max_dev_atr·A`, `v=break_buf_atr·A`, `r=retest_tol_atr·A`, `N=max_dev_bars`. При полном гэпе без контакта заморозить A перед первым баром серии пробоя. У события без контакта `first_contact_idx=extreme=fill_pct=None`, `test_no=0` до первого теста. Бакет `NO_CONTACT`. `j` — первый контакт, `d` — первое пересечение дальнего края, `t` — текущая свеча, `x` — наиболее удалённая точка с начала контакта. Буквы в этом разделе локальны.

| Проверка | LONG | SHORT |
|---|---|---|
| Подход и тест | `C[j-1]>b`, `L[j]≤b` и `H[j]≥a` | `C[j-1]<a`, `H[j]≥a` и `L[j]≤b` |
| Экстремум и глубина | `x=min(L[j..t])`, `f=(b-x)/w` | `x=max(H[j..t])`, `f=(x-a)/w` |
| Отбой | `C[t]>b` | `C[t]<a` |
| Девиация и величина | `x<a`, `e=a-x` | `x>b`, `e=x-b` |
| Возврат за дальний край | `C[t]>a` | `C[t]<b` |
| Условие пробоя по закрытию | `C[t]<a-v` | `C[t]>b+v` |
| Пробой по всему телу | `BH[t]<a-v` | `BL[t]>b+v` |
| Полный выход для повторного взвода | `L[t]>b` | `H[t]<a` |
| Новая роль после пробоя | Сопротивление SHORT | Поддержка LONG |

| Условие | `fill_bucket` | Что хранить |
|---|---|---|
| `w=0` | `LEVEL` | `fill_pct=None`, расстояние в цене и ATR. При точном касании и отбое без выхода выдать `TOUCH_REJECT`, при пересечении проверить девиацию без деления. |
| `f<0` | `NEAR` | Недоход только для аналитики. Нет теста и исполнения. |
| `f=0` | `TOUCH` | При отбое `TOUCH_REJECT`. |
| `0<f<0.25` | `SHALLOW` | Сохранить даже при глубине 1%. |
| `0.25≤f<0.5` | `FILL_25` | Частичное заполнение. |
| `0.5≤f<1` | `CE_50` | Тест середины и глубже. |
| `f=1` | `FULL_FILL` | Полное заполнение. Закрытие на дальнем крае ещё не отбой. |
| `f>1` | `DEVIATION` | Не обрезать f. Отдельно записать `excursion_atr=e/A`. |

Значение `fill_pct=f` хранится как доля, в том числе больше 1. Умножать на 100 только для отображения процентов. `crossed_levels` содержит только впервые пройденные в этом эпизоде пороги из `(0,0.25,0.5,1)`. При скачке глубины до 0.8 с первой свечой записать 0, 0.25 и 0.5. Глубина, тип взаимодействия и решение о входе — три разных поля.

| До | Условие в порядке проверки | После и действие |
|---|---|---|
| Любая незавершённая роль | Наступил разрыв или истёк срок роли | `EXPIRED`. Разрешён последний бар `expires_idx=first_active_idx+zone_ttl-1`. При разрыве не симулировать проход через недостающие цены. |
| Любая исходная роль, включая ожидание | `run = run+1` при пробойном условии текущего бара, иначе `run=0`. `run>N` | `BREAK_CONFIRMED` имеет приоритет над попыткой возврата. Закрыть исходную роль и снять лимиты. Сохранить `break_idx=t`. |
| `ACTIVE` | Первый контакт | `TESTED`, увеличить `test_no` один раз, зафиксировать `j,A,x`. В этот же проход проверить глубину, выход и отбой. При гэпе целиком за зоной вести только проверку пробоя без фиктивного теста. |
| `TESTED` | Есть проникновение, нет выхода за дальний край | При `0<f<1` → `MITIGATED_PARTIAL`. Для `f=1` сохранить `TESTED` с признаком полного заполнения. |
| `TESTED` или `MITIGATED_PARTIAL` | Отбой до `j+reaction_bars` включительно без девиации | Выдать единственный `TOUCH_REJECT` при нуле или `DEEP_FILL` при положительной глубине. Затем `WAIT_EXIT`. Без отбоя по сроку → `WAIT_EXIT` без входа. |
| `TESTED` или `MITIGATED_PARTIAL` | `e>0` | `DEVIATING`, запомнить `d=t` только при первом выходе. Сейчас же проверить возврат. Прокол тенью и допустимое закрытие на том же баре разрешены. |
| `DEVIATING` | `0<e≤u` и возврат при `d≤t≤d+N` | `SWEPT_AND_RECLAIMED`. Событие `DEVIATION_RECLAIM` на этом закрытии. До возврата может быть от 1 до N закрытий снаружи или только тень. |
| `SWEPT_AND_RECLAIMED` | `inside` допускает вход сразу, `beyond_near_edge` ждёт полного отбоя не дольше `reaction_bars` после возврата | При решении или истечении срока → `WAIT_EXIT`. При повторном выходе до строгого отбоя отменить сигнал. Не продлевать срок и не создавать вторую сделку за тот же эпизод. |
| `DEVIATING` | `e>u` либо на `d+N` нет возврата и `run≤N` | `SUSPENDED`. Нового входа от исходной зоны нет. Продолжать считать подряд идущие пробойные закрытия. При возврате без подтверждённого пробоя → `EXPIRED`, включая возврат на свече чрезмерного прокола. |
| `BREAK_CONFIRMED` | Только с `break_idx+1` | `FLIP_ACTIVE` с теми же ценами, обратной ролью, новой версией и новым сроком. Обнулить тесты и счётчик. FVG становится `iFVG`, OB становится `BREAKER`, прочие объекты становятся `FLIP_ZONE`. |
| `FLIP_ACTIVE` | Первый обратный контакт с новой стороны | Вести тест внутри роли по таблице ниже. До закрытия реакции сохранять экстремум. Ни одно промежуточное закрытие внутри зоны само по себе не завершает тест. |
| `FLIP_ACTIVE` | После проверки отмены роли допустимы цена, возврат и срок | `FLIP_RETESTED`, выдать `BREAK_AND_RETEST` один раз. При превышении разрешённой глубины **внутри** зоны или просрочке → `WAIT_EXIT` без сигнала. |
| Любая перевёрнутая роль | Приоритет до отбоя, ожидания и повторного взвода. Обратный пробой `run>N` или выход за дальний край дальше `δ`, в том числе при полном ценовом гэпе | `FLIP_INVALIDATED`, отменить намерения. Вторую смену роли на том же объекте не строить. |
| `FLIP_RETESTED` либо `WAIT_EXIT` | Отдельный более поздний бар целиком снаружи со стороны подхода | Сбросить экстремум и таймеры контакта. Возврат в `ACTIVE` либо `FLIP_ACTIVE`. Лимит повторных приказов не уничтожает историю последующих тестов. |
| `FLIP_INVALIDATED` или `EXPIRED` | Любой следующий бар | Конечное состояние версии. Для следующей гипотезы нужен новый объект. |

При `e>0` сначала проверять девиацию даже на последней свече обычного окна реакции. В ожидании строгого отбоя повторный выход определять по текущим `L,H`. Исторический экстремум не начинает второй эпизод. При `WAIT_EXIT` проверять новые пробойные закрытия, но не выдавать повторный возврат.

**Обратный тест без разрыва в допуске.** `j>break_idx` — первое фактическое пересечение зоны после закрытия с новой стороны. Для LONG проверять `C[j-1]>b`, `L[j]≤b` и `H[j]≥a`. Для SHORT проверять `C[j-1]<a`, `H[j]≥a` и `L[j]≤b`. Гэп целиком за зоной не означает контакт. На всём эпизоде использовать один замороженный положительный `A` перед контактом. Для гэпа без теста заморозить его перед первым перескоком.

| Величина | Поддержка после пробоя вверх | Сопротивление после пробоя вниз |
|---|---|---|
| Наибольшее проникновение в единицах цены | `y=b-min(L[j..t])` | `y=max(H[j..t])-a` |
| Единая верхняя граница | `q=retest_fill_max`, `δ=min(r,u)`, `cap=q·w+δ` | Та же формула. При `q<1` обязательно `δ=0` по контракту |
| Допустимое множество | `0≤y≤cap` | `0≤y≤cap` |
| Касание, заполнение, выход | `y=0`, `0<y≤w`, `y>w` соответственно | Те же интервалы. При `w=0` доля не вычисляется |
| Отмена эпизода | `cap<y≤w` → `WAIT_EXIT` | Аналогично. Более поздний отбой не спасает тот же тест |
| Отмена роли | `y>w+δ` либо `run>N` → `FLIP_INVALIDATED` | Аналогично, включая `WAIT_EXIT` и `FLIP_RETESTED` |
| Завершение отбоя | `C[t]>b` до `j+reaction_bars` включительно | `C[t]<a` в тот же срок |

При `q=1` и положительном допуске верхняя граница непрерывно продолжается за полное заполнение. При `q<1` ветвь за дальним краем запрещена. Для одиночного уровня `w=0` разрешён точный контакт, дополнительный выход только при `q=1` и `δ>0`. Для любого выхода дополнительно требуется `t≤d+N`, где `d` — первый бар за дальним краем. На последнем допустимом баре проверять отбой до истечения. Если отбоя нет, перейти в `WAIT_EXIT`. Сохранять экстремум с первого контакта, все отвергнутые наблюдения и точную причину. При превышении `max_zone_retests` ставить отказ только в соответствующем фильтре. Защитный выход не отменяется последующим возвратом.

```python
def flip_depth(y, width, atr, cfg):
    if width < 0 or atr <= 0:
        raise ValueError("RZ_GEOMETRY")
    if y < 0:
        return "NO_CONTACT"
    extra = min(cfg.retest_tol_atr, cfg.max_dev_atr) * atr
    if y > width + extra:
        return "FLIP_INVALIDATED"
    if y > cfg.retest_fill_max * width + extra:
        return "WAIT_EXIT"
    return "DEPTH_OK"  # Для сигнала ещё нужны время, контакт и закрытие.

def update_role(z, bar, cfg):
    if z.state in (ZoneState.INVALID, ZoneState.EXPIRED):
        return z
    if segment_broken(z, bar):
        return expire(z)
    if z.state == ZoneState.BROKEN:
        if bar.idx <= z.break_idx:
            return z
        if bar.idx != z.break_idx + 1:
            return expire(z)
        z = activate_opposite_role_and_reset_counters(z, bar.idx, cfg)
    if bar.idx > z.expires_idx:
        return expire(z)
    z = update_break_run_once(z, bar, cfg)
    if z.break_run > cfg.max_dev_bars:
        return invalidate_flip(z) if is_flip(z) else confirm_break(z, bar.idx)
    if is_flip(z) and crossed_outer_limit_now(z, bar, cfg):
        return invalidate_flip(z)
    if z.state in (ZoneState.WAIT_EXIT, ZoneState.RETESTED):
        return rearm_only_on_later_full_exit(z, bar)
    if is_flip(z):
        return test_with_flip_depth_and_deadlines(z, bar, cfg)
    z = update_contact_and_extreme_if_applicable(z, bar, cfg)
    if z.state == ZoneState.SUSPENDED:
        return expire(z) if reclaimed(z, bar) else z
    if z.state == ZoneState.RECLAIMED:
        return handle_strict_reaction_using_current_high_low(z, bar)
    if crossed_far_edge(z) and exceeded_excursion_or_reclaim_deadline(z, bar):
        return expire(z) if reclaimed(z, bar) else suspend(z)
    if crossed_far_edge(z):
        return reclaim_or_wait(z, bar)
    return test_reject_or_rearm(z, bar)
```

`is_flip` определяется версией и происхождением роли даже в `WAIT_EXIT`. У новой роли `first_active_idx=break_idx+1`. На этой свече допускается первый тест. До теста `crossed_outer_limit_now` проверяет только фактический выход за дальний край с допустимым запасом. Внутри теста `test_with_flip_depth_and_deadlines` проверяет подход, экстремум и `flip_depth` до срока и сигнала. После сигнала либо отказа сохранить индекс перехода. Перевзвод возможен лишь на более поздней целой свече со стороны подхода. Он не создаёт новый контакт на этом же баре.

**Проверка серии пробоя.** Для сопротивления `[104,106]` при `N=2`, `v=0.2` и `u=0.6` закрытия `106.3,106.4,105.9` при максимуме 106.5 дают возврат на дедлайне. Ряд `106.3,106.4,106.5` даёт пробой только на третьем закрытии. Ряд `106.3,106.2,106.5` не даёт пробоя, равенство порогу прерывает серию.

**Обязательные примеры после смены роли.** Для той же зоны взять `A=1`, `τ=0.01`, `max_dev_atr=0.25`. В каждой строке рассматриваются независимые попытки с правильным подходом, отбоем в срок и без встречного пробоя. Значения LONG и SHORT зеркальны.

| `q` и `retest_tol_atr` | LONG, минимум | SHORT, максимум | Результат для каждой указанной цены |
|---|---|---|---|
| `1 / 0.10` | 104.60, 104.00, 103.90 | 105.40, 106.00, 106.10 | 70%, 100%, 105% допустимы. Последняя цена ровно на границе |
| `1 / 0.10` | 103.89 | 106.11 | На один тик дальше допуска, `FLIP_INVALIDATED` |
| `0.5 / 0` | 105.00 | 105.00 | Ровно 50%, допустимо |
| `0.5 / 0` | 104.99, 104.60, 104.00 | 105.01, 105.40, 106.00 | Глубже половины внутри зоны, `WAIT_EXIT` |
| `0.5 / 0` | 103.90 | 106.10 | Выход за край, `FLIP_INVALIDATED` |
| `0.5 / 0.10` | Любой | Любой | `ValueError` до сканирования |

Проверка свойства для всех допустимых пар настроек — если значение `y≥0` прошло проверку глубины, все меньшие неотрицательные значения проходят именно эту проверку. Условия направления, времени и закрытия тестируются независимо.

<a id="x2"></a>

### 3.5. Подтверждение свечой и объёмом · CandleVolumeEvaluator

Для каждого взаимодействия взять свечу подтверждения `k` и строго предыдущую `p=k-1` того же непрерывного графика. Для возврата это закрытие возврата, для ретеста — закрытие отбоя, для пробоя — последнее требуемое закрытие. Сохранять подтверждение пробоя отдельно от подтверждения ретеста. Для ожидающего лимита доступны только признаки, известные до выставления. Признак исполнения записать отдельно задним числом только для анализа. Не отбирать через него уже поданные приказы.

| Поле или режим | LONG | SHORT |
|---|---|---|
| Полярность `P` | `C[p]<O[p]` и `C[k]>O[k]` | `C[p]>O[p]` и `C[k]<O[k]` |
| `body_close` → `body_engulf` | `P and C[k]>O[p]` | `P and C[k]<O[p]` |
| `body_cover` | `body_engulf and O[k]≤C[p]` | `body_engulf and O[k]≥C[p]` |
| `wick_close` | `P and C[k]>H[p]` | `P and C[k]<L[p]` |
| `range_cover` | `wick_close and L[k]≤L[p]` | `wick_close and H[k]≥H[p]` |
| `close_in_third` при `R=H[k]-L[k]>0` | `3·(C[k]-L[k])≥2·R` | `3·(C[k]-L[k])≤R` |
| `body_ratio` | `abs(C[k]-O[k])/R` | Та же формула |
| Доля самой длинной тени | `max(H[k]-BH[k],BL[k]-L[k])/R` | Та же формула |

При доджи полярность ложна. При нулевом диапазоне отношения неизвестны. Величины без нулевого знаменателя сохранить. Смена типа объёма или единицы внутри окна запрещает сравнение. Источник `trades` или `ticks` подтверждает адаптер. Значение `unavailable`, пропуск, нулевой или нечисловой элемент требуемой базы дают `UNKNOWN`. Не искать другую предыдущую свечу.

| Режим | Условие при положительных сопоставимых объёмах |
|---|---|
| `previous` | `vol_vs_prev=V[k]/V[p] > vol_mult` |
| `sma` | `N=vol_sma_len`, `base=sum(V[k-N:k])/N`, `vol_vs_sma=V[k]/base > vol_mult`. Нужны все N предыдущих свечей. |
| `both` | Требуются оба строгих превышения. Эквивалентно `V[k]>vol_mult·max(V[p],base)`. |
| `off` | Множитель не применяется. Частный вариант проверки геометрии без утверждения о подтверждении объёмом. |
| `climax` | `vol_vs_sma>spike_mult` и одновременно `body_ratio≤small_body` либо доля тени `≥long_wick`. Повышенный объём обязателен в обоих случаях. |

```python
# Здесь all3/any3 сохраняют неизвестное значение, если исход не определён.
shape = evidence_by_mode[cfg.engulf_mode]
geometry = all3(shape, body_ratio >= cfg.min_body_ratio,
                close_in_third if cfg.close_third else True)
volume_engulf_confirm = all3(geometry, volume_rule[cfg.volume_mode])
climax = all3(vol_vs_sma > cfg.spike_mult,
              any3(body_ratio <= cfg.small_body, wick_ratio >= cfg.long_wick))
```

Все сравнения с неизвестным в этом псевдокоде трёхзначные. Ложь достаточна для отказа в конъюнкции, истина достаточна для принятия в дизъюнкции. Сначала сохранить независимые компоненты. В мягком режиме добавить тег и вычислить условный отказ. В строгом режиме требовать `volume_engulf_confirm=True`. Кульминация является самостоятельным признаком возможного истощения. `spike_policy=off` оставляет тег, `veto` запрещает импульс при истинном признаке. `wait_one` при всплеске требует `C[k+1]>H[k]` для покупки либо `C[k+1]<L[k]` для продажи. Дополнительно требовать направленное тело, долю тела не ниже `min_body_ratio` и выбранное сравнение объёма на `k+1`, без повторного требования противоположности свечей. Проверить сохранность структуры на закрытии этой свечи. При `volume_mode=off` правило кульминации отключить. При неуспехе снять намерение. При успехе время разрешения сдвигается на одно закрытие без продления сроков. Остальные проваленные фильтры это не отменяет. Такой перенос разрешён только для нового сценария. Исходный ICT нельзя переносить. В нём оценивать задержку только как отдельное наблюдение.

Контроль равенства при `V[p]=100`, `base=80`, `vol_mult=1.5`. Значение `V[k]=150` проходит только сравнение со средним. При `V[k]=170`, `body_ratio=0.2`, `spike_mult=2`, `small_body=0.25` есть признак истощения. Сам по себе он не открывает встречную позицию.

<a id="scenarios"></a>

### 3.6. Формирование кандидатов

**Независимые ветви.** Генератор структур всегда обновляет все объекты. Решение о доступности входа принимает следующий слой. Для каждого события с неизменяемыми ссылками построить отдельный кандидат. Если два сценария объясняют один тест, связать их общим `event_id`. Если разным зонам соответствует один бар, сохранить разные `event_id`. До итогового выбора не применять приоритет FVG, тип зоны, глубину или число тестов как повод прервать обход.

| Вариант | Когда появляется решение |
|---|---|
| `ICT_REVERSAL` | По существующему событию разворота связать его фактический уровень с пересекающимися зонами того же направления и времени. Без явной связи оставить пустой список. Дополнить отдельным тегом внутреннего свипа и всеми связанными взаимодействиями. Базовый план один. |
| `SCENARIO_DEVIATION_RECLAIM` | На 4h активной зоны либо отдельного уровня дождаться `DEVIATION_RECLAIM`. Для края DR в оконном режиме также допустим `RANGE_DEVIATION_RECLAIM`. События одной и той же границы связать единой причиной. При `immediate` закрытие за защитным краем DR не даёт возврата этого DR. Прокол тенью может быть отдельным событием уровня. |
| `SCENARIO_BREAK_AND_RETEST` | На 4h требуется `break_idx<first_contact_idx≤observed_idx` новой роли с `FLIP_RETESTED`. При `zone_entry=retest_close` решение на реакции. `observe` и `break_close` дают только метки. Полный пробой одним баром без последующей реакции не является сделкой. |
| `SCENARIO_DR_V2_CASCADE/trend` | Направление активного 4h согласовано с действующим `context_tf`. В пределах 4h есть подтверждённая зона его направления. Неиспользованная старая зона допустима только с полной историей. После закрытого теста ждать младшее подтверждение не больше `confirm_ttl` полных 1h. Кроме заранее выбранной ветви `direct`, новый часовой сигнал обязателен. |
| `SCENARIO_DR_V2_CASCADE/counter` | Часовая пара против направления действующего 4h, ещё не достигнута середина родителя. Отдельное правило сетки и блока ниже. |

**Направленный вариант.** Для зоны `[a,b]` с шириной `w` использовать `E(f)=b-f·w` при покупке и `E(f)=a+f·w` при продаже. Проверять цену после округления. При `direct` лимит на зоне 4h известен до её теста. Этот вариант доступен как контроль геометрии, уже отклонённый слепой вход не выдвигать повторно. Для `h1_edge, h1_quarter, h1_ce` нужны свип на следующем 1h или позднее, затем отдельный BOS, подтверждённый OB его ноги по `h1_ob_basis` и будущий тест при `f=0,0.25,0.5` соответственно. У этих режимов и `h1_close` требовать свип и последующий BOS одной ноги, `lo4≤L[a1]≤hi4` для LONG или `lo4≤H[a1]≤hi4` для SHORT и пересечение OB с зоной 4h. Для `h1_close` после формирования OB нужен последующий тест ближнего края и отбой с `C>O` при покупке или `C<O` при продаже. Для `h1_zone` достаточно нового сонаправленного OB или FVG 1h внутри окна, пересекающего зону 4h, то есть `max(lo1,lo4)≤min(hi1,hi4)`. Сохранить каждое совпадение. Использовать `entry_fill_frac` и для OB учитывать `h1_ob_entry`. В варианте с реакцией лимит не подавать. Пробитая зона, смена родителя или истечение окна отменяют намерение.

| `eq_policy` для направленного плана | Покупка при `p=(E-D4)/(U4-D4)` | Продажа при том же p |
|---|---|---|
| `strict` | `0≤p<0.5` | `0.5<p≤1` |
| `exclude_band` | `0≤p<0.5-e` | `0.5+e<p≤1` |
| `observe` | Зона пересекает полосу `[0.5-e,0.5+e]` → только ожидание 1h. Итог по `strict`. Вне полосы штатное правило. | Зеркально |
| `relaxed` | `0≤p≤0.5+e` только при подтверждении 1h и выполнении RR | `0.5-e≤p≤1` при тех же условиях |

Здесь `e=eq_band`. Внешние контекстные фильтры из шага 4 не меняют эту геометрию.

**Контртрендовая пара.** В таблице `R1=[d1,u1]`, `R2=[d2,u2]` — часовые диапазоны. Строчные `d1,d2` здесь цены. `t1,t2` — их подтверждения, `M4` — середина 4h. Хранить снимок R1 после его завершения по направлению. В строгой паре якорь R2 строго позже подтверждения R1. Пересчёт того же ID не даёт второй структуры. Брать последние два последовательных разных DR требуемой стороны, без встречного BOS между ними.

| Правило | Продажа внутри бычьего 4h | Покупка внутри медвежьего 4h |
|---|---|---|
| Общее | Два разных нисходящих BOS и по два контакта. Для каждого `D4≤di<ui≤U4`. Одна версия родителя. `0<t2-t1≤pair_ttl` в часовых слотах | Два разных восходящих BOS с той же вложенностью, сроком и контактами |
| `close_below` | `d2<d1` и существует `t1<j≤t2` с `C1[j]<d1-δ` | `u2>u1` и `C1[j]>u1+δ` |
| `lower_structure` | `d2<d1 and u2<u1`, отдельный BOS R2 | `u2>u1 and d2>d1`, отдельный BOS R2 |
| `weak_first` | Только в счётчике допустить отсутствие нижнего контакта R1 при верхнем. Сохранить остальные условия `close_below` | Допустимо отсутствие верхнего контакта R1 при нижнем. Незавершённый R1 не торговать |
| `pair_location` | Оба `p4(ui)>q` при `q=0.5,0.6,0.7` по имени режима либо `min(d1,d2)>M4` для `whole_half` | Оба `p4(di)<1-q` либо `max(u1,u2)<M4` |
| Цель ещё впереди | С первого верхнего якоря R1 до разрешения нет `L≤M4`, `E>M4` | С первого нижнего якоря R1 нет `H≥M4`, `E<M4` |
| Половина R2 при `require_h1_premium` | `E>(d2+u2)/2` | `E<(d2+u2)/2` |

`p4(x)=(x-D4)/(U4-D4)`. Перепроверять условия при подаче. После конца пары погасить её ID, не создавать повторный вход по очередному вызову.

| Сетка для `low=100, high=110` | Продажа | Зеркальная покупка |
|---|---|---|
| `fib_origin=low`, `f=0.6` | `100+0.6·10=106`, выше середины 105 | `110-0.6·10=104` |
| `fib_origin=high`, `f=0.6` | `110-0.6·10=104`, отказ при обязательном Premium | `100+0.6·10=106`, зеркальный отказ |
| Основная ориентация, `f=0.705` или `0.786` | `107.05` или `107.86` | `102.95` или `102.14` |

Значение `fib_origin` задаёт ориентацию для продажи. Для покупки отражать цену относительно середины R2. Сохранять фактическую сторону отсчёта. `hold_limit` не добавляет позицию при более глубоком ходе. `deeper_limit` выбирает заранее один из двух глубоких уровней. В `reclaim_close` после `t2` ждать при продаже `H[j]≥E_fib`, затем `C[t]<E_fib` при `j≤t≤j+reclaim_bars`. Требовать `(max H-d2)/(u2-d2)≤max_fib_depth` по полным барам после `t2` до решения и отсутствие закрытия выше R2. Для покупки заменить максимум на минимум, формулу на `(u2-min L)/(u2-d2)` и обратить знаки. Вход только после решения. Нельзя сменить вид заявки по увиденной глубине.

| `counter_entry` | Одно решение для пары |
|---|---|
| `fib_only` | Известная сетка по паре, проверка неиспользованности уровня до подачи лимита. |
| `ob_only` | Первый годный однонаправленный OB 1h внутри R2, сформированный с начала R2 и ещё не проверенный. Использовать `E(entry_fill_frac)`. Окно ожидания до `t2+ob_wait` включительно. |
| `ob_first` | Вначале OB. При его отсутствии ждать указанное окно. Если блока так и нет, только со следующего бара допустить сетку, не затронутую после `t2`. Недостаточный RR уже найденного блока не разрешает замену. |
| `best_known_rr` | Сравнить только годные на `t2` планы по чистому плановому RR, при равенстве выбрать OB. Если нет обоих, ждать только новый OB в том же окне. |

Для 4h брать младший 1h, для 1h брать 15m. Оба индекса `s,k` принадлежат младшему графику. Для свипа, известного лишь на закрытии старшего бара, `s` обозначает последний младший слот на этом закрытии. Тогда разрешить только тройку полностью после закрытия. Перекрытие допустимо лишь для свипа, определённого на самом младшем графике используемой пары. После свипа максимума `H[s]>F>C[s]` отмечать медвежий FVG, при зеркальном свипе `L[s]<F<C[s]` — бычий. При `after` требовать `k-2>s`, при `overlap` — `k-2≤s<k`, при `either` годится любой вариант. Везде `s<k≤s+post_sweep_window`. При новом экстремуме до подтверждения сбросить поиск до следующего валидного свипа. `off` пропускает проверку. `soft` сохраняет неизвестность до третьего бара или срока, затем истину либо ложь, не меняя решения задним числом. `hard` требует подтверждение до подачи и отменяет вход по дедлайну. При ожидании дополнительных условий не продлевать первоначальные окна.

### 3.7. Исполнение на 15m без информации из будущего

`T` — закрытие последнего подтверждения. Для сигнала в 12:00 по бару 11:00–12:00 первая допустимая свеча имеет открытие 12:00 и закрытие 12:15. Её максимум и минимум неизвестны в 12:00. Моделировать их только на закрытии 12:15. В реальном времени при запоздалом получении данных нельзя приписать себе уже прошедшее открытие. Хранить время доступности и задержку отдельно.

| Условие | Действие |
|---|---|
| `NEXT_OPEN` | В модели использовать только `O` первой следующей непрерывной 15m. Отсутствующее открытие не заменять более поздним. Решение до исполнения использует только референсную цену. |
| `LIMIT` | При постановке после округления требовать `P<C[k]` для покупки, `P>C[k]` для продажи. Только для ранее выставленной заявки с `T≤open_ts<T+order_ttl·15m`. При значении 4 последняя свеча открывается в 12:45. Покупка при `L≤P` по `min(O,P)`, продажа при `H≥P` по `max(O,P)`. Отличать исполнение на открытии от касания внутри свечи. На открытии за защитным уровнем ранее выставленный лимит учесть с немедленным защитным выходом и расходами. Отдельная метка гэпа. |
| Отмена | При смене версии, разрыве, окончании срока или уже достигнутой до активации цели не выставлять. Известная к открытию отмена старше нового бара. Если цель достигнута только в баре без исполнения, снять по его закрытию. |
| Защитный порядок | У открытой до бара позиции сначала исполнить уже достигнутую на открытии защиту или цель. Для остатка при неопределённом порядке внутри бара и для входа по `NEXT_OPEN` при одновременном SL и TP сначала SL. На баре исполнения лимита учитывать только SL, прибыль разрешена со следующей свечи. Одновременные цель и касание лимита помечать `AMBIGUOUS_TOUCH` и отдельно показать чувствительность. Не отбрасывать проигрыши по этому флагу. |
| Разрыв цены | Для открытой позиции при открытии хуже защиты выполнить по открытию, в иных случаях по цене SL. Для цели не зачислять дополнительную выгоду гэпа. Отсутствующая свеча является разрывом данных, а не цены. |
| Частичные выходы | Применять только выбранное заранее правило шага 4. После TP1 проверять остаток в том числе на том же баре с приоритетом защиты. |
| Конец данных | `UNFILLED` для истёкшей неисполненной заявки, `PENDING` до созревания, `CENSORED_END` для недостаточного горизонта. Никаких вымышленных закрытий по последней цене. |

Запрещены `median_immediate`, исполнение по средней цене уже завершённой свечи, ретроактивный лимит и подбор лучшего порядка обхода OHLC. Время внутри 15m неизвестно. Для расчёта расходов задавать воспроизводимое приближение — открытие бара исполнения и закрытие бара выхода, при гэпе открытия использовать само открытие. Отмечать приближение. Ожидающую заявку проверять по последнему известному состоянию до бара. Сигналы, найденные после его закрытия, выставлять только на следующий бар. При множестве кандидатов сначала выполнить арбитраж из шага 4.

**Приёмка шага 3.** Для LONG и SHORT сверены пороги на равенстве и на один тик по обе стороны, время подтверждения и время первой заявки. Воспроизведение на любом префиксе даёт тот же доступный журнал, что полный прогон до соответствующего T. Пропуск одного слота не создаёт зону сквозь разрыв и не прерывает прогрев принятого старшего контекста. Пересечение OB и FVG даёт два события. В примере сетки получены 106 и 104. Ни один вход не использует цены до своего разрешения.

<a id="step-4"></a>

## Шаг 4. Фильтры, план, приоритет и аудит

### 4.1. Матрица ScenarioFilterPipeline

Разделить существование сценария, качество плана и право на допуск. Жёсткая ошибка в одной ветви завершает только эту ветвь. Каждый включённый независимый фильтр получает тот же неизменяемый набор входов. Вычислить все доступные решения даже после первого отказа, затем выбрать первичную причину в порядке таблиц. При отсутствии предпосылок писать `SKIP` с причиной. Не размножать позиции из-за нескольких тегов.

| Кандидат | Жёсткие предпосылки | Что запрещено |
|---|---|---|
| ICT | `reversal`, исходная цепочка свип → смена структуры → FVG или OB → повторный тест по правилам действующего детектора. Все штатные проверки, включая действующие режимы стратегии, оценку, риск и блокировку повторов | Подделывать подтверждение, обходить отказ или заменять исходный план. Пустой контекст зон сам по себе не отменяет ICT. |
| Возврат | Непрерывный участок 4h, действующая роль до выхода, доказанный выход и возврат по 3.4, нет подтверждённой смены роли | Считать короткий недоход девиацией или входить на первом закрытии снаружи |
| Пробой и ретест | Закрытия за буфером, подтверждённая смена роли, отдельный допустимый повторный тест и отбой | Вход без теста, по первому пробою либо после отмены роли |
| Каскад по направлению | Активный DR, его направление, левая опора, положение цены и зафиксированный вариант из 3.6 | Торговать из `PENDING_STRETCH`, засчитывать старое подтверждение 1h |
| Каскад к середине | Пара и её сроки, сохранённый родитель, направление, сетка или блок, ненарушенная цель | Добирать позицию, продлевать ожидание или заменять цену после движения |
| Все самостоятельные планы | Целые данные, действующая версия, положительная геометрия, защита и базовый порог риска. Для реального сигнала дополнительно подтверждённый адаптер вероятности, портфель и атомарный допуск | Ослаблять риск флагом фильтра. Отсутствие оценки вероятности исключает реальный допуск. |

Ниже все фильтры выключены до регистрации отдельного опыта. `p_X(x)=(x-D_X)/(U_X-D_X)`. Для частичного старшего контекста сохранить флаг и проверить допустимость каждого использованного события по 3.1. При временно недоступной корзине не использовать ближайшую более старую как замену. Для положения брать закрытие последнего полностью известного теста 1h при наличии этого причинного теста, как в H-002. Для пути без теста 1h брать последнее закрытие 1h на момент решения и записать `price_basis=last_closed_h1`. Такие страты показывать отдельно. Основу и снимки DR фиксировать на момент соответствующей цены. Не использовать последующую котировку. Выход за действующие границы маркировать `OUTSIDE`, сохранять исходное число, не обрезать его до 0 или 1.

| Фильтр | Условие прохождения | Где применять и код отрицательного результата |
|---|---|---|
| `d1_zone_aligned` | Для покупки `0≤p_D1<0.5`, для продажи `0.5<p_D1≤1`. Ровно центр, выход за границы → ложь. Недоступный DR → неизвестно | Все ветви, каждая отдельно. `RZ_D1_MISALIGNED`. Положение и направление цикла — разные поля. Никакого обязательного фильтра направления 1d для ICT. |
| `h4_zone_depth` | Хранить исходную координату `p_H4` от низа. Для сравнения брать `p_H4` для LONG и `1-p_H4` для SHORT. Нужна величина от 0 до `RZ_H4_DEPTH_LIMIT` включительно | По отдельной регистрации в каждой ветви. `RZ_H4_DEPTH`. Не путать с глубиной заполнения конкретной зоны. |
| `volume_engulf_confirm` | `True` по свечному и объёмному правилу X-2, фиксировать выбранный режим | Все ветви, только по доступной свече. `RZ_X2_FAIL` |
| `anti_climax_filter` | Нет признака истощения либо выполнено разрешённое ожидание из 3.5. При включении задать `spike_policy` явно | Отдельный опыт, `RZ_CLIMAX` или `RZ_WAIT_CONFIRM`. Не смешивать с первым тестом X-2. |
| `reclaim` | У связанного с ICT уровня подтверждена девиация и возврат **до решения** с тем же направлением в текущем эпизоде | Только обогащение ICT. `RZ_NO_RECLAIM`. Для самостоятельного возврата это уже жёсткая предпосылка. |
| `min_rr_to_target` | `RR_net_plan≥min_rr` после округления, ограничения цели и частичных выходов | Все ветви. `RZ_RR_NET_LOW`. Независим от уже обязательного штатного порога к TP2. |
| `max_zone_retests` | `1≤test_no≤max_zone_retests` по данной версии роли | Только связанные с тестом кандидаты. `RZ_RETEST_LIMIT`. Для лимита до теста брать номер предстоящего теста. Роль после пробоя имеет собственный счётчик. |

При нескольких связанных зонах у одного ICT определить пригодные по направлению, времени и пересечению со штатным ценовым интервалом. Для условия возврата достаточно хотя бы одной доказанно связанной зоны. Для сочетания зонных условий требуется **одна и та же** подходящая зона. Нельзя брать возврат OB и низкий номер теста соседнего FVG. При полной истории и доказанном отсутствии требуемого события фиксировать ложь. При неразрешимой связи или неполной истории фиксировать `UNKNOWN`. Весь перечень и выбранный ID сохранить. При равенстве использовать лексикографический порядок ID.

| Состояние | Решение для проверяемой ветви | Влияние |
|---|---|---|
| `off` | `SKIP` в тесте, в выключенной системе отсутствует вызов | Отсутствует |
| Достоверное прохождение | `PASS` | Продолжить |
| `shadow` и отрицательный результат | `WOULD_BLOCK`, `would_block=True` | Сохранить контрфактический исход, не менять исходный допуск |
| Разрешённый `veto` и отрицательный результат | `BLOCK`, `blocks_live=True` | Прекратить только данный допуск после штатных проверок |
| Нет обязательного измерения | `UNKNOWN`, `RZ_NO_CONTEXT` или `RZ_DATA_GAP` | Для ICT пропустить новый запрет и поднять счётчик. Для новой ветви с обязательным условием запретить подачу. Отдельно показать покрытие. |
| Сбой, переполнение, недоступное хранилище или несовпадение профиля | `RZ_UNAVAILABLE` | Базовый путь продолжает работу. Новые допуски отключить. Выдать техническое предупреждение без торгового сигнала. |

<a id="plans"></a>

### 4.2. План и границы риска

Штатный ICT берёт точную копию окончательного плана. На `scheduler/scanner.py:697–753` возможна перестройка при текущей котировке. Раздельно сохранить исходную цену, фактическую котировку, время, успешность перестройки и источник итогового стопа. При отказе перестройки не приписывать исходной цене происхождение от котировки по одному лишь `entry_price_source`. Проверить соответствие `sl_source` итоговому плану. В первом контуре **не исправлять** штатное решение. Отдельный модельный расчёт по 15m помечать другим видом исполнения.

Для планов второго контура `B` — структурная опора, `s` — знак направления. `A4` — замороженный ATR 4h. `sl_raw` — **цена** с буфером. В формулу максимума входит расстояние, выраженное в единицах цены. Ниже `x` — экстремум всего эпизода, `a,b` — края зоны. Для одиночного уровня `a=b`. Если цены противоположной цели нет, входа нет.

| Взаимодействие | Вход и опора B для покупки | Вход и опора B для продажи | Противоположная цель до ограничения |
|---|---|---|---|
| `TOUCH_REJECT` | Следующее открытие после отбоя, `B=a` | Следующее открытие, `B=b` | Ближайшая известная цель по направлению |
| `DEEP_FILL` | Заранее выбранный лимит или следующее открытие после отбоя, `B=min(a,x)` для реакции | Зеркально, `B=max(b,x)` | То же. Для лимита до теста использовать только известный защитный край |
| `DEVIATION_RECLAIM` | Следующее открытие после закрытого возврата, `B=min(a,x)` | Следующее открытие, `B=max(b,x)` | Ближайшая встречная ликвидность или противоположный край активного DR |
| `BREAK_AND_RETEST` | Следующее открытие после отбоя новой поддержки, `B=min(a,x)` | После отбоя нового сопротивления, `B=max(b,x)` | Следующий подтверждённый уровень за пробитым объектом, исключая сам объект |
| `DR_V2/trend` | Лимит 4h с `B=D4`. Для 1h минимум свипа, при реакции также минимум теста. `parent_edge` задаёт `D4` | Лимит с `B=U4`. Для 1h максимум свипа и при реакции теста. `parent_edge` задаёт `U4` | `U4` для покупки, `D4` для продажи. Более близкую противоположную ликвидность проверять как отдельный заранее заданный профиль |
| `DR_V2/counter` | По сетке `B=d2`, по OB `B=a`. При обязательном свипе взять минимум с его экстремумом | По сетке `B=u2`, по OB `B=b`. При обязательном свипе взять максимум с его экстремумом | `M4`. Только для альтернативы `capped_lower_low` использовать `min(M4,u2+τ)` при покупке, `max(M4,d2-τ)` при продаже |

Первые две строки задают модели реакции внутри разрешённого сценария или исследовательский расчёт. Они не создают новых сценариев. Для `h1_zone` без свипа использовать родительскую границу. Если профиль требует локального свипа, его отсутствие исключает приказ. Известный встречный уровень — непогашенный подтверждённый максимум для покупки или минимум для продажи, существовавший к решению. Из кандидатов с `s·(target-E)>0` выбрать ближайший по расстоянию, затем по ID. Сохранить список отвергнутых целей. Не перепрыгивать препятствие ради прохождения RR.

```python
require(E > 0 and A4 > 0 and tick > 0)
sl_raw = B - s * cfg.sl_buf_atr * A4
d_raw = s * (E - sl_raw)
require(d_raw > 0)
floor_d = max(d_raw, cfg.range_atr_floor_pct * E, cfg.min_stop_atr * A4)
SL0 = round_away_from_entry(E - s * floor_d, tick, s)
d = s * (E - SL0)
require(SL0 > 0 and d >= floor_d and d >= cfg.micro_stop_pct * E)
require(d <= cfg.max_stop_atr * A4)
require(s * (target - E) > 0)
gain = s * (target - E)
if use_cap and effective_cap is not None:
    gain = min(gain, effective_cap * d)
TP2 = round_towards_entry(E + s * gain, tick, s)
require(s * (TP2 - E) > 0)
```

| Проверка | Требование |
|---|---|
| Единицы | `range_atr_floor_pct=0.01` означает 1% цены, `micro_stop_pct=0.006` означает 0.6%. Параметры `sl_distance_pct=100·d/E`, `atr_pct=100·A4/E` передаются в процентных пунктах. Риск на капитал и расстояние стопа не взаимозаменяемы. |
| Округление | Лимит покупки вниз до тика, продажи вверх. SL покупки вниз, продажи вверх. Цель покупки вниз, продажи вверх. Перепроверить половину DR, защиту и порядок цен после каждого пересчёта. |
| Конфликт | При `floor_d>3·A4` или выходе за предел после округления запретить вход `RZ_SL_CAP`. Стоп нельзя переносить внутрь опоры. Для итоговой дистанции меньше 0.6% код `RZ_MICRO_STOP`. Отмечать также микрорасстояние до применения пола. |
| Пример | `E=100`, `sl_raw=99.7`, `A4=0.8`, `τ=0.1` → `d_raw=0.3`, `d=1`, `SL0=99`, допустимый максимум 2.4. При `A4=0.30` максимум 0.90 меньше пола 1, отказ. |
| До и после исполнения | На сигнале считать предварительно от лимита или известной цены закрытия. Для решения на следующем открытии проверять доступную цену до отправки. В модели не отменять исполнение по уже открывшемуся рынку задним числом при ухудшении RR. У действующего лимита уже зафиксированы защита и цель. При фактическом отличии цены пересчитать расстояние, отношения, расходы и риск. Не расширять защиту и не удалять состоявшееся исполнение. При нарушении ограничений остановить новые заявки, учесть аварийный выход по первой доступной цене, пометить нарушение. |

`risk/sl_policy.py:37–42,80–141` содержит `evaluate_sl_bounds(sl_distance_pct, source, atr_pct, bounds)`. Пользоваться штатным решением внутри `risk/engine.py:183–238`. Реальные структурные источники включают `sweep_extreme`, `ob_boundary`, `swing_point`, `bos_level`, `structural`. Не присваивать их произвольному стопу. В исходном профиле `RISK_SL_BOUNDS_MODE=soft`, отдельные пороги 0.4%, 1.5% и множитель 1.5 ATR для неструктурного источника. Исключение `structural_max` касается только верхней процентной границы. Поэтому независимая обязательная проверка выше применяется ко всем новым планам до штатного решения. Глобальные настройки и `strategy/invalidation.py` не менять.

**Цели и доли.** Для `boundary` одна цель, для `capped` одна ограниченная цель, для `split` две, для `split_capped` две с ограничением конечной. Эффективный предел — меньший из положительных `max_rr_cap` и применимого штатного `MAX_TP_RR`. `None` и штатный ноль обозначают отсутствие соответствующего ограничения. В боевой ветви штатное ограничение всегда сохраняется. По умолчанию ориентир 6R. Для направленного DR первая цель `M4`, если она строго между входом и исходной дальней целью. Если ограниченная цель ближе середины или совпала с ней, закрыть весь объём на ней. В контртренде вся позиция закрывается на единственной целевой цене. Для прочих разделённых новых планов первую цель вычислять на штатной доле пути до TP2 по `strategy/signal_engine.py:25–36`. При недопустимом порядке после округления отказ. Для одной цели `tp1=None` и `partial_share=0` в адаптере риска, для двух `0<α=partial_frac<1`. В `TradeSpec` соблюдать отдельную проверку доли даже при пустой TP1.

В существующем ICT оставить `compute_tp1` и штатную долю, по умолчанию по 0.5. Фиксировать `exit_policy` в профиле. Основной профиль совместимости применяет после TP1 перенос остатка в цену входа. При конфликте BE и TP2 считать BE первым, в том числе сразу после частичного выхода. Это логика `execution/exits.py:241–281`. Вариант справочника 1-13 с сохранением SL после TP1 регистрировать отдельно, не объявлять совместимым с этим исполнителем до проверки. Процедура минутного исполнения не должна получать искусственные минутные свечи из 15m.

<a id="costs"></a>

### 4.3. Экономика и допуск к риску

В T0B проверять только структурную геометрию и чистые предикаты на заданных примерах. С T1 адаптер использует `risk/trade_economics.py` и `execution/costs.py`. Штатный API оперирует `float`. Передавать в него только конечные значения после явной конвертации. Результаты переносить через `D(str(value))`. Не приписывать внутренностям штатных функций точность Decimal. Оборотные расходы учитывать один раз для полной позиции. Финансирование фактической длительности известно только после выхода. В формулах ниже `E` и `d` положительны. При гэпе за заранее известный стоп, где правильная геометрия уже потеряна, сохранить фактические цены и расходы. Для учёта аварийного исхода оставить исходный риск приказа как знаменатель и пометить `RZ_GAP_THROUGH_SL`. Не делить на ноль.

```python
params = cost_params_from_config(cfg_bot, funding_model="continuous")
rr2 = s * (TP2 - E) / d
rr1 = None if TP1 is None else s * (TP1 - E) / d
# E, d, rr1, rr2, alpha — Decimal, rr1 может быть None
rate = D(str(params.round_trip_rate))
cost_r = rate * E / d
payout = rr2 if rr1 is None else alpha * rr1 + (D(1) - alpha) * rr2
cost_api = execution_cost_r(float(E), float(d), params.round_trip_rate)
pay_api = partial_payout_r(float(rr2), None if rr1 is None else float(rr1),
                           float(alpha))
require(close_to_reference(cost_r, D(str(cost_api))))
require(close_to_reference(payout, D(str(pay_api))))
RR_net_plan = (payout - cost_r) / (D(1) + cost_r)
require(payout > cost_r and rr2 >= effective_base_min_rr)
if calibrated_probability_available:
    ev = expected_net_r(float(p_tp), pay_api, cost_api)
    kelly = net_kelly_fraction(float(p_tp), pay_api, cost_api)
```

Для сверки `close_to_reference(x,y)` принять `abs(x-y)≤10⁻¹²·max(1,abs(x),abs(y))`. Любое различие решения на пороге требует разбора и блокирует новый допуск. Существующий отказ риска нельзя переопределять. `RR_net_plan` соответствует отношению взвешенной прибыли за вычетом расходов к полному убытку с расходами. Для направленных и контртрендовых вариантов DR строгий профиль справочника требует `RR_net_plan≥min_rr` ещё до факультативных фильтров. Не засчитывать тождественный фильтр как новый опыт. Для ICT оставить исходный порог и проверять прибавку отдельным фактором.

| Узел | Правило реализации |
|---|---|
| Исходный путь | Сохранить аргументы `estimate_p_tp(setup=..., context_score=..., htf_result=..., htf_penalty=..., mtf_aligned=...)`, штатную надбавку за двойной свип и точные аргументы `risk_engine.evaluate` в `scheduler/scanner.py:1104–1179`. Настройки `MIN_RR_THRESHOLD=1.5`, `RISK_REQUIRE_POSITIVE_NET_EV=false` сверить с целевым профилем. Не включать последнюю проверку этим проектом. При `RISK_COST_AWARE_SIZING=true` нулевой Kelly или доверие уже способны остановить допуск. |
| Новые сценарии | Оценка ICT использует поля реального сигнала, в том числе качество структуры и число компонентов. Не имитировать их. Для T1 и T2 допустимы единичный модельный риск и метка `UNSIZED`. Для T3 обязательны отдельная проверка калибровки без обучения на OOS и проверенное соответствие полей. `[VERIFY_IN_CODE: источник p_tp, confidence, mss_quality и правила размеров новых сценариев в целевой сборке]`. При отсутствии оставить только исследование. |
| Граница API | Преобразовать проверенные Decimal в конечные числа для существующего API. Передать в `risk_engine.evaluate` поля `portfolio, entry_price, sl, tp, atr_pct, p_tp, confidence, mss_quality, atr, sl_source` и именованные `direction, tp1, partial_share, costs`. `tp` есть TP2. Использовать свежий портфель и те же замороженные расходы. Отказ окончателен. Повторное масштабирование Kelly запрещено. |
| Издержки | `execution/costs.py:122–168,264–335`. Снимок для исследования через `cost_params_from_config`, для работающего процесса через `live_cost_params`. Сверить одинаковость параметров. `FUNDING_RATE_8H` уже доля. Записать биржу, вид рынка, модель, ставки и хеш. Не повторять вычет проскальзывания в цене и в расходах. |

```python
# Псевдокод адаптера полностью закрытой позиции
require(fill > 0 and actual_exits)
require(sum((x.original_share for x in actual_exits), D(0)) == D(1))
legs = [ExitLeg(exit_price=float(x.price), exit_at=x.utc,
                share=float(x.original_share)) for x in actual_exits]
require(abs(sum(x.share for x in legs) - 1.0) <= 1e-9)
pos = position_costs(params, direction="BUY" if s == 1 else "SELL",
                     entry_price=float(fill), entry_at=filled_at_utc, legs=legs)
risk_pct_price = D(100) * abs(fill - initial_sl) / fill
if gap_through_sl:
    risk_pct_price = original_order_risk_pct
require(risk_pct_price > 0)
netR = D(str(pos.net_pct)) / risk_pct_price
```

Каждая доля относится к исходному объёму. При TP1 и BE в журнале две ноги с разными длительностями при разных временах выхода. Результат после расходов не обязан быть нулём при возврате остатка в цену входа. Незакрытый остаток не передавать в расчёт закрытой позиции.

### 4.4. Конкуренция и дедупликация

1. До отбора оставить независимые счётчики `detected → eligible → planned → selected → submitted → filled → resolved` по типу зоны, графику, направлению, сценарию и глубине. Сохранять первого и всех последующих кандидатов. В частности, у 1h OB и 1h FVG отдельные знаменатели и причины потерь. Сумма наблюдений не является числом сделок.
2. Реальный приоритет у действующего допустимого ICT. В T3 дождаться результатов штатных обходов всех графиков данного инструмента на T. Не менять очередность между уже существующими сигналами. При открытой позиции, неразрешённой активной заявке или неопределённом результате сохранения не допускать новый вход. На таймауте отказаться только от новой ветви. Проверка в начале цикла не заменяет блокировку во время записи.
3. При одновременных новых противоположных направлениях отказаться от обоих с `RZ_SIDE_CONFLICT`. Среди однонаправленных допустимых новых кандидатов выбрать больший `RR_net_plan`, затем меньший `candidate_id`. Применять специальный приоритет OB только внутри варианта 2-7. Проигравшим поставить `RZ_LOST_PRIORITY`. Не пытаться заменить отклонённый реальным риском план вторым в этом же слоте. В первом опыте допускать один профиль за раз.
4. В реальном сканере сохранить `_filter_swept_levels` перед детектором. Для нового входа проверить сопоставимый причинный уровень тем же правилом `is_swept`, если он существует. В срезе `SWEPT_LEVEL_TTL_BARS=50`, допуск `0.15%`, ошибки отдельной проверки мягкие. Исследование использует собственное состояние. Тень никогда не ставит метки отработки. В реальной новой ветви отмечать только причинный уровень после успешной записи. Не передавать в `_mark_swept_levels` посторонние свипы одного направления.
5. Вызвать `dedup_block_window` с последним штатным сигналом из `db.get_last_signal(symbol, timeframe)`, его временем `sent_at or created_at` и направлением. Для самостоятельного сценария заранее закрепить структурный ТФ сигнала 4h, даже если триггер часовой. Не обходить проверку сменой ТФ. Результат функции и причину последующего отказа транзакции хранить раздельно.
6. `storage/database.py:689–813`, `save_signal_with_risk(*, risk_pct, **signal_values)` — единственный штатный путь записи состоявшегося сигнала. Он создаёт открытый исход и блокировку. Внутри защищённого допуска заново проверить портфель, лимиты по символу, направлению, дню, риску и периоду ожидания. `MAX_ACTIVE_SIGNALS_PER_SYMBOL` должен быть равен 1. Внешний мьютекс одного процесса недостаточен. Запрещено записывать ожидающую лимитную заявку как открытую позицию. Для реальных отложенных заявок требуется подтверждённая общая резервация символа до отправки и сверка после исполнения. Пока этого нет, лимиты остаются теневыми.

| Временная проверка | Правило из `strategy/signal_evaluator.py:35–69` |
|---|---|
| Штатная пауза | `window=max(base_minutes,int(tf_minutes·multiplier))`. При `SIGNAL_COOLDOWN_MINUTES=45` и `SIGNAL_COOLDOWN_TF_MULTIPLIER=2` получается 120 минут для 1h и 480 минут для 4h. |
| Повтор | Блокировка при `elapsed<window` для того же направления, `elapsed<window//2` для встречного. При точном равенстве эта функция пропускает. |
| Верхняя проверка и запись | Полная пауза по паре `(symbol,timeframe)` до расчёта и внутри записи может быть строже половинного окна. Ключ хранения — `cooldown:{symbol}:{timeframe}`. Лимит открытых позиций проверяется по символу сразу для всех графиков. Для 4h встречное направление через 240 минут ещё не гарантирует допуск. |

### 4.5. Подключение к сканеру и журналу

На T2 данные из точек шага 1 только копируются. Не ждать результата теневой очереди в штатной корутине. При переполнении сбросить новое задание, записать технический счётчик пропуска, восстановить по последовательности T во внешнем обработчике. Отдельные лимиты запросов и ресурсов. Не брать соединение боевой транзакции для теневых записей. На T3 единственное место для реального запрета ICT — после штатных проверок риска и дедупликации, перед вызовом `save_signal_with_risk` около строки 1289. Использовать только уже готовый, свежий снимок с тем же ключом и временем. Его отсутствие не задерживает ICT.

```python
# Логические места вставок, исходные операции между ними остаются на месте
if enabled_for_cycle:
    enqueue_once_per_symbol(symbol, T, generation)
# После очистки данных, распознавания и окончательной сборки плана
if tags_enabled and is_reversal:
    copy_to_audit_queue(frozen_base, as_of_utc=T)
# После последнего штатного отказа, только в T3
if live_veto_permitted and ready_for_this_key_and_T:
    if validated_block and generation_still_allowed():
        record_separate_veto_and_end_trace()
        return None
# Далее штатная транзакция. Отдельный путь новых сигналов ждёт её результата.
```

`GATE_ORDER` и `LIVE_GATES` не пополнять именами `RZ_*`. Запрещены фиктивные `trace.passed`, `trace.blocked` и `_funnel.log_gate`. На T3 для запрета записать отдельное терминальное решение, завершить штатную трассу по проверенному контракту без ложной отметки отправки. `[VERIFY_IN_CODE: терминальный статус трассы при отказе после dedup и до сохранения на целевой версии]`. Если корректный терминальный статус недоступен, допуск к T3 закрыт до отдельного решения B-016 с тестом таксономии. Версию `_CONFIG_VERSION` увеличивать при смене семантики, включая переход от наблюдения к запрету. Поле `zone_kind` в существующей трассе не перетирать. Привязка к `trace_id` необязательна и допустима только при реально сохранённой записи.

**Новые таблицы изолированного журнала.** Реализовать в `storage/range_zone_audit.py` и отдельной миграции. Схема ниже логическая. Типы идентификаторов и перечислений — строки, номера и версии — целые, время — UTC, деньги и доли — точные десятичные строки, признаки — булевы с явно допустимым `null`. Обязательны версионность схемы и индекс по незавершённым исходам и времени следующей обработки.

| Набор | Уникальный ключ | Содержание |
|---|---|---|
| `rz_events` | `(config_hash, event_id)` | `Stamp`, обе версии роли, исходный тип, состояние до и после, цена, глубина, бакет, номер попытки, все пересечённые уровни, ID и версия DR |
| `rz_candidates` | `candidate_id` | `ScenarioCandidate`, `_CONFIG_VERSION`, вариант, базовая ссылка, снимок контекста, `base_eligible`, решение арбитража, `recorded_at_utc`, необязательная ссылка на трассу |
| `rz_decisions` | `(candidate_id, stage, filter_id, _CONFIG_VERSION)` | `FilterDecision`, `reason_code`, версия активных флагов, название опыта, пригодность, значение и порог |
| `rz_plans` | `(candidate_id, execution_model, plan_version)` | `plan_ref`, неизменяемый `Plan`, `synthetic_plan=1`, `as_of_utc`, происхождение цены, причинный уровень, направление, срок, снимок расходов, привязка базового плана |
| `rz_outcomes` | `(plan_ref, model_version)` | Статус заявки, время исполнения, начальный риск, частичные выходы, расходы, `netR` только у полностью закрытых, последняя обработанная свеча, срок, причина цензурирования |
| `rz_watermarks` | `(stream_id, symbol, tf, config_hash)` | Последнее обработанное закрытие и версия сегмента. Для событий выходов отдельный уникальный ключ `(plan_ref,bar_open_utc,leg_no)`. |

В каждой записи после получения таблицы свечей, включая отказы и результаты проигрывания, передавать `as_of_utc` явно. Для результата это граница реально прочитанных данных, время исходного решения сохраняется отдельно. Ключ дедупликации причины включает инструмент, график, направление, сценарий, вариант, причинное закрытие, время первого наблюдения, упорядоченные ID и версии источников, хеш профиля и версию логики. Текущее время повторного опроса и изменяющееся `as_of_utc` в ключ не входят. Повтор с теми же данными не создаёт второй записи. При конфликте содержимого по ключу остановить обработку данной версии и сообщить о расхождении.

| Группа | Минимум метаданных либо причин |
|---|---|
| Контекст `metadata.rz` | `scenario_id, variant_id, range_state, range_id, range_version, anchor_ref_ts, zone_kind, origin_kind, zone_id, role_version, fill_pct, fill_bucket, interaction_type, test_no, d1_zone_aligned, h4_zone_depth, price_basis` |
| Свеча и время | `vol_vs_prev, vol_vs_sma, volume_kind, body_engulf, body_ratio, climax, volume_engulf_confirm, created_idx, observed_idx, observed_at_utc, as_of_utc, segment_id, source_hash, partial_htf_bucket, htf_quality, htf_present_15m, htf_expected_15m, htf_missing_run_15m, tick_source, volume_unit` |
| Структурный отказ | `RZ_NO_ANCHOR, RZ_WAIT_PARENT, RZ_WRONG_HALF, RZ_NO_RECLAIM, RZ_BREAK_PENDING, RZ_RETEST_TOO_DEEP, RZ_TARGET_ALREADY_HIT, RZ_EXPIRED` |
| План и конкуренция | `RZ_NO_TARGET, RZ_GEOMETRY, RZ_SL_CAP, RZ_RR_NET_LOW, RZ_ALREADY_SWEPT, RZ_COOLDOWN, RZ_SYMBOL_BUSY, RZ_BASE_PRIORITY, RZ_RISK_DENIED` |
| Итог | `RZ_PASS, RZ_OFF, RZ_UNAVAILABLE, RZ_NO_FILL, RZ_TTL, RZ_DATA_GAP`. Код причины отделён от `PASS, WOULD_BLOCK, BLOCK, UNKNOWN, SKIP` и статуса исхода. |

Хранить качество 1d и 1w раздельно по версии источника, даже если итоговый признак `partial_htf_bucket` один. При `MISSING` или `RESET` записывать причину и число доступных слотов без фиктивного бара. Для исходов сохранять качество контекста на момент решения отдельно от качества данных исполнения.

**Разрешитель.** Записи без корректного плана до построения сделки имеют вид наблюдения без выдуманных цен. После построения плана все теневые решения, включая потенциально отклонённые, ссылаются на один гипотетический план с `synthetic_plan=1` на модель исполнения. До завершения штатной оценки помечать `base_eligible` неизвестным. Считать эффект фильтра только на прошедшей штатные проверки группе. В журнале сохранять и остальные наблюдения.

Весь цикл расчёта тени ведётся без доступа к реальным приказам. В `scheduler/audit_resolver.py` читать только отдельные гипотетические планы. Для каждого обрабатывать фактические закрытые 15m после разрешения по 3.7. Первая из границ — истечение заявки, событие исполнения либо конец горизонта. После исполнения срок заявки больше не действует. Горизонт измерения — семь суток от разрешения плана, последний допустимый бар закрывается на границе. Проверить сначала его события, затем отметить оставшийся открытый исход `CENSORED_TTL`. Не считать его нулевым. При отсутствии данных не маскировать разрыв истечением времени. Сохранять ноги и отметку обработки одной транзакцией. Перезапуск после прерывания даёт тот же итог. Сверка с минутными событиями проводится отдельно. Штатные `OPEN`, уведомления, портфель, паузы, отметки свипов и `scheduler/outcome_tracker.py` в тени недоступны.

**Приёмка шага 4.** На зафиксированных входах, среде, часах и порядке задач сравнить исходный SHA с изменённой сборкой при всех флагах `off`. Байтово совпадают сериализованные сигналы, планы, риск, базовые записи, последовательность и полезная нагрузка вызовов, трассы, блокировки и уведомления. Нет новых запросов данных, таблиц, задач и фоновых записей при выключенном старте. Повторить в тени, разрешив только отдельный журнал и очередь. Смоделировать сбой, устаревший снимок, дубль, перезапуск обработчика и конкурентную гонку двух ТФ. Допустимо не более одного открытого сигнала на символ. Нельзя подтверждать идентичность исключением различающихся полей из сравнения.

<a id="step-5"></a>

## Шаг 5. Поэтапная валидация

`GO` разрешает переход только на один следующий этап и только для зафиксированного варианта. `REJECT` закрывает его. Если нет исходных данных, согласования или проверяемого контракта, записать `BLOCKED` с причиной и запретить переход. Это не статистический результат. Все числа ниже, кроме отдельно обозначенных исторических результатов и порогов из поручения, являются предлагаемыми критериями приёмки. Зафиксировать их до просмотра результатов.

### 5.1. Что уже отклонено

Основание — `docs/hypotheses.md:541–606,858–932` и `reports/dealing_range/H-002_mode_b_1d.md` в указанном срезе. Цифры приведены по журналу проекта. Повторный расчёт для составления этого документа не выполнялся.

| Опыт | Зафиксированный результат | Ограничение |
|---|---|---|
| H-001 | Положительное значение +0.247R получено при невоспроизводимом исполнении | Не использовать как базу сравнения |
| H-001b | Слепой лимит 4h, 7 426 наблюдений. Средний netR −0.064, FADE −0.053 | `REJECT`. Без повторной подачи под новым именем |
| H-001c | Рыночный вариант после касания 4h, 7 106 наблюдений. Средний netR −0.075, FADE −0.051 | `REJECT` |
| H-002 | 35 пар, шесть ячеек 4h → 1h. Диапазоны среднего netR от −0.094 до −0.047 для `compat_4h` и от −0.090 до −0.053 для `compat_1h` | `REJECT` по обоим профилям. Ячейки пересекаются, их объёмы нельзя суммировать как независимую выборку |

Направление цикла 1d ухудшало результат. Положение в дневном DR дало исследовательское различие. У отдельных лимитных подгрупп с `d1_zone_aligned=True` наблюдалось +0.036R при `n=953` и обычной t-статистике около 0.50, у противоположной группы от −0.139 до −0.117R. Это основание для H-003 без утверждения о значимости. В старом измерителе отсутствие 1d могло попадать в `False`. Для сверки выводить старую двоичную метку отдельно от новой трёхзначной.

В H-002 выбор `1H_OB` дал ноль сделок из-за приоритета FVG. Проверить `scripts/measure_dealing_range_h002.py:501–529,735–791`. На синтетическом пересечении обязаны сохраниться оба события. Если на реальном наборе одна ветвь осталась пустой, показать число объектов, событий, планов, отказов и конфликтов для каждой. Запрещено обеспечивать ненулевое число сделок принудительной сменой приоритета.

### 5.2. Этап 0 · два последовательных задания

**T0A. Контракты и автоматы.** Проверить разделы 2 и 3.1–3.5 без внешних данных, формирования торговых планов и графиков. Успех T0A допускает только T0B. Для T0B дополнительно проверить пункт «Каскад» в части генераторов и цен входа.

На обоих заданиях этапа 0 никаких расчётов `netR`, доходности, подбора порогов или ранжирования по результату. На синтетических данных обрабатывать каждый переход в обе стороны. Для чисел проверять равенство и отклонение на один тик. Для сроков проверять последний допустимый и первый недопустимый бары.

| Набор | Обязательные тесты |
|---|---|
| Время и причинность | Удалить среднюю 15m, целую 1h, последнюю свечу корзины и последнюю завершённую корзину. Незавершённая неделя, граница понедельника, неравные дубликаты, прогрев после разрыва. Проверить, что окна не склеились. |
| Нулевое заглядывание вперёд | Для каждого T сравнить независимый запуск на префиксе с сохранёнными событиями полного прохода до T. Добавить будущую свечу с экстремальной ценой и объёмом. Старые версии, признаки и решения должны остаться байтово прежними. Проверить повторную доставку и восстановление из состояния. |
| Старшие корзины | `96/96` и `672/672` полные. `92/96` и `639/672` частичные. `91/96` и `638/672` без длинной серии недоступны, ATR не обновляется. Проверить отсутствие первой и последней свечи, одновременное закрытие дня и недели и отсутствие публикации на одну минуту раньше. |
| Серии пропусков | 15 подряд не обнуляют дневной прогрев, 16 обнуляют его один раз. При прочих полных слотах неделя из 656 свечей годна. 95 подряд не обнуляют недельный прогрев, 96 обнуляют. 16 разрозненных одиночных пропусков не равны непрерывным четырём часам. 4 до полуночи и 12 после дают один дневной сброс на 16-м слоте, прежнюю корзину `92/96` не переписывать. Повторить через понедельник. |
| Диапазон | Фракталы 1–1 и 2–2, равные экстремумы, замороженная цель, три теста перед BOS, обе стороны левого контакта, запасная опора, растяжение, двойная тень, смена версии и центра, слом 4h при живом 1d, отказ при потере родителя. |
| X-1 | Все строки таблиц 3.4. Проверить глубины 0, 1%, 25%, 50%, 100% и сверх 100%, одиночный уровень, гэп без касания, сброс серии пробоя, последний возврат, смену роли и истечение. Обратный тест на краю, в зоне и за ней. Для 12 сочетаний глубины и допуска проверить шесть допустимых и шесть недопустимых профилей. Для допустимых перебрать тики, проверить непрерывность в обе стороны, время повторного взвода и необратимость отмены роли. |
| X-2 | Четыре геометрии, обе полярности, доджи, нулевой диапазон, равенство объёма порогу, среднее без текущей свечи, пропуски, смена источника, короткая история, длинная тень, всплеск с малым телом, `wait_one` и отсутствие ретроактивности. |
| Каскад | Две независимые структуры и обновление одного ID, просрочка пары, уже достигнутая середина, сетка 106/104, дополнительная глубина, малый FVG, варианты ожидания OB и конфликты на одном баре. |

<a id="inputs"></a>

**T0B. Подготовка данных.** `scripts/rz_inputs.py` создаёт собственные входные JSON из локального кэша. Для первого запуска не нужны заранее существующие `visual.json`, `rz_t0.json` или `universe35.json`. Кэш открывать только для чтения. Запретить сетевое обновление и автоматическое восстановление исходной истории. Зафиксировать список обнаруженных проблем с точным путём и кодом причины.

1. Найти `*_15m.parquet` в явно переданном каталоге. Для каждого требуется исходный файл описания с именем `<имя>.parquet.manifest.json`. В `backtest/cache_ohlcv.py:599–657,946–1028` набор содержит время и OHLCV. Метаданные содержат сведения об источнике, периоде и проверке. Шаг цены и смысл объёма стандартной схемой не гарантированы.
2. Разобрать `schema_version=1`, `exchange`, `market_type`, полный `symbol`, `timeframe="15m"`, `price_kind="last"`, `source`, `as_of_utc`, `range.start`, `range.end`, `range.bars`, `gaps`, `validation`, `file.name`, `file.sha256` и `file.bytes`. Границы `range` — время открытия. Проверить размер, SHA-256, свечи и происхождение. Пустой хеш, несогласованность биржи, неверный контракт или дубликаты инструментов не допускаются в подтверждённую выборку. Не принимать переименованный файл за доказательство источника.
3. Выполнить `verify_unified_file(path, expected_exchange=..., expected_market=..., expected_symbol=..., expected_timeframe="15m", strict=True, max_tail_age=None)` из `backtest/cache_ohlcv.py:691–724`. Для заданного исследовательского окна дополнительно передать `requested_from` и `requested_to` по контракту проверяющей функции. Начало и конец закрытий проверить также непосредственно по слотам. Для неизменяемых исторических данных отключение проверки возраста не отменяет проверки границ. При живом поступлении данных контролировать задержку отдельно.
4. `load_unified(symbol, market_type, "15m", verify=True)` не принимает произвольный `cache_dir`. Использовать его только при совпадении канонического пути `unified_cache_path` с проверенным файлом. Для иного каталога прочитать этот же проверенный путь через `pandas.read_parquet(path)` с той же схемой, UTC, проверкой времён до сортировки и повторной сверкой контрольной суммы. Не переключаться молча на стандартный каталог.
5. Упорядочить идентичности `(exchange, market_type, symbol, timeframe)`. Привязать к известному набору эксперимента H-002. Сокращения BTC, ETH и SOL разрешать только при однозначном соответствии согласованному рынку и контракту. Если источников несколько, передать выбор явно через манифест набора. Запрещено молча брать первые 35, произвольный контракт или иной временной период.

| Выход построителя | Обязательная структура |
|---|---|
| `inputs/visual.json` | `schema_version, status, symbols, datasets, window, warmup, selection_rule, issues`. Для каждого из BTC, ETH и SOL полный ключ инструмента, относительный путь к верифицированному файлу и его описанию, их SHA-256, границы, источник, шаг, объём и сведения о разрывах. Окна графиков выбирает инспектор по правилу ниже. |
| `inputs/rz_t0.json` | `schema_version, algorithm_version, defaults, instruments, profile_hash, issues`. Фиксированные параметры таблицы 2.2 и индивидуальные значения `tick_size, tick_source, tick_effective_from, estimated, volume_kind, volume_unit, provenance_ref`. У каждого инструмента свой разрешённый `RangeZoneConfig`. Конфигурационный хеш вычислить без поля собственного хеша. |
| `inputs/universe35.json` | `schema_version, status, datasets, expected_symbols, exchange, market_type, window, warmup, profile_hash, issues`. По каждой паре полный ключ, пути и хеши как в визуальном наборе. Вычислять `READY` только при точном совпадении с зафиксированными 35 инструментами и периодом, подтверждённой спецификации цен и данных. Хранить статус доступности H-004 отдельно. |

Имена полей выходов — новые контракты. В `window` и `warmup` хранить `start_utc` включительно и `end_utc` исключительно по открытию 15m. Дополнительные параметры `--universe-spec` и `--instrument-spec` указывают при необходимости на уже имеющиеся у владельца локальные описания состава и свойств инструментов. Первое задаёт ожидаемые биржу, рынок, полные символы и границы, второе — метаданные по идентичности инструмента, источнику и периодам действия. Ни один из этих файлов нельзя создавать из предположений. Если согласованный состав восстановим из проверенного исторического отчёта, сохранить ссылку и его хеш. При недостатке данных сформировать диагностические документы со статусом `BLOCKED` и перечнем отсутствующих полей. Для `rz_t0.json` хранить этот статус по каждому инструменту. Не вызывать рабочий конструктор с фиктивным тиком. Полнота визуального набора и набора 35 проверяется раздельно. В T0B отсутствие 32 других пар не блокирует сами три графические серии.

Хешировать входные данные и описание набора раздельно. В `rz_t0.json` признак `READY` для данной серии означает пригодность к визуальному разбору. Для оценочного тика обязателен признак `estimated=true` с отдельным запретом переноса в T1. Относительные пути разрешать от указанного корня входов, выходные JSON писать атомарно с сортировкой ключей и без меняющегося системного времени в значимой части. При идентичном вводе результат побайтово воспроизводим. При конфликте с уже сохранённым другим набором требовать новый каталог вывода. Вызов без `--require-ready` формирует диагностические результаты. С `--require-ready universe35` завершать команду ненулевым кодом при отсутствии допуска исследовательского набора.

**Шаг цены и объём.**

| Источник | Действие адаптера |
|---|---|
| Подтверждённая спецификация | Брать положительный `tick_size` на дату бара из версионированных локальных метаданных биржи или проверенного кэша. Проверить инструмент, рынок, источник, интервалы действия и кратность наблюдаемых цен. Примеры полей приведены в [ценовых фильтрах Binance Spot](https://developers.binance.com/en/docs/products/spot/filters) и [описании инструмента Bybit](https://bybit-exchange.github.io/docs/v5/market/instrument). Не считать количество знаков или размер лота шагом цены. При смене шага начать новый профиль с указанной границы, не пересчитывать прошлые решения. |
| Шаг неизвестен | Для диагностики T0B разрешена оценка только на заранее выделенном прогреве **до начала измерений**. Взять минимум положительных разностей соседних уникальных отсортированных цен OHLC в Decimal. Проверить согласованность цен с сеткой. Сохранить `tick_source="warmup_min_delta"`, `estimated=true`, период и хеш префикса. На плоском ряду или при несовместимой сетке — `RZ_TICK_UNKNOWN`. |
| Ограничения оценки | Наблюдаемый шаг 0.10 совместим и с биржевым шагом 0.05. Поэтому оценка не подтверждает тик для T1–T3. Не брать минимум по всей истории, он использовал бы будущие цены. При позднем нарушении кратности приостановить профиль на этом слоте. Не изменять прошлое. |
| Подтверждённый торговый объём | Если источник подтвердил обычные торговые свечи Binance или Bybit по фактическим сделкам, сопоставление столбца `volume` и единицы для данного рынка, автоматически установить `volume_kind="trades"`. Это объём торгов, а не количество сделок. В [свечах Binance](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market) эти поля различаются, у [Bybit](https://bybit-exchange.github.io/docs/v5/market/kline) единица зависит от контракта. Для других бирж нужен такой же доказанный источник. |
| Неопределённое происхождение | `config/settings.py:47–59` задаёт исходное значение `bingx`. `cache_ohlcv.py` пишет имя биржи по настройке при записи. Одно имя не доказывает семантику ряда. Сохранять `unavailable`, если нет подтверждения. `ticks` — только для доказанного тикового ряда. Не подменять объём числом сделок, оборотом в другой валюте или нулями. При смене единицы заново прогреть окно X-2. |

Для H-004 до запуска измерений вывести доли известных, неизвестных и нулевых объёмов по каждому инструменту. Если требуемый тип объёма не подтверждён на заявленном наборе, H-004 получает `BLOCKED` с причиной, в семействе остаётся `p=1`. Нельзя объявить отсутствие измерений нулевым эффектом или убрать неудобные пары задним числом. Объёмные варианты не блокируют автономные проверки цены.

**Измерение производительности в T0B.** На одном фиксированном инструменте с доступной историей сверить эталонную Decimal-ветвь и, если реализована, ветвь `float64`. До замера зафиксировать SHA, версии, процессор, объём данных, интервалы, прогрев и профиль. После одного прогрева провести три одинаковых прохода. Отдельно измерить чтение, вычисление событий и пиковую память. Привести медиану времени и свечи в секунду в `benchmark.json`. Сравнить ID, порядок, доступность, статусы, признаки, глубины на границах, решения и округлённые цены. При различии оставить эталон. Не утверждать ускорение без замера. Не пересканировать всю историю на каждом T. Ограничить окна сроками и хранить обновляемые состояния. Доходность не вычислять.

**Визуальная проверка T0B.** `scripts/inspect_range_zones.py` принимает локальный манифест, список интервалов, профиль и каталог вывода. Сформировать **15 графиков**, по пять для BTC, ETH и SOL. Для каждого показать обычный DR, растяжение или слом, совпадающие зоны, девиацию с возвратом и пробой с обратным тестом. Выбор детерминированный — первая подходящая неповторяющаяся последовательность после прогрева по каждому виду. При нехватке отметить это в протоколе, добавить явно подписанные синтетические проверки отдельно. Не выдавать их за реальную разметку.

На каждом графике должны быть свечи, объём, масштаб UTC, направления, `anchor_ref_ts` и отдельное время доступности, границы и центр со сменой версии, исходные OB и FVG, проценты заполнения, состояние теста, отметки X-2, начало разрешённого входа, пропуски, частичность старшего интервала и отметку оценочного шага, если он использован. Различать происхождение и момент видимости линии. Вывести PNG, сопутствующий JSON с ID событий, `index.html` и лист приёмки с полями «файл», «ожидалось», «видно», «расхождение», «проверил», «дата», «решение».

**GO этапа 0** после приёмки T0A и T0B, зелёных тестов, отсутствия изменений защищённых путей и принятия человеком всех 15 графиков. При оценочном тике повторить приёмку затронутых примеров после подтверждения спецификации до T1. **REJECT** при нарушении причинности, пропущенном переходе, ложном контакте или неустранённом несоответствии. Не начинать измерение эффекта без протокола проверки.

### 5.3. Этап 1 · автономное воспроизведение на 35 парах

**Вход.** В опубликованном дереве нет подтверждённого полного набора из 35 файлов `ohlcv_cache/*_15m.parquet`. Сверить с локальным оригиналом владельца. Взять исходную биржу, рынок, пары, начало, конец, прогрев, календарь и манифесты. Не подменять символы и не скачивать автоматически новые периоды. Зафиксировать контрольные суммы каждого файла, включая исходные правила округления и издержек. Весь анализ без записи в источник, без подключения к торговой БД, сети, чатам и брокеру.

До T1 выполнить строгий режим построителя из [раздела 5.2](#inputs), повторить проверку хешей и полноты окна после фиксации набора. Документированные пропуски могут пройти проверку штатного манифеста. Для них применить раздельные правила [раздела 3.1](#time). Независимо показать объём неполного макроконтекста и недоступных наблюдений. Представить чувствительность к полному исключению зависимых от частичных корзин решений на фиксированной выборке. Это диагностический разрез, не дополнительный способ выбрать победителя. Нельзя сравнивать ветви на разных наборах.

**Сначала контроль.** Воспроизвести штатный `Pattern Engine` для `reversal` с тем же входом, предфильтрами, оценкой, риском, очередностью, запретом повторов и состоянием портфеля. Зафиксировать вызовы и сопоставить с эталонными записями на замороженных входах. `backtest/engine.py:867–892,912–921` содержит упрощения контекста. Не считать любой его вывод точной копией сканера. Там, где нет сохранённых котировок, использовать одинаковое определённое в 3.7 исполнение обеих сторон опыта и подписать результат «модель 15m». При отсутствии сопоставимой контрольной ветви не заявлять эффект для действующего процесса.

**Предварительная регистрация.** Сверить свободные номера в `docs/hypotheses.md`. При конфликте назначить новые до запуска и сохранить соответствие. Общие для опытов правила исполнения, комиссии, календарь, ограничения риска и расчёт исходов неизменны. Единственная разница в сравниваемых профилях отражается в машинном сравнении конфигурации. Все настроечные варианты из шага 2 не являются списком прогонов.

| ID | Проверяемое отличие | Единица сравнения |
|---|---|---|
| Контроль B | Неизменённый ICT на закрытиях, модель исполнения зафиксирована | Все пригодные базовые возможности и портфельная последовательность |
| H-003 | B плюс только `d1_zone_aligned` | Сравнение B с дневным положением. Направление 1d не добавлять |
| H-004 | B плюс только `volume_engulf_confirm` | Один заранее выбранный профиль X-2 с известным типом объёма, без отсечения кульминации |
| H-005 | B плюс только доказанный `DEVIATION_RECLAIM` у причинного уровня | Фильтрация существующих кандидатов, без новых сделок |
| H-006 | Самостоятельный `SCENARIO_DEVIATION_RECLAIM` | Отдельный ряд возможностей с возвратом, без фильтров H-003–005 |
| H-007 | Самостоятельный `SCENARIO_BREAK_AND_RETEST` | Подтверждённая смена роли и следующий тест. Основной профиль `retest_fill_max=1`, `retest_tol_atr=0.10`. Проверку узкой глубины проводить только при нулевом допуске. Не менять одновременно два параметра в однофакторном опыте |
| H-008 | `SCENARIO_DR_V2_CASCADE/trend` | Новый выбор якоря, растяжение и эскалация как единая спецификация сценария. Вывод относится только к полному сценарию. Показать отличия событий от H-002, при полном совпадении остановить дублирующий опыт |
| H-009 | `SCENARIO_DR_V2_CASCADE/counter` | Пара 1h, основной отсчёт 0.6 от низа для продажи, цель 0.5 родителя, зеркальная покупка |

Дальнейшие опыты с глубиной 4h, геометрией OB, числом тестов, кульминацией, порогом RR или одним полем `ABLATION_CANDIDATE` регистрировать отдельно. Любая комбинация требует отдельного обоснования и независимого контроля. Нельзя объединять прошедшие поодиночке фильтры без проверки. Не выбирать лучший порог, направление, символ, участок времени или вид выхода по OOS.

**Порядок измерения.**

1. Восстановить свечи, события, заявки и исходы в прямом времени. Для сравнений хранить две проекции — неизменный поток базовых возможностей с парой решений и полностью повторно воспроизведённый портфель с собственной паузой. Для самостоятельных сценариев дополнительно показать, что останется после приоритета ICT. При конфликте планов не считать несколько копий одной позиции.
2. До просмотра результатов упорядочить времена базовых возможностей по UTC. Зафиксировать общую календарную границу около 60-го процентиля по числу базовых входов, не разделяя одинаковые метки времени. Если для автономного сценария нет сопоставимой базы, закрепить границу по его собственному заранее определённому списку входов до расчёта результата. Время входа строго до границы относится к IS, с границы — к OOS. Показать фактические доли. Исключить из IS метки, исход которых пересекает границу, и исключить перенос активных приказов между выборками. На OOS прогрев идёт только из прошлого. Повторная настройка после OOS требует нового периода.
3. Для основного сравнения с тенью использовать единый горизонт семь суток от решения, обработку цензурирования из 4.5 и запас данных для завершения последних наблюдений. Отдельно представить результат без такого ограничения, если воспроизводится исторический режим. Пропуски, отсутствие исполнения, открытый остаток и истечение без исхода публиковать отдельно. Не отбирать сделки по знаку результата.
4. `FADE` строить при той же фактической цене и времени исполнения с противоположной стороной. Поменять местами исходные SL и TP2. Собственный риск равен расстоянию до прежней конечной цели. Расходы, время и защитный приоритет пересчитать. Для контроля по образцу H-002 использовать единственную цель и показать сопоставимый прямой ряд с одной целью. Если в основном опыте есть TP1, дополнительно зеркалить её относительную долю пути и долю позиции, применять тот же порядок переноса защиты. Основной парный контроль соответствует фактическому профилю. Сравнивать только согласованные входы. Отдельно раскрыть несовпадающие исходы.
5. Разложить результаты по инструментам, неделям, графикам, источникам, глубинам, направлениям, сегментам данных и отказам. Показывать число возможностей и исполнений, среднее и сумму netR, расходы, размеры стопов, долю стопов на входной свече, цензурирование и максимальную просадку. Прямые результаты оценивать по сделкам, кластерную проверку — по неделям.

| Метрика | Алгоритм и обязательная граница |
|---|---|
| `n` | Уникальные полностью разрешённые исполнения проверяемого варианта после разделения и исключения пересечений. `n≥300` суммарно. В IS и OOS по отдельности указать количество. |
| Среднее | `mean(netR_IS)>0` и `mean(netR_OOS)>0`. На OOS нельзя менять условия. |
| Недельная проверка | Сгруппировать по ISO-году и неделе фактического входа в UTC по всем парам. `m_w=mean(netR в неделе w)` для непустых недель. `t_weekly_mean=mean(m_w)/(stdev(m_w,ddof=1)/sqrt(W))≥1.5`. При `W<2` или нулевой дисперсии результат не определён и допуска нет. |
| Зеркало | `mean(netR_FADE)≤0` на проверяемом сопоставимом ряду. Также показать численность, долю пар и недельную статистику. Пустая зеркальная выборка не проходит. |
| `ex-top-3` | Удалить три инструмента с наибольшей **суммой** netR во всём основном прогоне, при равенстве по имени. `mean(netR остальных сделок)>0`. Пустой остаток не проходит. Показать имена и недельную оценку без них. |
| Добавочный эффект фильтра | В парном ряду на неизменных возможностях `Δ_i=netR_i(filtered)-netR_i(base)`. При обоснованно пропущенной фильтром сделке вклад фильтрованной ветви равен 0. Не приравнивать к пропуску неизвестный исход. Требовать положительную среднюю разницу на OOS и положительное изменение общей суммы в отдельном портфельном воспроизведении OOS. |
| Множественные сравнения | До запуска зафиксировать семейство H-003–009 и все дополнительные первичные проверки. Предлагаемый уровень ошибки семейства 0.05, односторонние гипотезы о положительном эффекте, поправка Холма. Для фильтров проверять также недельные парные разности. |

```python
# Статистический псевдокод. Решения по полным значениям до округления.
weekly = group_by_iso_entry_week_utc(closed_trades)
x = [mean(row.netR for row in week) for week in weekly if week]
W = len(x)
require(W >= 2 and sample_stdev(x) > 0)
t_weekly_mean = mean(x) * sqrt(W) / sample_stdev(x)
p_raw = scipy.stats.t.sf(t_weekly_mean, df=W - 1)
# Вектор в порядке предварительной регистрации, включая неудачные проверки
reject_null, p_adj, _, _ = multipletests(all_p, alpha=0.05, method="holm")
```

Для семи опытов и трёх дополнительных проверок приращения фильтров исходная семья содержит десять первичных проверок. Неизмеримую зарегистрированную проверку оставить в семье с консервативным `p=1` и технической причиной. Для фильтра нужны обе отклонённые нулевые гипотезы. Методики расчёта доступны в документации [распределения Стьюдента в SciPy](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.t.html) и [поправки Холма в statsmodels](https://www.statsmodels.org/stable/generated/statsmodels.stats.multitest.multipletests.html). Проверка по неделям является приближением. Показать автокорреляцию недель и чувствительность к соседним неделям. При неустойчивом знаке или сильной зависимости не трактовать порог t как доказательство устойчивости.

**GO** только при одновременном выполнении всех применимых строк, прохождении поправки и отсутствии нарушений данных, паритета и исполнения. Для каждого отклонённого варианта записать **REJECT** со списком проваленных условий. Любой исход обязателен в `docs/hypotheses.md`, в том числе отрицательный или заблокированный запуск. Старые вердикты не редактировать.

| Запись в журнале опыта | Обязательные поля |
|---|---|
| До запуска | ID и дата UTC, автор, проверяемое отличие, базовый SHA и хеш профиля, список изменённых полей, входные манифесты, команда, модель исполнения и расходов, временная граница, семейство и критерии |
| После запуска | Число кандидатов и исполнений, пропуски, IS/OOS, t и W, FADE, исключённые символы, эффект фильтра, исходные и скорректированные вероятности, отклонения от протокола, хеши отчётов, вердикт, причины, допуск следующего этапа |

### 5.4. Этап 2 · наблюдение в работающем процессе

Задействовать только варианты с документированным GO этапа 1. Подготовить реализацию отдельно от активации. В этом выпуске запретить `veto` и `live` на уровне валидации. Применять только разрешённые хеши. Миграция касается изолированного журнала. Проверить повторное применение, отсутствие изменений действующей схемы и восстановление после прерывания. Увеличить `_CONFIG_VERSION` по правилам 1.1.

| Проверка | Предложенный критерий допуска по каждому профилю |
|---|---|
| Наблюдение | Минимум 28 полных суток **и** не менее `RZ_SHADOW_MIN_N=100` завершённых теневых позиций. Дождаться созревания семисуточных исходов зарегистрированного окна. При недоборе продолжить сбор без уменьшения порогов. |
| Сопоставление | Каждый день повторно обработать те же закрытые бары на том же SHA, с теми же хешами, моментами доступности и расходами. Полное внешнее соединение по ID, включая пропуски одной стороны. Сверить события, решения, цены в тиках, статусы, доли, время, причины и `netR`. |
| Допуски | Ноль пропущенных, дублированных и необъяснимых записей после восстановления. Ноль расхождений цен в тиках и направлений. Для одинаковой модели `abs(ΔnetR)≤10⁻⁸` на сделку. Разрыв источника отражён с обеих сторон. |
| Независимость | Ноль созданных тенью сигналов, заявок, уведомлений, изменённых блокировок, отметок свипа, действующих исходов и изменений размера риска. Любая утечка немедленно отключает расширение. |
| Инфраструктура | При перегрузке исходный сканер не ждёт очереди. Предлагаемый предел роста p95 времени штатного цикла 5% относительно сопоставимого контрольного интервала. Нет неустранённых потерь и фонового нарастания очереди. |
| Эффект | Средний netR завершённого теневого ряда положителен, для фильтра дополнительно положителен сопоставимый парный эффект. Опубликовать покрытие, ограничения портфеля, долю неисполнения, ошибки, разницу со штатным исполнением и протокол исключений. |

Паритет повторного расчёта на 15m доказывает только согласованность модели 15m. Для реального исполнения отдельно сопоставить замороженный план, доступную котировку и событийный ход на закрытых 1m через штатные правила `execution/exits.py` и `scheduler/outcome_tracker.py`. Объяснить опоздания, пропущенные открытия, источник входа, TP1, BE, конфликтные минуты, отказы, остатки и срок теневого наблюдения. Семисуточное цензурирование тени не должно закрывать реальные исходы. Для нового исполнения без подтверждённой связки «заявка → факт исполнения → защита → исход» T3 закрыт.

**GO** после выполнения таблицы и письменного принятия отчёта владельцем. **REJECT** при отрицательном результате, утечке в реальный контур, невоспроизводимом расхождении или нарушении изоляции. При нехватке времени или данных оставить `BLOCKED`. До устранения причины включение запрещено.

### 5.5. Этап 3 · ограниченное включение и откат

Допуск к разработке этого этапа не равен разрешению на включение. Нужны положительные протоколы T0–T2 для данного хеша, проверенная производственная версия, подтверждённая калибровка и исполнение для новых сигналов, пройденное учение по откату и явное согласие владельца на профиль, список символов, лимиты и окно. Сначала один фильтр либо один сценарий на согласованном списке инструментов. Не повышать лимиты. Если один фильтр доказан только для ICT, разрешить ему только отказ по ICT. Допуск одной ветви не распространяется на остальные.

| Шаг | Контрольное действие |
|---|---|
| Подготовка | Зафиксировать предыдущий согласованный выпуск, версии профилей, журнал допуска, список открытых позиций и ожидающих заявок. Сверить атомарный резерв, защиту от второй позиции, обработчик исходов и ответственного за отключение. |
| Активация | Для данного профиля разрешены `RZ_ENABLED=true`, `RZ_SHADOW_AUDIT=true`, `RZ_LIVE_ALLOWED=true` и только один одобренный режим `veto` либо `live`. Для ICT требуется `RZ_REVERSAL_TAGS=true`. Все прочие режимы выключены. Любая неподтверждённая комбинация запрещена. |
| Непрерывное наблюдение | На каждом цикле проверять свежесть, идентификатор версии, задержку, очередь, ошибки аудита, дубли, лимиты, источник оценки, контроль стопов и незакрытые заявки. Любой нарушенный инвариант, отсутствие защиты, двойная запись или потеря контроля над заявкой → немедленное отключение новых действий. |
| Дрейф | Ежесуточно сравнивать с T2 на той же группе инструментов. Предлагаемые отсечки — отклонение доли допуска или исполнения более 10 процентных пунктов при 100 возможностях, рост p95 более 5% в двух последовательных часовых окнах либо средний netR последних 50 закрытых сделок ниже контрольного более чем на 0.25R. При срабатывании отключить расширение, открыть разбор. При малой выборке не расширять охват. |
| Решение | Первую ревизию провести после 28 дней и 100 разрешённых исходов. При прежних критериях положительного эффекта, соблюдении риска и отсутствии необъяснимых расхождений возможен отдельный согласованный выпуск. При ухудшении — `REJECT`, возврат к проверенному режиму. |

**Аварийная процедура.** Атомарно заменить только управляющие параметры в согласованном файле `.env` без вывода его содержимого. Достаточно `RZ_ENABLED=false` как главной отсечки. Дополнительно установить `RZ_LIVE_ALLOWED=false`, отключить активный режим и `RZ_SHADOW_AUDIT`. Разрешено только уменьшение полномочий работающего процесса. Сделать повторное включение невозможным до нового согласованного допуска.

1. Сразу перепроверить версию разрешения до следующей отправки. Сбросить очередь новых намерений и запреты по ICT. Проверить, что старые задания не могут пройти по предыдущему разрешению. Выключение не аннулирует уже подтверждённое исполнение.
2. По уникальным клиентским ключам сверить собственные неподтверждённые и частично исполненные заявки. Через уполномоченный адаптер отменить только неисполненные остатки новых входов. Пока нет подтверждения отмены, сохранить резерв. Не затрагивать штатные заявки и защитные ордера.
3. Оставить сопровождение уже открытых позиций и защиту в штатном контуре. При неопределённости заблокировать новый вход по символу и уведомить ответственного. Сохранить снимок состояния и журнал причины. Не закрывать чужие или базовые позиции автоматически.
4. Проверить отсутствие новых решений расширения, нормальное прохождение ICT, отсутствие новых задач, состояние защит и совпадение эталонного пути. Если процесс не подтвердил отключение, запретить новые действия расширения на уровне адаптера и передать владельцу инцидент. Перезапуск возможен лишь с отдельного разрешения.

**Приёмка шага 5.** Для каждого этапа есть воспроизводимый вход, ожидаемые отчёты, ответственный, причины отказа и запрет продолжения без допуска. Для каждой гипотезы сохранён отдельный вердикт. Ни один исторический REJECT не переименован в разрешение. Выпуск с выключенным расширением и прекращение новых действий без перезапуска проверены раздельно.

<a id="step-6"></a>

## Шаг 6. Рабочие тикеты для Mimo

Передать Mimo один этот документ. Порядок работ — T0A → T0B → T1 → T2 → T3. Этапов четыре, заданий пять. У каждого тикета свой список разрешённых изменений. Все остальные файлы считать закрытыми для изменения в рамках тикета. Если на целевом SHA нужное имя уже занято, сверить назначение и зафиксировать решение до изменения. Команды ниже задают интерфейс будущих скриптов и проверок из корня репозитория. Они не являются отчётом об их выполнении. В T0B начальные входные манифесты формируются автоматически. В T2 пути к утверждённому профилю и окну наблюдения относятся к подтверждённым артефактам этапа допуска. В отчёты не включать ключи доступа, содержимое окружения, БД и персональные данные.

[0A. Ядро](#ticket-0a) · [0B. Кандидаты и данные](#ticket-0b) · [1. Воспроизведение](#ticket-1) · [2. Наблюдение](#ticket-2) · [3. Допуск](#ticket-3)

<a id="ticket-0a"></a>

### TICKET-0A · Чистое ядро диапазонов, зон и X-2

**Вход и результат.** Зафиксировать SHA и состояние репозитория. Реализовать контракты и переходы по разделам 1–2, 3.1–3.5 и 5.2. Достаточно синтетических свечей и тестовых последовательностей. Проверить отдельные шаги обработки, включая обновление старшего контекста на границе времени. Здесь нет генераторов торговых кандидатов, чтения рыночного кэша, оценки доходности и построения графиков.

| Область | Файлы и работа |
|---|---|
| Создать | Внутри `market_structure/range_zones/` только `__init__.py`, `contracts.py`, `time_gaps.py`, `range_engine.py`, `zone_engine.py`, `candle_volume.py`. Роли перечислены в разделе 1.2. Не импортировать ещё отсутствующий `scenarios.py`. |
| Обязательные новые тесты | `tests/test_rz_contracts.py`, `tests/test_rz_time_gaps.py`, `tests/test_rz_no_lookahead.py`, `tests/test_rz_ranges.py`, `tests/test_rz_zones.py`, `tests/test_rz_candle_volume.py` |
| Запрещено | Менять любые существующие файлы, в том числе `market_structure/__init__.py`, `strategy/dealing_range.py`, `scheduler/**`, `strategy/**`, `risk/**`, `config/**`, `execution/**`, `storage/**`, `monitoring/**`, `bot/**`, `backtest/**`, `data/**`, `main.py`, `.env`, кэш, старые тесты и отчёты. |

```text
git rev-parse HEAD
python -m pytest -q tests/test_rz_contracts.py tests/test_rz_time_gaps.py tests/test_rz_no_lookahead.py tests/test_rz_ranges.py tests/test_rz_zones.py tests/test_rz_candle_volume.py
git diff --check
git status --short
```

**Готово, когда выполнены все пункты.**

- [ ] Проверены изолированный импорт, обязательные поля, неизменяемость, сериализация с обратным чтением, 107 строк матрицы и отказы при недопустимых параметрах. Все наследники `Stamp` создаются с обязательными полями.
- [ ] На префиксах совпадают события, времена, ID и признаки качества. Сверены 92/96, 91/96, 639/672 и 638/672. Пропуск последнего слота не теряет календарное закрытие. Серии через границы суток и недели сбрасывают прогрев строго по порогу.
- [ ] Для X-1 пройдены все переходы с обеих сторон, независимые OB и FVG и непрерывность допуска. Проверены неверные сочетания параметров, одноразовый отбой, повторный взвод, истечение и отмена роли.
- [ ] Для X-2 проверены три состояния достоверности, нулевой объём, окно без текущей свечи, всплеск и `wait_one`. Смена источника сбрасывает окно.
- [ ] Приложен журнал тестов. Нулевые изменения защищённых путей. Зафиксировано решение по T0A. При отказе не начинать T0B.

**Не перезапускать бота без явного разрешения.**

<a id="ticket-0b"></a>

### TICKET-0B · Кандидаты, входные данные и 15 графиков

**Вход и результат.** Нужен принятый T0A. По разделам 3.1, 3.6–3.7, 4.1–4.2 и 5.2 собрать генераторы сценариев, последовательный обработчик закрытий, независимые фильтры, генератор входных JSON, проверку производительности и визуальный отчёт. До T1 проверять только причинность, геометрию, плановые отношения и отбор. Расходы подавать в чистые проверки как заранее заданные входы. Не измерять доходность, `netR` и результаты гипотез.

| Область | Файлы и работа |
|---|---|
| Создать | `market_structure/range_zones/scenarios.py`, `scripts/rz_inputs.py`, `scripts/inspect_range_zones.py`. Измерение скорости оформить режимом инспектора. |
| Изменить | Только `market_structure/range_zones/__init__.py`. Экспортировать готовые генераторы и `ScenarioFilterPipeline`. Ошибки прежних модулей вернуть в T0A с повторной приёмкой. |
| Обязательные новые тесты | `tests/test_rz_cascade.py`, `tests/test_rz_candidates.py`, `tests/test_rz_filter_pipeline.py`, `tests/test_rz_inputs.py`, `tests/test_rz_numeric_parity.py`, `tests/test_rz_inspect.py` |
| Выход | `inputs/visual.json`, `inputs/rz_t0.json`, `inputs/universe35.json`. В `reports/range_zones/T0/<run_id>/` сохранить параметры и хеши, `benchmark.json`, 15 PNG, JSON событий, `index.html` и `review.md` для ручной приёмки. |
| Запрещено | Любые иные изменения T0A и действующих файлов. Особенно `market_structure/__init__.py`, `strategy/**`, `scheduler/**`, `risk/**`, `execution/**`, `storage/**`, `monitoring/**`, `config/**`, `bot/**`, `data/**`, `backtest/**`, `main.py`, `.env`, базы, исходные Parquet и их манифесты. |

```text
python -m pytest -q tests/test_rz_contracts.py tests/test_rz_time_gaps.py tests/test_rz_no_lookahead.py tests/test_rz_ranges.py tests/test_rz_zones.py tests/test_rz_candle_volume.py
python -m pytest -q tests/test_rz_cascade.py tests/test_rz_candidates.py tests/test_rz_filter_pipeline.py tests/test_rz_inputs.py tests/test_rz_numeric_parity.py tests/test_rz_inspect.py
python -m scripts.rz_inputs --cache-dir ohlcv_cache --out-dir inputs
python -m scripts.inspect_range_zones --manifest inputs/visual.json --profile inputs/rz_t0.json --benchmark BTC --repeat 3 --out reports/range_zones/T0/run01
python -m scripts.inspect_range_zones --manifest inputs/visual.json --profile inputs/rz_t0.json --symbols BTC ETH SOL --count 15 --out reports/range_zones/T0/run01
git diff --check
git status --short
```

**Готово, когда выполнены все пункты.**

- [ ] Проверен старт с пустым каталогом выходов. Три JSON создаются повторяемо без записи в источник. Для неверного SHA, неподходящего рынка, дубликата, отсутствия спецификации, постоянной цены и нестандартного каталога есть отрицательные тесты.
- [ ] Доказана независимость шага цены от будущего минимума разностей, различены подтверждённый и оценочный шаги. Есть проверка округления к 0.05. Для `volume_kind` проверены происхождение, смена единицы и `unavailable`.
- [ ] Выданы отдельные кандидаты от OB и FVG. Пара разных часовых структур не создаётся из одного ID. Сетка даёт 106 и 104. Входы не используют цены перед разрешением. Все тесты T0A повторно прошли.
- [ ] Замер одного инструмента воспроизводим. При несовпадении событий быстрый путь отключён. Результат для визуального набора и готовность списка 35 пар показаны отдельно.
- [ ] 15 реальных графиков проверены человеком, решение по каждому есть в `review.md`. При недоступных данных записать `BLOCKED` и завершить доступные модульные проверки без имитации приёмки. Только утверждённый T0B вместе с `READY` для 35 пар позволяет начать измерения T1.

**Не перезапускать бота без явного разрешения.**

<a id="ticket-1"></a>

### TICKET-1 · Воспроизведение и проверка H-003–H-009

**Вход и результат.** Требуются принятые T0A и T0B, их зафиксированный исходный код, `inputs/universe35.json` в статусе `READY` и подтверждённые шаги цен для 35 пар 15m, эталон ICT и предварительная регистрация. Реализовать измерение только для чтения источников, согласно 3.7, 4.1–4.4 и 5.3. Отсутствие данных фиксировать точно, не заменяя их демонстрационными рядами. Отрицательный результат является полноценным результатом тикета.

| Область | Файлы и работа |
|---|---|
| Создать | `scripts/measure_rz_baseline.py` для эталона ICT, `scripts/measure_rz_filters.py` для одиночных факторов, `scripts/measure_rz_scenarios.py` для самостоятельных сценариев, `scripts/rz_replay.py` для исполнения и расходов, `scripts/rz_statistics.py` для метрик, `scripts/rz_experiments.json` для предварительных профилей |
| Изменить | Только `docs/hypotheses.md`, дополнить регистрациями и исходами. Ядро T0 зафиксировано. Найденный дефект возвращает работу в T0 с повторной проверкой. |
| Обязательные новые тесты | `tests/test_rz_baseline.py`, `tests/test_rz_filters.py`, `tests/test_rz_execution_15m.py`, `tests/test_rz_stop_policy.py`, `tests/test_rz_costs.py`, `tests/test_rz_fade.py`, `tests/test_rz_statistics.py`, `tests/test_rz_experiments.py` |
| Выход | `reports/range_zones/T1/<run_id>/` с неизменяемыми входными хешами, версиями, реестром кандидатов, таблицами решений и исходов, контрольными суммами и `verdict.md` |
| Запрещено | `strategy/**`, особенно `strategy/dealing_range.py`, `market_structure/**`, `scheduler/**`, `config/**`, `risk/**`, `execution/**`, `storage/**`, `monitoring/**`, `backtest/**`, `data/**`, `bot/**`, `main.py`, `.env`, исходные измерители, старые тесты, отчёты, кэш и базы. |

```text
python -m pytest -q tests/test_rz_baseline.py tests/test_rz_filters.py tests/test_rz_execution_15m.py tests/test_rz_stop_policy.py tests/test_rz_costs.py tests/test_rz_fade.py tests/test_rz_statistics.py tests/test_rz_experiments.py
python -m pytest -q tests/test_dealing_range.py tests/test_dealing_range_15m.py tests/test_dealing_range_h002.py
python -m scripts.rz_inputs --cache-dir ohlcv_cache --out-dir inputs --require-ready universe35
python -m scripts.measure_rz_baseline --manifest inputs/universe35.json --registry scripts/rz_experiments.json --out reports/range_zones/T1/run01/base
python -m scripts.measure_rz_filters --base reports/range_zones/T1/run01/base --registry scripts/rz_experiments.json --out reports/range_zones/T1/run01/filters
python -m scripts.measure_rz_scenarios --base reports/range_zones/T1/run01/base --registry scripts/rz_experiments.json --out reports/range_zones/T1/run01/scenarios
python -m scripts.rz_statistics --run reports/range_zones/T1/run01 --registry scripts/rz_experiments.json
```

**Готово, когда выполнены все пункты.**

- [ ] Для всех 35 пар проверены манифесты, окна, версии тика и качество 1d/1w. Для H-004 подтверждена семантика объёма либо вынесен отдельный `BLOCKED`. Контрольная ветвь воспроизводится. Исходники и данные побайтово неизменны. Проверен старый комплект тестов DR, историческая отметка проекта — 49 тестов.
- [ ] Сопоставлены обе стороны сигнала, независимые OB и FVG, временная граница 60/40, стопы после округления, лимит, гэп, SL первым, частичный выход, FADE и однократные расходы.
- [ ] По каждому фильтру изменён один фактор. Самостоятельные варианты отделены. Множественные проверки включают все зарегистрированные гипотезы.
- [ ] Для GO пройдена сверка Decimal с API расходов и одновременно получены `n≥300`, положительные IS и OOS, `t_weekly_mean≥1.5`, `FADE≤0`, `ex-top-3>0`, пройдены поправка Холма и применимые проверки добавочного эффекта.
- [ ] В `docs/hypotheses.md` есть все результаты, включая REJECT, и ссылки на отчёты. При отсутствии GO остановиться, T2 не выдавать.

**Не перезапускать бота без явного разрешения.**

<a id="ticket-2"></a>

### TICKET-2 · Изолированный теневой журнал и расчёт исходов

**Вход и результат.** Допустим только профиль с зафиксированным GO T1. Повторно сверить SHA развёртывания и все относящиеся к аудиту `VERIFY_IN_CODE`. Подготовить выключенную по умолчанию сборку с наблюдением по 1.3, 2.4, 4.5 и 5.4. Отдельное разрешение владельца требуется для запуска наблюдения в действующем процессе.

| Область | Файлы и работа |
|---|---|
| Создать | `config/range_zone_runtime.py`, `scheduler/range_zone_shadow.py`, `storage/range_zone_audit.py`, `storage/migrations/rz_audit_v1.sql` для отдельного хранилища, `scripts/compare_rz_shadow.py`. Если `scheduler/audit_resolver.py` отсутствует, создать его изолированную реализацию. |
| Изменить под флагами | `config/settings.py`, `.env.example`, `scheduler/scanner.py` в точках шага 1, `scheduler/tasks.py`. Если целевой `scheduler/audit_resolver.py` существует, адаптировать его без второго обработчика. Увеличить `_CONFIG_VERSION` у проверенного владельца или в новом контракте аудита. В `docs/hypotheses.md` дописать результат этапа. Актуализировать существующие `plan/01-architecture.md`, `plan/07-scheduler.md`, `plan/11-pipeline.md` и `plan/14-env-config.md` по фактически внедрённому поведению. |
| Обязательные новые тесты | `tests/test_rz_flags.py`, `tests/test_rz_off_parity.py`, `tests/test_rz_shadow_isolation.py`, `tests/test_rz_audit_dedup.py`, `tests/test_rz_audit_resolver.py`, `tests/test_rz_shadow_parity.py`, `tests/test_rz_queue_failure.py` |
| Запрещено | `strategy/**`, `market_structure/**`, `risk/**`, `execution/**`, `storage/database.py`, `storage/trace.py`, `monitoring/gate_taxonomy.py`, `scheduler/outcome_tracker.py`, `bot/**`, `main.py`, настоящий `.env`, боевые таблицы и миграции, изменение существующих проверок, добавление `live` или `veto` в допустимые режимы выпуска. |

```text
python -m pytest -q tests/test_rz_flags.py tests/test_rz_off_parity.py tests/test_rz_shadow_isolation.py tests/test_rz_audit_dedup.py tests/test_rz_audit_resolver.py tests/test_rz_shadow_parity.py tests/test_rz_queue_failure.py
python -m pytest -q tests/test_gate_taxonomy.py tests/test_scanner.py
python -m scripts.compare_rz_shadow --manifest inputs/shadow_window.json --profile inputs/approved_profile.json --out reports/range_zones/T2/run01
```

**Готово, когда выполнены все пункты.**

- [ ] На старте с выключенным расширением сигналы и базовые эффекты побайтово совпадают с эталоном. В тени исходный результат не зависит от ошибок или переполнения очереди.
- [ ] Сохранены `as_of_utc`, `partial_htf_bucket`, признаки качества каждого ТФ и доказательства времени. При повторной доставке одна запись на ключ. После построения плана всегда `synthetic_plan=1`, до него нет симуляции.
- [ ] Воспроизведены прерывание транзакции, исполнение на крайнем баре, приоритет SL, срок семь суток, незакрытые остатки. В штатном журнале нет теневых сделок.
- [ ] Отчёт `reports/range_zones/T2/<run_id>/` покрывает 28 суток и не менее 100 завершённых позиций на профиль. Совпали воспроизведение 15m и тень по заявленным допускам. Отдельно сверено исполнение 1m и реальная котировка.
- [ ] Зафиксирован отчёт владельца о допуске или отказе. До письменного GO новые входы и запреты недоступны.

**Не перезапускать бота без явного разрешения.**

<a id="ticket-3"></a>

### TICKET-3 · Управляемый допуск и аварийное отключение

**Вход и результат.** Только одобренный профиль T2, подтверждённая версия, известный владелец исполнения, согласованный порядок наблюдения и отката по 5.5. Реализовать один проверенный запрет ICT либо один самостоятельный сценарий. Сборку передать выключенной. Этот тикет сам по себе не даёт права изменить работающую конфигурацию, публиковать сигналы или выставлять заявки.

| Область | Файлы и работа |
|---|---|
| Создать | `scheduler/range_zone_admission.py` для арбитража и допуска, `monitoring/range_zone_health.py` для дрейфа и аварийных признаков, `docs/range_zone_rollback.md` для регламента. Для самостоятельной ветви `scheduler/range_zone_risk.py` как адаптер проверенной модели вероятности и штатного риска. |
| Изменить | `config/range_zone_runtime.py`, `config/settings.py`, `.env.example`, `scheduler/scanner.py`, `storage/range_zone_audit.py` с увеличением версии контракта и `docs/hypotheses.md`. Обновить описание допуска и флагов в `plan/11-pipeline.md` и `plan/14-env-config.md`. При запросе дополнительной инфраструктуры резерва или исполнения ограничиться теневым режимом до принятия отдельного контракта. |
| Обязательные новые тесты | `tests/test_rz_admission.py`, `tests/test_rz_priority_race.py`, `tests/test_rz_swept_cooldown.py`, `tests/test_rz_live_risk.py`, `tests/test_rz_kill_switch.py`, `tests/test_rz_drift.py`, `tests/test_rz_rollback.py` |
| Запрещено | `strategy/dealing_range.py` и остальная `strategy/**`, `market_structure/**`, `risk/**`, `execution/**`, `storage/database.py`, `storage/trace.py`, `monitoring/gate_taxonomy.py`, `scheduler/outcome_tracker.py`, `bot/**`, `main.py`, настоящий `.env` без согласованной операции владельца. Не менять старые лимиты, глобальные флаги доходности и действующие стопы. |

```text
python -m pytest -q tests/test_rz_admission.py tests/test_rz_priority_race.py tests/test_rz_swept_cooldown.py tests/test_rz_live_risk.py tests/test_rz_kill_switch.py tests/test_rz_drift.py tests/test_rz_rollback.py
python -m pytest -q tests/test_rz_off_parity.py tests/test_rz_shadow_isolation.py tests/test_gate_taxonomy.py tests/test_scanner.py
git diff --check
git status --short
```

**Готово, когда выполнены все пункты.**

- [ ] На изолированном стенде проверены оба направления, конкурентные 1h и 4h, приоритет действующего сигнала, полная блокировка, дедупликация, контроль уровней и не более одной позиции.
- [ ] Запрещён повторный допуск при неопределённом исполнении. Версия профиля проверяется перед отправкой. Непроверенная вероятность, размер, отсутствие защиты или резерва для нового приказа блокируют его.
- [ ] Подтверждено отключение одной строкой `RZ_ENABLED=false` без перезапуска. Устаревшее задание не проходит. Неисполненные остатки сверены, открытые позиции сохранили защиту. При выключении не создаются новые запреты ICT.
- [ ] Пройдены проверки дрейфа и восстановления, выпущен протокол учения `reports/range_zones/T3/<run_id>/rollback.md`. Указаны ответственный, время последнего допуска, версии, открытые риски, дальнейшее решение.
- [ ] Переданы выключенная сборка и протокол. Любая фактическая активация проводится отдельным согласованным действием владельца. Не расширять допуск автоматически.

**Приёмка шага 6.** Каждый из пяти тикетов содержит вход, границы изменения файлов, обязательные тесты, проверяемый результат и условие остановки. После каждого тикета передать отчёт и ждать допуска к следующему этапу. При отказе оформить причину и закончить работу по этому варианту.

**Не перезапускать бота без явного разрешения.**
