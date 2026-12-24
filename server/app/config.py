"""Központi konfiguráció.

Minden beállítás környezeti változóból jön, értelmes defaultokkal. Az itt
felolvasott értékek a folyamat indulásakor fagynak be (`settings` singleton),
így nem fordulhat elő, hogy két kérés más küszöbbel dolgozik.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/Budapest"
VERSION = "1.0.0"

# A gateway batch-méret korlátai. A szerződés része, ezért konstans.
MAX_EVENTS_PER_BATCH = 500
MAX_READINGS_PER_BATCH = 200

# Az időszakhatárok tűrése. Az export a bélyegzés UTÁN fut le, ezért a
# határok közelében nem nézzük, ki volt bent. A letöltés késleltetése és az
# újrapróbálkozás együtt ezen belül kell maradjon, különben az időszak
# besorolása elcsúszna.
BOUNDARY_TOLERANCE_SECONDS = 300

# A hatékonysági hányados súlyai. A három mérőszám külön-külön más
# nagyságrendű, ezért nem adhatók össze nyersen: egy csomag elindítása
# (doboz, címke, lezárás) a legdrágább, egy új terméksor megkeresése
# közepesen, egy további darab ugyanabból alig kerül munkába.
DEFAULT_POINTS_PER_ORDER = 10
DEFAULT_POINTS_PER_ITEM = 3
DEFAULT_POINTS_PER_UNIT = 1

# Ezekben az oszlopokban keressük a csomag értékét, ha nincs megadva a név.
ORDER_VALUE_COLUMN_CANDIDATES = (
    "itemtotalpricewithvat",
    "itemtotalprice",
    "totalpricewithvat",
    "totalprice",
    "itempricewithvat",
    "itemprice",
    "pricewithvat",
    "price",
)

# Csomagoltnak számító Shoptet-állapotok. A KÉRDŐÍV a Csomagolva után jön.
DEFAULT_PACKED_STATUSES = "Csomagolva,KÉRDŐÍV"

# BME280 fizikai mérési tartományai – ezen kívül eső érték hibás mérés.
TEMP_RANGE = (-40.0, 85.0)
HUM_RANGE = (0.0, 100.0)
PRESS_RANGE = (300.0, 1100.0)


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "igen")


def _parse_statuses(raw: str) -> tuple[str, ...]:
    """A csomagoltnak számító állapotok vesszővel elválasztva."""
    text = raw.strip() or DEFAULT_PACKED_STATUSES
    return tuple(part.strip() for part in text.split(",") if part.strip())


def _parse_clock(raw: str, default: tuple[int, int]) -> tuple[int, int]:
    """`AUTO_CLOSE_HOUR` elfogad "23:59" és "23" alakot is."""
    raw = raw.strip()
    if not raw:
        return default
    try:
        if ":" in raw:
            h, m = raw.split(":", 1)
            hour, minute = int(h), int(m)
        else:
            hour, minute = int(float(raw)), 0
    except ValueError:
        return default
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default
    return hour, minute


@dataclass(frozen=True)
class Settings:
    db_path: str
    gateway_api_key: str
    admin_password_hash: str
    session_secret: str
    cookie_secure: bool
    session_max_age_seconds: int
    tz_name: str
    debounce_seconds: int
    auto_close_hour: int
    auto_close_minute: int
    temp_min_alert: float
    temp_max_alert: float
    hum_min_alert: float
    hum_max_alert: float
    env_alerts_enabled: bool
    salary_enabled: bool
    hourly_rate: int
    # A Shoptet-export linkje. TITKOS: nem kerülhet naplóba, hibaüzenetbe
    # vagy a felületre. A repó nyilvános.
    export_url: str
    export_delay_seconds: int
    packed_statuses: tuple[str, ...]
    overhead_huf_per_hour: int
    points_per_order: int
    points_per_item: int
    points_per_unit: int
    order_value_column: str
    # None = a oszlopnévből következtetünk; True/False = kézi felülbírálás.
    order_value_is_line_total: bool | None
    gateway_offline_minutes: int
    version: str = VERSION
    tz: ZoneInfo = field(init=False)

    def __post_init__(self) -> None:
        try:
            tz = ZoneInfo(self.tz_name)
        except Exception:
            tz = ZoneInfo(DEFAULT_TZ)
        object.__setattr__(self, "tz", tz)

    @property
    def points_configured(self) -> bool:
        return (self.points_per_order + self.points_per_item + self.points_per_unit) > 0

    @property
    def export_configured(self) -> bool:
        return bool(self.export_url)

    @property
    def export_deadline_seconds(self) -> int:
        """Meddig próbálkozhat egy export a kiváltó bélyegzéstől számítva.

        A tűrésen belül kell maradnia: ha a letöltés ennél tovább tart, az
        időszak besorolása csúszna el, ezért inkább feladjuk és megvárjuk a
        következő bélyegzést.
        """
        return BOUNDARY_TOLERANCE_SECONDS

    @property
    def auto_close_label(self) -> str:
        return f"{self.auto_close_hour:02d}:{self.auto_close_minute:02d}"


def load_settings() -> Settings:
    admin_hash = _env_str("ADMIN_PASSWORD_HASH")

    # A session-titok sorrendje szándékos: ha nincs külön megadva, az admin
    # jelszó hash-éből származtatjuk, hogy egy újraindítás (Railway deploy) ne
    # léptessen ki mindenkit. Ha még az sincs, marad az esetleges kulcs.
    session_secret = _env_str("SESSION_SECRET")
    if not session_secret:
        if admin_hash:
            session_secret = hashlib.sha256(
                b"iroda-session|" + admin_hash.encode("utf-8")
            ).hexdigest()
        else:
            session_secret = secrets.token_urlsafe(32)

    auto_hour, auto_minute = _parse_clock(_env_str("AUTO_CLOSE_HOUR"), (23, 59))

    return Settings(
        db_path=_env_str("DB_PATH", "/data/iroda.db"),
        gateway_api_key=_env_str("GATEWAY_API_KEY"),
        admin_password_hash=admin_hash,
        session_secret=session_secret,
        cookie_secure=_env_bool("COOKIE_SECURE", True),
        session_max_age_seconds=_env_int("SESSION_MAX_AGE_SECONDS", 14 * 24 * 3600),
        tz_name=_env_str("TZ", DEFAULT_TZ),
        debounce_seconds=_env_int("DEBOUNCE_SECONDS", 60),
        auto_close_hour=auto_hour,
        auto_close_minute=auto_minute,
        temp_min_alert=_env_float("TEMP_MIN_ALERT", 16.0),
        temp_max_alert=_env_float("TEMP_MAX_ALERT", 28.0),
        hum_min_alert=_env_float("HUM_MIN_ALERT", 25.0),
        hum_max_alert=_env_float("HUM_MAX_ALERT", 65.0),
        env_alerts_enabled=_env_bool("ENV_ALERTS_ENABLED", True),
        salary_enabled=_env_bool("SALARY_ENABLED", True),
        export_url=_env_str("EXPORT"),
        # Mennyit várjon a szál a bélyegzés után az első próba előtt. Ha a
        # Shoptet késve frissíti az exportot, ezzel kód nélkül állítható.
        export_delay_seconds=_env_int("EXPORT_DELAY_SECONDS", 0),
        packed_statuses=_parse_statuses(_env_str("PACKED_STATUSES")),
        # A dolgozó órabérére rakódó rezsi (fűtés, járulékok, eszközök).
        overhead_huf_per_hour=_env_int("OVERHEAD_HUF_PER_HOUR", 1000),
        points_per_order=_env_int("POINTS_PER_ORDER", DEFAULT_POINTS_PER_ORDER),
        points_per_item=_env_int("POINTS_PER_ITEM", DEFAULT_POINTS_PER_ITEM),
        points_per_unit=_env_int("POINTS_PER_UNIT", DEFAULT_POINTS_PER_UNIT),
        # Melyik exportoszlopból jön a csomag értéke. Üresen hagyva a
        # ORDER_VALUE_COLUMN_CANDIDATES listából keressük meg automatikusan.
        order_value_column=_env_str("ORDER_VALUE_COLUMN").strip().lower(),
        # Az oszlop a sor teljes értéke-e, vagy egységár (akkor × mennyiség).
        # Üresen hagyva az oszlop nevéből következtetünk: ami "total"-t
        # tartalmaz (pl. itemTotalPriceWithVat), az a sor teljes értéke.
        order_value_is_line_total=(
            None
            if not _env_str("ORDER_VALUE_IS_LINE_TOTAL")
            else _env_bool("ORDER_VALUE_IS_LINE_TOTAL", False)
        ),
        # Csak alapértelmezés: az a dolgozó számol vele, akinek nincs saját
        # órabér-sora az employee_rates táblában.
        hourly_rate=_env_int("HOURLY_RATE", 2000),
        gateway_offline_minutes=_env_int("GATEWAY_OFFLINE_MINUTES", 5),
    )


settings = load_settings()


def reload_settings() -> Settings:
    """Csak tesztekhez: újraolvassa a környezetet."""
    global settings
    settings = load_settings()
    return settings
