"""Export-futások tárolása és a csomagolttá vált rendelések felismerése.

Az export eredménye egy tranzakcióban kerül be, vagy sehogy: félig
feldolgozott export rosszabb, mint egy kimaradt, mert a következő futás már
nem venné észre a különbséget.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    EmployeePackingFlag,
    PackedOrder,
    ShoptetExport,
    ShoptetExportColumns,
    ShoptetOrderState,
)
from ..timeutil import utcnow
from .shoptet import ExportOrder, is_packed_status, scrub

log = logging.getLogger("iroda.packing")

# Miért bizonytalan, hogy melyik időszakban csomagolták.
REASON_ALREADY_PACKED = "eleve_csomagolt"


@dataclass
class ExportOutcome:
    export_id: int
    status: str
    order_count: int = 0
    packed_count: int = 0
    uncertain_count: int = 0
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# --------------------------------------------------------------------------
# Lekérdezések
# --------------------------------------------------------------------------
def last_export(db: Session) -> ShoptetExport | None:
    return db.scalar(select(ShoptetExport).order_by(ShoptetExport.started_at.desc()).limit(1))


def last_successful_export(db: Session) -> ShoptetExport | None:
    return db.scalar(
        select(ShoptetExport)
        .where(ShoptetExport.status == "ok")
        .order_by(ShoptetExport.started_at.desc())
        .limit(1)
    )


def last_export_columns(db: Session) -> ShoptetExportColumns | None:
    """A legutóbbi export oszlopai – ebből mondja meg a felület, hol az ár."""
    return db.scalar(
        select(ShoptetExportColumns)
        .order_by(ShoptetExportColumns.created_at.desc(), ShoptetExportColumns.id.desc())
        .limit(1)
    )


def successful_exports_between(
    db: Session, first_utc: datetime, last_utc: datetime
) -> list[ShoptetExport]:
    """A tartományt lefedő sikeres exportok, eggyel a tartomány eleje előttről.

    Az első időszak kezdetéhez kell az előző export is, különben a tartomány
    első órái kiesnének.
    """
    before = db.scalar(
        select(ShoptetExport)
        .where(ShoptetExport.status == "ok", ShoptetExport.started_at < first_utc)
        .order_by(ShoptetExport.started_at.desc())
        .limit(1)
    )
    inside = list(
        db.scalars(
            select(ShoptetExport)
            .where(
                ShoptetExport.status == "ok",
                ShoptetExport.started_at >= first_utc,
                ShoptetExport.started_at <= last_utc,
            )
            .order_by(ShoptetExport.started_at.asc())
        )
    )
    return ([before] if before is not None else []) + inside


# --------------------------------------------------------------------------
# Tárolás
# --------------------------------------------------------------------------
def store_failure(
    db: Session,
    message: str,
    started_at: datetime,
    trigger: str = "punch",
    attempts: int = 1,
) -> ExportOutcome:
    """Sikertelen futás rögzítése. Az üzenet már tisztított, de még egyszer átfut."""
    row = ShoptetExport(
        started_at=started_at,
        finished_at=utcnow(),
        status="error",
        error_message=scrub(message)[:1000],
        attempts=attempts,
        trigger=trigger,
    )
    db.add(row)
    db.commit()
    log.warning("Shoptet export sikertelen: %s", row.error_message)
    return ExportOutcome(export_id=row.id, status="error", error_message=row.error_message)


def store_export(
    db: Session,
    orders: list[ExportOrder],
    started_at: datetime,
    trigger: str = "punch",
    attempts: int = 1,
    columns: list[str] | None = None,
    value_column: str | None = None,
) -> ExportOutcome:
    """Sikeres export feldolgozása, egyetlen tranzakcióban.

    Az első sikeres export csak kiindulópont: az akkor már csomagolt
    rendelések senkihez nem számítanak, csak az állapotukat jegyezzük fel.
    """
    previous = last_successful_export(db)
    is_baseline = previous is None

    try:
        export = ShoptetExport(
            started_at=started_at,
            finished_at=utcnow(),
            status="ok",
            order_count=len(orders),
            attempts=attempts,
            trigger=trigger,
        )
        db.add(export)
        db.flush()

        if columns:
            db.add(
                ShoptetExportColumns(
                    export_id=export.id,
                    value_column=value_column,
                    columns_seen=",".join(columns)[:4000],
                )
            )

        # A már ismert rendelések egyben, hogy ne soronként kérdezzük le.
        codes = [order.code for order in orders]
        known: dict[str, ShoptetOrderState] = {}
        already_counted: set[str] = set()
        for chunk_start in range(0, len(codes), 500):
            chunk = codes[chunk_start : chunk_start + 500]
            for state in db.scalars(
                select(ShoptetOrderState).where(ShoptetOrderState.order_code.in_(chunk))
            ):
                known[state.order_code] = state
            for code in db.scalars(
                select(PackedOrder.order_code).where(PackedOrder.order_code.in_(chunk))
            ):
                already_counted.add(code)

        packed_count = 0
        uncertain_count = 0

        for order in orders:
            packed_now = is_packed_status(order.status, settings.packed_statuses)
            state = known.get(order.code)
            # Csak az ELSŐ csomagolttá válás számít. Ami a legutóbbi export
            # óta is csomagolt volt, az nem most lett azzá – ilyen a
            # kiindulóponton már csomagolt rendelés is.
            was_packed = state is not None and state.is_packed

            if (
                packed_now
                and not was_packed
                and not is_baseline
                and order.code not in already_counted
            ):
                uncertain_reason = None
                if state is None:
                    # Eleve csomagoltként bukkant fel: csak akkor számít, ha a
                    # leadási dátuma az előző sikeres export utáni.
                    if order.order_date is None or order.order_date <= previous.started_at:
                        uncertain_reason = REASON_ALREADY_PACKED

                db.add(
                    PackedOrder(
                        order_code=order.code,
                        prev_export_id=previous.id,
                        export_id=export.id,
                        item_count=order.item_count,
                        unit_count=order.unit_count,
                        order_value=order.value,
                        order_date=order.order_date,
                        uncertain_reason=uncertain_reason,
                    )
                )
                already_counted.add(order.code)
                packed_count += 1
                if uncertain_reason:
                    uncertain_count += 1

            if state is None:
                db.add(
                    ShoptetOrderState(
                        order_code=order.code,
                        last_status=(order.status or "")[:128],
                        is_packed=packed_now,
                        order_date=order.order_date,
                        first_seen_export_id=export.id,
                        updated_at=utcnow(),
                    )
                )
            else:
                state.last_status = (order.status or "")[:128]
                state.is_packed = packed_now
                if state.order_date is None:
                    state.order_date = order.order_date
                state.updated_at = utcnow()

        db.commit()
    except IntegrityError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    log.info(
        "Shoptet export kész: %d rendelés, %d újonnan csomagolt%s",
        len(orders),
        packed_count,
        " (kiindulópont, nem számít senkihez)" if is_baseline else "",
    )
    return ExportOutcome(
        export_id=export.id,
        status="ok",
        order_count=len(orders),
        packed_count=packed_count,
        uncertain_count=uncertain_count,
    )


# --------------------------------------------------------------------------
# Csomagoló-e a dolgozó
# --------------------------------------------------------------------------
def packer_ids(db: Session) -> set[int]:
    """Azok a dolgozók, akiket KI kell hagyni a párosításból.

    Sor hiányában mindenki csomagoló, ezért csak a kikapcsoltakat tartjuk
    nyilván, és a hívó ebből von ki.
    """
    return set(
        db.scalars(
            select(EmployeePackingFlag.employee_id).where(
                EmployeePackingFlag.is_packer.is_(False)
            )
        )
    )


def is_packer(db: Session, employee_id: int) -> bool:
    row = db.scalar(
        select(EmployeePackingFlag).where(EmployeePackingFlag.employee_id == employee_id)
    )
    return True if row is None else bool(row.is_packer)


def set_packer(db: Session, employee_id: int, value: bool, actor: str = "admin") -> bool:
    """Beállítja, hogy a dolgozó csomagoló-e. A korábbi értéket adja vissza."""
    row = db.scalar(
        select(EmployeePackingFlag).where(EmployeePackingFlag.employee_id == employee_id)
    )
    if row is None:
        before = True
        row = EmployeePackingFlag(employee_id=employee_id, is_packer=value)
        db.add(row)
    else:
        before = bool(row.is_packer)
        row.is_packer = value
    row.updated_at = utcnow()
    row.updated_by = actor
    db.flush()
    return before
