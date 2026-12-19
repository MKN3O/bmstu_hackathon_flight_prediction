# Flight: сборщик данных для анализатора задержек и отмен рейсов

Этап 1: сбор открытых данных о погоде и статусах аэропортов США в SQLite (слой raw).
Признаки, модель и дашборд будут на следующих этапах. Telegram-бот с алертами по скору модели уже есть (см. ниже).

## Источники

| Задача | Источник | Что собираем | Интервал |
|---|---|---|---|
| `airports` | AWC `api/data/airport` | координаты, FAA/IATA-коды, ВПП с курсами (для бокового ветра) | раз в сутки |
| `metar` | AWC `api/data/metar` | METAR/SPECI за последние 3 ч (окна перекрываются, потерь при сбоях нет) | 10 мин |
| `taf` | AWC `api/data/taf` | TAF целиком и периоды FM/TEMPO/BECMG/PROB построчно | 30 мин |
| `nas_status` | FAA `nasstatus.faa.gov/api/airport-status-information` | ground stop, ground delay program, задержки вылета и прилёта, закрытия, AFP | 5 мин |
| `open_meteo` | `api.open-meteo.com/v1/forecast` | почасовая модельная погода: 2 ч назад и 24 ч вперёд | 60 мин |
| `opensky_states` | OpenSky `/states/all` | позиции ADS-B в рамке вокруг всех аэропортов; загрузка аэропортов; взлёты и посадки | 90 с (без ключа 15 мин) |
| `opensky_flights` | OpenSky `/flights/all` | все рейсы мира за прошлые сутки: борт, позывной, аэропорты вылета и прилёта, время | раз в час проверяет, раз в сутки качает |

Ключи не нужны. Все эндпоинты проверены живыми запросами 19.12.2026.
Перед продакшеном стоит сверить лимиты с документацией. Open-Meteo без ключа разрешает только
некоммерческое использование и ограничивает число запросов в сутки. При 20 аэропортах раз в час
получается около 480 вызовов в сутки, это с большим запасом.

### OpenSky

Нужен бесплатный аккаунт: opensky-network.org → Account → «Create a new API client».
Значения кладутся в `.env` как `OPENSKY_CLIENT_ID` (вида `<логин>-api-client`) и `OPENSKY_CLIENT_SECRET`.
Авторизация только OAuth2 client credentials, токен живёт 30 минут и обновляется сам.
Использование разрешено только для исследований и некоммерческих целей.

Кредиты (с аккаунтом по 4000 в сутки, у states и flights раздельные лимиты; проверено 19.12.2026):
- `/states/all` по рамке на 20 аэропортов США (больше 400 кв. градусов) стоит 4 кредита. Раз в 90 с выходит 3840 в сутки.
- `/flights/all` за 2-часовое окно стоит 30 кредитов. Сутки (12 окон) — 360 кредитов, около 58 тыс. рейсов по всему миру.
- Остаток читается из `X-Rate-Limit-Remaining`. Если до конца суток (UTC) кредитов не хватает, интервал растягивается.
  При 429 задача ждёт столько, сколько указано в `X-Rate-Limit-Retry-After-Seconds`.

Что не даёт OpenSky: расписания и отмены. Рейсы (`/flights`) появляются только за прошлые сутки.
Взлёты и посадки в реальном времени (`opensky_movement`) определяются по смене `on_ground` между соседними снимками.
Точность ограничена интервалом опроса, а если борт выпал из покрытия, событие пропускается.

Важно: FAA NAS Status сообщает статус **аэропорта**, а не отмены конкретных рейсов.
Источник подтверждённых отмен ещё предстоит выбрать (см. «Что дальше»).

## Запуск

```powershell
.venv\Scripts\python.exe -m pip install -e ".[dev]"

.venv\Scripts\python.exe -m flightcollector once                 # один проход всех задач
.venv\Scripts\python.exe -m flightcollector once metar nas_status
.venv\Scripts\python.exe -m flightcollector run                  # по расписанию, до Ctrl+C
.venv\Scripts\python.exe -m flightcollector stats                # строки в таблицах, последние запуски

.venv\Scripts\python.exe -m pytest -q
```

Конфигурация лежит в `config.yaml`: список аэропортов, интервалы, ретраи, паузы между запросами к хосту.
Переопределения через ENV или `.env` (образец в `.env.example`): `FLIGHT_CONFIG`, `FLIGHT_DB_PATH`,
`FLIGHT_LOG_LEVEL`, `FLIGHT_AIRPORTS=KJFK,KORD`. В YAML можно писать `${VAR}` и `${VAR:-default}`.
Будущие токены (Telegram, OpenSky) берутся только из ENV.

Логи пишутся в консоль и в `logs/collector.log` (ротация 10 МБ × 5). Каждый запуск задачи
записывается в таблицу `fetch_log`.

## Telegram-бот с алертами

Бот ничего не собирает и не считает: раз в минуту читает из `data/flight.db` (только на чтение)
таблицу `flight_score`, куда пишет модель, и шлёт в Telegram алерты.

Контракт с моделью: таблица `flight_score` с колонками `icao TEXT`, `scored_at TEXT` (UTC,
`YYYY-MM-DDTHH:MM:SSZ`), `score REAL` (от 0 до 1, чем больше, тем хуже), `details TEXT` (необязательно,
пояснение для текста алерта), ключ `(icao, scored_at)`. ICAO-коды те же, что в `config.yaml`.

