"""Háttérszál a Shoptet-export futtatásához.

Minden érvényes bélyegzés jelez a szálnak; időzített lekérés nincs, mert két
bélyegzés között nem változik, ki van bent.

Szál és nem asyncio task: az `ingest_events` szinkron, a FastAPI
threadpooljában fut, onnan egy eseményjelzés a legegyszerűbb és
legmegbízhatóbb. A gateway válaszát így semmiképp nem lassítja és nem
buktatja meg: a HTTP kérés már rég visszatért, mire a letöltés elindul.

Egyszerre egy futás van. Ha közben érkezik bélyegzés, utána jön még egy.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from ..config import settings
from ..db import SessionLocal
from ..timeutil import utcnow
from . import packing
from .shoptet import ExportError, fetch_export, parse_export_detailed, scrub

log = logging.getLogger("iroda.export")

MAX_ATTEMPTS = 3
# Az újrapróbálkozások közti szünet. A teljes keret a tűrés (5 perc), ezért
# ha már nem fér bele, inkább feladjuk és megvárjuk a következő bélyegzést.
RETRY_BACKOFF_SECONDS = (30, 60)


def _run_attempt(started_at: datetime, trigger: str, attempts: int) -> packing.ExportOutcome:
    """Egy letöltés + feldolgozás. A hiba már tisztított üzenettel jön."""
    raw = fetch_export(settings.export_url)
    result = parse_export_detailed(raw)
    if result.value_column:
        log.info("Az export értékoszlopa: %s", result.value_column)
    else:
        log.info(
            "Az exportban nem találtam ár oszlopot. Elérhető oszlopok: %s",
            ", ".join(result.columns) or "(nincs)",
        )
    with SessionLocal() as db:
        return packing.store_export(
            db,
            result.orders,
            started_at=started_at,
            trigger=trigger,
            attempts=attempts,
            columns=result.columns,
            value_column=result.value_column,
        )


def _store_failure(message: str, started_at: datetime, trigger: str, attempts: int) -> packing.ExportOutcome:
    with SessionLocal() as db:
        return packing.store_failure(
            db, message, started_at=started_at, trigger=trigger, attempts=attempts
        )


def run_now(trigger: str = "manual") -> packing.ExportOutcome:
    """Egyetlen azonnali futás, válaszra várva. Az admin gomb ezt hívja."""
    if not settings.export_configured:
        raise ExportError(
            "Az EXPORT környezeti változó nincs beállítva, ezért nincs mit letölteni."
        )

    started_at = utcnow()
    try:
        return _run_attempt(started_at, trigger, attempts=1)
    except ExportError as exc:
        return _store_failure(str(exc), started_at, trigger, attempts=1)
    except Exception as exc:  # noqa: BLE001 - nyers hiba soha nem szivároghat ki
        log.exception("Váratlan hiba az export futtatásakor")
        return _store_failure(
            f"Váratlan hiba az export feldolgozásakor: {type(exc).__name__}.",
            started_at,
            trigger,
            attempts=1,
        )


class ExportWorker:
    """Sorban futtatja az exportokat, bélyegzésre ébredve."""

    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._requested_at: datetime | None = None

    # ---- életciklus ----
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="shoptet-export", daemon=True
        )
        self._thread.start()
        if settings.export_configured:
            log.info(
                "Shoptet export szál elindult (késleltetés %d mp, keret %d mp)",
                settings.export_delay_seconds,
                settings.export_deadline_seconds,
            )
        else:
            log.warning(
                "Az EXPORT környezeti változó nincs beállítva – a csomagolási "
                "hatékonyság nem gyűlik. A Hatékonyság fül leírja a teendőt."
            )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    # ---- jelzés ----
    def request(self, requested_at: datetime | None = None) -> None:
        """Bélyegzés után hívjuk. Nem blokkol, és soha nem dob kivételt."""
        try:
            if not settings.export_configured:
                return
            with self._lock:
                if self._requested_at is None:
                    self._requested_at = requested_at or utcnow()
            self._wake.set()
        except Exception:  # noqa: BLE001 - a bélyegzés feldolgozását nem buktathatja el
            log.exception("Nem sikerült exportot kérni")

    def _take_request(self) -> datetime | None:
        with self._lock:
            requested_at, self._requested_at = self._requested_at, None
            return requested_at

    # ---- a szál ----
    def _sleep(self, seconds: float) -> bool:
        """Megszakítható várakozás. False, ha közben leállítottak minket."""
        if seconds <= 0:
            return not self._stop.is_set()
        return not self._stop.wait(seconds)

    def _loop(self) -> None:
        while not self._stop.is_set():
            if not self._wake.wait(timeout=1.0):
                continue
            self._wake.clear()

            requested_at = self._take_request()
            if requested_at is None:
                continue
            try:
                self._run_cycle(requested_at)
            except Exception:  # noqa: BLE001 - a szál soha ne haljon meg
                log.exception("Az export ciklus hibára futott")

    def _run_cycle(self, requested_at: datetime) -> None:
        """Egy bélyegzés kiszolgálása: késleltetés, majd legfeljebb 3 próba.

        A késleltetés és az újrapróbálkozás együtt a tűrésen belül marad. Ha
        addig nem sikerül, feladjuk: egy későn beérkező export rosszabb, mint
        egy kimaradt, mert az időszakok besorolása csúszna el. A következő
        bélyegzés úgyis hoz egy újabb próbát.
        """
        deadline = requested_at + timedelta(seconds=settings.export_deadline_seconds)

        if not self._sleep(settings.export_delay_seconds):
            return

        last_message = "Az export nem futott le."
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self._stop.is_set():
                return
            if utcnow() >= deadline:
                last_message = (
                    f"Az export nem fért bele a {settings.export_deadline_seconds} "
                    f"másodperces keretbe, ezért nem futott le."
                )
                break

            started_at = utcnow()
            try:
                outcome = _run_attempt(started_at, trigger="punch", attempts=attempt)
                if outcome.ok:
                    return
                last_message = outcome.error_message or last_message
            except ExportError as exc:
                last_message = str(exc)
                log.warning("Export próba %d/%d sikertelen: %s", attempt, MAX_ATTEMPTS, scrub(last_message))
            except Exception as exc:  # noqa: BLE001
                last_message = f"Váratlan hiba az export feldolgozásakor: {type(exc).__name__}."
                log.exception("Export próba %d/%d váratlan hibára futott", attempt, MAX_ATTEMPTS)

            if attempt >= MAX_ATTEMPTS:
                break
            backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            if utcnow() + timedelta(seconds=backoff) >= deadline:
                break
            if not self._sleep(backoff):
                return

        _store_failure(last_message, requested_at, trigger="punch", attempts=MAX_ATTEMPTS)


worker = ExportWorker()


def request_export(requested_at: datetime | None = None) -> None:
    """A bélyegzés-feldolgozás ezt hívja. Nem blokkol, nem dob kivételt."""
    worker.request(requested_at)
