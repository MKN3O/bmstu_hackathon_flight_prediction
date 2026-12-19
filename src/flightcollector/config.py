"""Загрузка конфигурации из YAML с подстановкой и переопределением через ENV."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_ICAO_RE = re.compile(r"^[A-Z0-9]{4}$")


def load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env: KEY=VALUE, уже заданные переменные окружения не перезаписываются."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if value:  # пустое значение в .env = переменная не задана
            os.environ.setdefault(key, value)


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


@dataclass
class HttpConfig:
    user_agent: str = "flight-weather-collector/0.1"
    timeout_s: float = 30.0
    max_retries: int = 5
    backoff_base_s: float = 2.0
    backoff_max_s: float = 120.0
    min_interval_s: dict[str, float] = field(default_factory=dict)


@dataclass
class JobConfig:
    enabled: bool = True
    interval_s: float = 600.0
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class AlertsConfig:
    """Настройки Telegram-бота (раздел `alerts` в config.yaml)."""

    check_interval_s: float = 60.0    # как часто бот смотрит таблицу flight_score
    score_threshold: float = 0.7      # алерт, когда скор не меньше порога
    score_clear_margin: float = 0.1   # «снято», когда скор ниже порога минус этот запас (без дребезга)
    score_max_age_min: float = 120.0  # скор старше этого не учитывается
    notify_resolved: bool = True      # присылать «снято»
    interactive: bool = True          # отвечать на команды: ближайшие рейсы, подписка на рейс
    flight_threshold: float = 0.5     # алерт по подписке: вероятность отмены или задержки рейса не меньше порога
    flight_clear_margin: float = 0.1  # «риск снизился», когда ниже порога минус запас
    flights_page: int = 8             # рейсов на одной странице списка вылетов
    state_path: str = "data/bot_state.db"


@dataclass
class Config:
    airports: list[str]
    sqlite_path: Path
    http: HttpConfig = field(default_factory=HttpConfig)
    jobs: dict[str, JobConfig] = field(default_factory=dict)
    log_level: str = "INFO"
    log_file: Path | None = None
    # секреты только из окружения (.env), не из YAML
    opensky_client_id: str | None = field(default=None, repr=False)
    opensky_client_secret: str | None = field(default=None, repr=False)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_ids: list[str] = field(default_factory=list)
    bot_state_path: Path = Path("data/bot_state.db")

    def job(self, name: str) -> JobConfig:
        return self.jobs.get(name) or JobConfig()


def _resolve(base: Path, p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else (base / p)


def load_config(path: str | Path | None = None) -> Config:
    load_dotenv(Path(".env"))
    cfg_path = Path(path or os.environ.get("FLIGHT_CONFIG") or "config.yaml").resolve()
    raw = _expand_env(yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {})
    base = cfg_path.parent

    airports = raw.get("airports") or []
    if env_airports := os.environ.get("FLIGHT_AIRPORTS"):
        airports = env_airports.split(",")
    airports = sorted({str(a).strip().upper() for a in airports if str(a).strip()})
    bad = [a for a in airports if not _ICAO_RE.match(a)]
    if bad:
        raise ValueError(f"Некорректные ICAO-коды: {bad}")
    if not airports:
        raise ValueError("Список аэропортов пуст")

    storage = raw.get("storage") or {}
    sqlite_path = _resolve(base, os.environ.get("FLIGHT_DB_PATH") or storage.get("sqlite_path", "data/flight.db"))

    http_raw = dict(raw.get("http") or {})
    http_raw["min_interval_s"] = {str(k): float(v) for k, v in (http_raw.get("min_interval_s") or {}).items()}
    http = HttpConfig(**http_raw)

    jobs: dict[str, JobConfig] = {}
    for name, jc in (raw.get("jobs") or {}).items():
        jc = dict(jc or {})
        enabled = bool(jc.pop("enabled", True))
        interval = float(jc.pop("interval_s", 600))
        jobs[name] = JobConfig(enabled=enabled, interval_s=interval, options=jc)

    alerts = AlertsConfig(**(raw.get("alerts") or {}))
    chat_ids = [c.strip() for c in (os.environ.get("TELEGRAM_CHAT_ID") or "").split(",") if c.strip()]

    log = raw.get("logging") or {}
    log_file = log.get("file")
    return Config(
        airports=airports,
        sqlite_path=sqlite_path,
        http=http,
        jobs=jobs,
        log_level=(os.environ.get("FLIGHT_LOG_LEVEL") or log.get("level") or "INFO").upper(),
        log_file=_resolve(base, log_file) if log_file else None,
        opensky_client_id=os.environ.get("OPENSKY_CLIENT_ID") or None,
        opensky_client_secret=os.environ.get("OPENSKY_CLIENT_SECRET") or None,
        alerts=alerts,
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_ids=chat_ids,
        bot_state_path=_resolve(base, alerts.state_path),
    )