```sql
CREATE TABLE IF NOT EXISTS flight_score (
    icao TEXT NOT NULL, scored_at TEXT NOT NULL, score REAL NOT NULL, details TEXT,
    PRIMARY KEY (icao, scored_at)
);
```

Правила (пороги в разделе `alerts` файла `config.yaml`):

- По каждому аэропорту берётся строка с самым поздним `scored_at`.
- Алерт приходит, когда скор не меньше 0.7. Пока скор держится, повторов нет.
- «СНЯТО» приходит, когда скор упал ниже 0.6 (порог минус `score_clear_margin`), чтобы алерт не мигал около границы.
- Скор старше 120 минут не учитывается и «СНЯТО» не вызывает, если модель просто замолчала.
- Состояние отправленных алертов хранится в `data/bot_state.db`, база сборщика не меняется. После перезапуска повторов нет.
- Если Telegram недоступен, состояние не обновляется и сообщение уйдёт в следующем цикле.

Настройка: `@BotFather` → `/newbot` → токен. Напишите боту любое сообщение и откройте
`https://api.telegram.org/bot<токен>/getUpdates`, там `chat.id`. Оба значения в `.env`:
`TELEGRAM_BOT_TOKEN` и `TELEGRAM_CHAT_ID` (несколько получателей через запятую).

```
python -m flightcollector bot --dry-run --once   # печатает алерты в консоль, ничего не отправляя
python -m flightcollector bot --once             # один цикл с отправкой
python -m flightcollector bot                    # постоянно
```

Первый запуск присылает одно сообщение: «Бот запущен» и все активные сейчас алерты.

## Устойчивость

- Ретраи на сетевые ошибки и HTTP 408/425/429/5xx: экспоненциальный backoff с jitter, учитывается `Retry-After`. Ответы 4xx не ретраятся.
- Минимальная пауза между запросами к одному хосту задаётся в `http.min_interval_s`.
- Падение одной задачи не останавливает остальные: ошибка уходит в лог и в `fetch_log`.
- Запись идемпотентна, повторный сбор тех же данных дублей не создаёт.

## Схема SQLite (`data/flight.db`)

| Таблица | Ключ | Примечание |
|---|---|---|
| `airports` | `icao` | ВПП в `runways_json` (`id`, `alignment` = истинный курс) |
| `metar` | `icao, obs_time, raw_text` | разобранные поля + исходный JSON (`payload_json`); `receipt_time` = когда сводка стала доступна |
| `taf`, `taf_period` | `icao, issue_time, taf_hash[, idx]` | периоды прогноза построчно |
| `nas_snapshot` | `update_time` | исходный XML каждого снимка (можно перепарсить) |
| `nas_event` | `update_time, event_hash` | `category`: ground_stop / ground_delay / arr_dep_delay / closure / airspace_flow / other; задержки в минутах |
| `openmeteo_hourly` | `icao, valid_time, fetch_slot` | каждый сбор хранится отдельно; `lead_hours` < 0 означает прошлое |
| `opensky_snapshot` | `snapshot_time` | число бортов, остаток кредитов |
| `opensky_state_latest` | `icao24` | только последний снимок, для дашборда |
| `opensky_state` | `snapshot_time, icao24` | история бортов в радиусе 50 км от наших аэропортов, не чаще раза в 5 мин |
| `opensky_airport_load` | `snapshot_time, icao` | на земле / в воздухе / низко (< 3000 м) у каждого аэропорта |
| `opensky_movement` | `icao24, event, time_to` | `takeoff` / `landing` между `time_from` и `time_to` |
| `opensky_flight` | `icao24, first_seen` | рейсы `/flights/all` |
| `opensky_flight_window` | `window_start` | какие окна уже забраны (кредиты повторно не тратятся) |
| `fetch_log` | `id` | журнал запусков |

Рост базы с OpenSky: примерно 25–30 МБ в сутки, около 1 ГБ в месяц. Больше всего занимают рейсы.

Все времена хранятся в UTC в формате `YYYY-MM-DDTHH:MM:SSZ`.

**Защита от утечки будущего.** У каждой записи есть момент, когда данные стали известны:
`receipt_time`/`obs_time` для METAR, `issue_time` для TAF, `update_time` для NAS, `fetched_at` для Open-Meteo.
Open-Meteo намеренно не перезаписывает старые прогнозы, а хранит каждый сбор. Без этого при обучении
пришлось бы брать прогноз, который на момент вылета ещё не существовал.

## Ограничения, о которых стоит знать

- В NAS есть «закрытия» по NOTAM, которые на рейсы не влияют, например `CLSD TO NON SKED TRANSIENT GA`. Их нужно отфильтровать на этапе признаков, текст сохраняется в `reason`.
- `icao` в `nas_event` заполняется только для аэропортов из справочника. Для остальных есть `airport_faa`.
- Видимость `10+` / `6+` сохраняется как 10 / 6, исходная строка лежит в `visib_raw`.
- История не собирается задним числом: данные копятся с момента запуска. Для обучения на истории понадобятся архивы (BTS, архив METAR из Iowa Mesonet, Open-Meteo Historical Forecast API).

## Что дальше

1. Источник отмен и расписания: BTS для истории; платный API, если нужны подтверждённые отмены в реальном времени.
2. Слой features: парсинг явлений (TS, FZ, SN, FG), IFR/LIFR, боковой ветер по ВПП, тренды за 1–6 ч, join без утечки, Parquet.
3. Дашборд.
