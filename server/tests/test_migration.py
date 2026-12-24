"""Induláskori migráció: a meglévő táblákból hiányzó oszlopok pótlása.

Ez a teszt egy valódi éles hibára íródott. A PR #5 létrehozta a
packed_orders táblát, a PR #6 hozzáadott egy order_value oszlopot a
modellhez – de a create_all meglévő táblához nem ad oszlopot, így az éles
adatbázisban hiányzott, és minden lekérdezés 500-zal elszállt.
"""

from __future__ import annotations

import logging

from sqlalchemy import Column, Integer, String, Table, select

from app.db import SessionLocal, add_missing_columns, add_missing_indexes, engine, init_db
from app.models import Base, PackedOrder, ShoptetExport
from app.timeutil import utcnow


def _oszlopok(tabla: str) -> list[str]:
    with engine.connect() as conn:
        return [sor[1] for sor in conn.exec_driver_sql(f"PRAGMA table_info({tabla})")]


def _ejtsd_az_oszlopot(tabla: str, oszlop: str) -> None:
    """A régi séma visszaállítása: az oszlop eltávolítása a valódi tábláról."""
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {tabla} DROP COLUMN {oszlop}")


def test_a_hianyzo_oszlop_potlodik_es_az_adat_megmarad():
    """A konkrét éles eset: packed_orders order_value nélkül."""
    with SessionLocal() as db:
        db.add(ShoptetExport(id=1, started_at=utcnow(), status="ok"))
        db.commit()

    _ejtsd_az_oszlopot("packed_orders", "order_value")
    assert "order_value" not in _oszlopok("packed_orders")

    # Adat a régi sémával, ahogy élesben is volt.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO packed_orders (order_code,export_id,item_count,unit_count,created_at) "
            "VALUES ('R-101',1,2,5,'2026-12-01 08:00:00')"
        )

    # Enélkül minden packed_orders-t olvasó oldal 500-at adna.
    try:
        with SessionLocal() as db:
            db.scalars(select(PackedOrder)).all()
        raise AssertionError("a hiányzó oszlopnak hibát kellett volna okoznia")
    except Exception as exc:
        assert "order_value" in str(exc)

    assert add_missing_columns() == ["packed_orders.order_value"]

    assert "order_value" in _oszlopok("packed_orders")
    with SessionLocal() as db:
        sorok = db.scalars(select(PackedOrder)).all()
    assert len(sorok) == 1
    assert sorok[0].order_code == "R-101"
    assert sorok[0].item_count == 2 and sorok[0].unit_count == 5
    assert sorok[0].order_value is None


def test_a_potlas_idempotens():
    assert add_missing_columns() == []
    assert add_missing_columns() == []


def test_init_db_vegigviszi_a_potlast():
    _ejtsd_az_oszlopot("packed_orders", "order_value")
    init_db()
    assert "order_value" in _oszlopok("packed_orders")


def test_a_hianyzo_index_is_potlodik():
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_packed_orders_export")

    assert "ix_packed_orders_export" in add_missing_indexes()

    with engine.connect() as conn:
        indexek = [
            sor[1] for sor in conn.exec_driver_sql("PRAGMA index_list(packed_orders)")
        ]
    assert "ix_packed_orders_export" in indexek


def test_a_nem_potolhato_oszlop_naplozodik_de_nem_all_meg(caplog):
    """NOT NULL alapérték nélkül nem adható hozzá – ezt jelezni kell."""
    proba = Table(
        "migracio_proba",
        Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("regi", String(16)),
    )
    try:
        proba.create(bind=engine)
        # A modell mostantól egy NOT NULL oszlopot is vár, alapérték nélkül.
        proba.append_column(Column("kotelezo", String(16), nullable=False))

        with caplog.at_level(logging.ERROR):
            potolt = add_missing_columns()

        assert "migracio_proba.kotelezo" not in potolt
        assert "kotelezo" in caplog.text
        assert "Kézi beavatkozás" in caplog.text
    finally:
        proba.drop(bind=engine, checkfirst=True)
        Base.metadata.remove(proba)


def test_a_teljesen_hianyzo_tablat_a_create_all_hozza_letre():
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE packed_orders")

    init_db()

    with engine.connect() as conn:
        tablak = [
            sor[0]
            for sor in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        ]
    assert "packed_orders" in tablak
    assert "order_value" in _oszlopok("packed_orders")


def test_a_hatekonysag_oldal_mukodik_a_potlas_utan(admin):
    """Végponttól végpontig: a régi sémával induló app kiszolgálja az oldalt."""
    _ejtsd_az_oszlopot("packed_orders", "order_value")
    init_db()

    valasz = admin.get("/efficiency")
    assert valasz.status_code == 200
    assert "Hatékonyság" in valasz.text


def test_minden_modellmezo_megvan_a_semaban():
    """Őrszem: ha valaki új oszlopot vesz fel, ez a teszt is figyeli."""
    init_db()
    hianyzo = []
    for tabla in Base.metadata.sorted_tables:
        meglevo = set(_oszlopok(tabla.name))
        for oszlop in tabla.columns:
            if oszlop.name not in meglevo:
                hianyzo.append(f"{tabla.name}.{oszlop.name}")
    assert hianyzo == []
