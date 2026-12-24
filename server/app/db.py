"""Adatbázis-kapcsolat (SQLite, WAL módban).

Nincs Postgres és nincs `DATABASE_URL`: a Railway service-en egy perzisztens
volume van a `/data` mountponton, az adatbázis egyetlen fájl azon belül.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import settings
from .models import Base

log = logging.getLogger("iroda.db")


class StorageError(RuntimeError):
    """Az adatbázis helye nem használható. Érthető üzenettel, nem nyers sqlite3 hibával."""


def _sqlite_url(db_path: str) -> str:
    if db_path == ":memory:":
        return "sqlite://"
    return f"sqlite:///{os.path.abspath(db_path)}"


def ensure_storage(db_path: str | None = None) -> None:
    """Ellenőrzi, hogy az adatbázis mappája létezik-e és írható-e.

    Ez fut le legelőször induláskor, hogy a logban ne egy
    `sqlite3.OperationalError: unable to open database file` álljon, hanem az,
    hogy pontosan mi a teendő.
    """
    db_path = db_path or settings.db_path
    if db_path == ":memory:":
        return

    directory = os.path.dirname(os.path.abspath(db_path)) or "."
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise StorageError(
            f"Az adatbázis mappája nem hozható létre: {directory} ({exc.strerror}). "
            f"A DB_PATH értéke jelenleg '{db_path}'. Railway-en a service-hez "
            f"csatolt persistent volume mountpointja legyen /data, a DB_PATH pedig "
            f"/data/iroda.db. Lokális fejlesztéshez állítsd DB_PATH=./dev.db értékre."
        ) from exc

    if not os.access(directory, os.W_OK):
        raise StorageError(
            f"Az adatbázis mappája létezik, de nem írható: {directory}. "
            f"Railway-en ez általában azt jelenti, hogy a volume nincs a service-hez "
            f"csatolva, vagy nem a /data mountpointra van kötve. Ellenőrizd a "
            f"service Volumes fülét, majd indítsd újra a deploymentet."
        )

    if os.path.exists(db_path) and not os.access(db_path, os.W_OK):
        raise StorageError(
            f"Az adatbázis fájl létezik, de nem írható: {db_path}. "
            f"Ellenőrizd a volume jogosultságait."
        )


def _create_engine(db_path: str) -> Engine:
    engine = create_engine(
        _sqlite_url(db_path),
        connect_args={"check_same_thread": False, "timeout": 30},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            # WAL: az olvasók (admin felület) nem blokkolják az írókat (gateway).
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return engine


engine: Engine = _create_engine(settings.db_path)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


# Ha az induláskori előkészítés elbukik, itt marad az emberi nyelvű ok, és a
# healthcheck ezt jelenti vissza – nem egy nyers sqlite3 hibát.
startup_error: str | None = None


def _literal_default(column) -> str | None:
    """Egy ALTER TABLE-be írható konstans alapérték, ha van ilyen."""
    for forras in (column.server_default, column.default):
        if forras is None:
            continue
        ertek = getattr(forras, "arg", None)
        if ertek is None or callable(ertek):
            continue
        if isinstance(ertek, bool):
            return "1" if ertek else "0"
        if isinstance(ertek, (int, float)):
            return str(ertek)
        if isinstance(ertek, str):
            maszkolt = ertek.replace("'", "''")
            return f"'{maszkolt}'"
    return None


def add_missing_columns() -> list[str]:
    """Pótolja a meglévő táblákból hiányzó oszlopokat.

    A `create_all` csak hiányzó TÁBLÁT hoz létre – meglévőhöz nem ad oszlopot.
    Emiatt egy új modellmező csendben hiányzik az éles adatbázisból, és minden
    lekérdezés elhasal rajta. Ezért induláskor összevetjük a modellt a valódi
    sémával, és `ALTER TABLE ... ADD COLUMN`-nal pótoljuk, ami pótolható.

    Amit nem lehet biztonságosan hozzáadni (NOT NULL alapérték nélkül, vagy
    UNIQUE oszlop), azt nem erőltetjük: hangosan naplózzuk, hogy kiderüljön,
    kézi beavatkozás kell.
    """
    inspector = inspect(engine)
    letezo_tablak = set(inspector.get_table_names())
    hozzaadott: list[str] = []

    with engine.begin() as conn:
        for tabla in Base.metadata.sorted_tables:
            if tabla.name not in letezo_tablak:
                continue  # ezt a create_all hozza létre, teljes sémával

            meglevo = {oszlop["name"] for oszlop in inspector.get_columns(tabla.name)}
            for oszlop in tabla.columns:
                if oszlop.name in meglevo:
                    continue

                tipus = oszlop.type.compile(dialect=engine.dialect)
                alap = _literal_default(oszlop)

                if oszlop.unique or oszlop.primary_key:
                    log.error(
                        "A(z) %s.%s oszlop hiányzik, és UNIQUE/PK lévén nem adható "
                        "hozzá utólag. Kézi beavatkozás kell.",
                        tabla.name,
                        oszlop.name,
                    )
                    continue

                if not oszlop.nullable and alap is None:
                    log.error(
                        "A(z) %s.%s oszlop hiányzik, és NOT NULL alapérték nélkül "
                        "nem adható hozzá utólag. Kézi beavatkozás kell.",
                        tabla.name,
                        oszlop.name,
                    )
                    continue

                ddl = f"ALTER TABLE {tabla.name} ADD COLUMN {oszlop.name} {tipus}"
                if not oszlop.nullable:
                    ddl += f" NOT NULL DEFAULT {alap}"
                elif alap is not None:
                    ddl += f" DEFAULT {alap}"

                conn.exec_driver_sql(ddl)
                hozzaadott.append(f"{tabla.name}.{oszlop.name}")
                log.warning("Hiányzó oszlop pótolva: %s.%s", tabla.name, oszlop.name)

    return hozzaadott


def add_missing_indexes() -> list[str]:
    """Pótolja a meglévő táblákról hiányzó indexeket.

    Ugyanaz a rés, mint az oszlopoknál: a create_all meglévő táblához nem ad
    indexet sem. Index hiányában nincs hiba, csak lassulás – de jobb pótolni.
    """
    inspector = inspect(engine)
    letezo_tablak = set(inspector.get_table_names())
    hozzaadott: list[str] = []

    for tabla in Base.metadata.sorted_tables:
        if tabla.name not in letezo_tablak:
            continue
        meglevo = {index["name"] for index in inspector.get_indexes(tabla.name)}
        for index in tabla.indexes:
            if index.name in meglevo:
                continue
            try:
                index.create(bind=engine)
                hozzaadott.append(index.name)
                log.warning("Hiányzó index pótolva: %s", index.name)
            except Exception:  # noqa: BLE001 - index hiánya nem állíthatja meg az appot
                log.exception("A(z) %s index nem hozható létre", index.name)
    return hozzaadott


def init_db() -> None:
    """Induláskori migráció: táblák, majd a hiányzó oszlopok és indexek."""
    global startup_error
    ensure_storage()
    Base.metadata.create_all(bind=engine)
    add_missing_columns()
    add_missing_indexes()
    with engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
    startup_error = None
    log.info("Adatbázis kész: %s (journal_mode=%s)", settings.db_path, mode)


def set_startup_error(message: str) -> None:
    global startup_error
    startup_error = message


def check_db() -> bool:
    """Healthcheckhez: tényleg elérhető-e az adatbázis."""
    if startup_error:
        return False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:  # pragma: no cover - csak hibás környezetben fut
        log.exception("Az adatbázis nem elérhető")
        return False


def get_db() -> Iterator[Session]:
    """FastAPI dependency: kérésenként egy session, végén garantált lezárás."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
