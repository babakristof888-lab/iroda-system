"""Csomagolási hatékonyság: ki mennyi rendelést csomagolt óránként.

Az egység két egymást követő SIKERES export közötti időszak. Ha végig
ugyanazok voltak bent, az időszak ideje és rendelései hozzájuk tartoznak –
ha többen, akkor közös sorba, nem szétosztva.

Azt, hogy egy rendelés kihez tartozik, nem tároljuk: mindig a
`work_sessions`-ből számoljuk. Így egy utólag javított vagy késve érkező
bélyegzés után is magától helyes lesz.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from decimal import ROUND_HALF_UP, Decimal

from ..config import BOUNDARY_TOLERANCE_SECONDS, settings
from ..models import Employee, PackedOrder, ShoptetExport, WorkSession
from ..timeutil import local_date_of, local_range_bounds_utc, utcnow
from .salary import RateResolver
from .packing import packer_ids, successful_exports_between

# Rendelésméret a tételszám (különböző termékek) alapján.
SIZE_SMALL = "kicsi"
SIZE_MEDIUM = "kozepes"
SIZE_LARGE = "nagy"
SIZE_LABELS = {SIZE_SMALL: "kicsi (1–2 tétel)", SIZE_MEDIUM: "közepes (3–9)", SIZE_LARGE: "nagy (10+)"}

# Ennyi óra alatt nem mutatunk óránkénti értéket.
MIN_HOURS_FOR_RATE = 1.0

UNCERTAIN_CHANGED = "valtozott_a_jelenlet"
UNCERTAIN_AUTO_CLOSED = "automatikus_zaras"


def size_bucket(item_count: int) -> str:
    if item_count >= 10:
        return SIZE_LARGE
    if item_count >= 3:
        return SIZE_MEDIUM
    return SIZE_SMALL


# --------------------------------------------------------------------------
# Egy időszak
# --------------------------------------------------------------------------
@dataclass
class Interval:
    start: datetime
    end: datetime
    export_id: int
    employee_ids: tuple[int, ...] = ()
    uncertain_reason: str | None = None
    orders: list[PackedOrder] = field(default_factory=list)

    @property
    def seconds(self) -> int:
        return max(int((self.end - self.start).total_seconds()), 0)

    # A bent lévők óradíja (órabér + rezsi) ebben az időszakban, összesen.
    cost_per_hour: int = 0

    @property
    def uncertain(self) -> bool:
        return self.uncertain_reason is not None

    @property
    def cost(self) -> int:
        """Mennyibe került ez az időszak. Közös munkánál mindenki ideje számít."""
        if self.cost_per_hour <= 0 or self.seconds <= 0:
            return 0
        osszeg = Decimal(self.seconds) * Decimal(self.cost_per_hour) / Decimal(3600)
        return int(osszeg.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _presence(
    db: Session, start: datetime, end: datetime, excluded: set[int]
) -> tuple[tuple[int, ...], str | None]:
    """Kik voltak bent végig a megadott szakaszban, és biztos-e.

    A szakasz a tűréssel szűkített időszak: az export a bélyegzés UTÁN fut,
    ezért a határok közelében nem nézzük, ki volt bent.
    """
    sessions = list(
        db.scalars(
            select(WorkSession).where(
                WorkSession.started_at <= end,
                or_(WorkSession.ended_at.is_(None), WorkSession.ended_at >= start),
            )
        )
    )

    present: set[int] = set()
    changed = False
    for session in sessions:
        if session.employee_id in excluded:
            continue  # nem csomagoló: a párosításnál figyelmen kívül marad
        covers = session.started_at <= start and (
            session.ended_at is None or session.ended_at >= end
        )
        if covers:
            present.add(session.employee_id)
        else:
            changed = True

    if changed:
        return tuple(sorted(present)), UNCERTAIN_CHANGED
    return tuple(sorted(present)), None


def _has_auto_closed_overlap(
    db: Session, start: datetime, end: datetime, excluded: set[int]
) -> bool:
    """Átfed-e az időszakkal automatikusan lezárt munkamenet.

    Nem csak az az időszak bizonytalan, amelyikbe a napzárás pillanata esik:
    egy nyitva felejtett munkamenetnél nem tudjuk, mikor ment el valójában az
    illető, ezért MINDEN olyan időszak bizonytalan, amelyikkel átfed.
    """
    sessions = db.scalars(
        select(WorkSession).where(
            WorkSession.auto_closed.is_(True),
            WorkSession.started_at <= end,
            or_(WorkSession.ended_at.is_(None), WorkSession.ended_at >= start),
        )
    )
    return any(session.employee_id not in excluded for session in sessions)


def build_intervals(db: Session, first: date, last: date) -> list[Interval]:
    """A kért lokális dátumtartományra eső időszakok.

    Egy időszak ahhoz a naphoz tartozik, amelyiken lezárult (vagyis amikor az
    exportja lefutott) – így az órái és a rendelései együtt maradnak.
    """
    first_utc, last_utc = local_range_bounds_utc(first, last)
    exports: list[ShoptetExport] = successful_exports_between(db, first_utc, last_utc)
    if len(exports) < 2:
        return []

    excluded = packer_ids(db)
    tolerance = timedelta(seconds=BOUNDARY_TOLERANCE_SECONDS)
    # Az órabér dolgozónként és naponként oldódik fel az előzményből, ezért
    # egy későbbi emelés nem írja át a régi műszakok költségét.
    rates = RateResolver(db)

    # A csomagolt rendelések időszakonként, egy lekérdezésből.
    export_ids = [export.id for export in exports]
    orders_by_export: dict[int, list[PackedOrder]] = {}
    for order in db.scalars(select(PackedOrder).where(PackedOrder.export_id.in_(export_ids))):
        orders_by_export.setdefault(order.export_id, []).append(order)

    intervals: list[Interval] = []
    for previous, current in zip(exports, exports[1:]):
        if not (first_utc <= current.started_at <= last_utc):
            continue

        start, end = previous.started_at, current.started_at
        core_start, core_end = start + tolerance, end - tolerance
        if core_start >= core_end:
            # Két export túl közel: a középpontot nézzük.
            middle = start + (end - start) / 2
            core_start = core_end = middle

        employee_ids, reason = _presence(db, core_start, core_end, excluded)
        if reason is None and _has_auto_closed_overlap(db, start, end, excluded):
            reason = UNCERTAIN_AUTO_CLOSED

        napi_datum = local_date_of(start)
        ora_dij = sum(
            rates.resolve(employee_id, napi_datum)[0] + settings.overhead_huf_per_hour
            for employee_id in employee_ids
        )

        intervals.append(
            Interval(
                start=start,
                end=end,
                export_id=current.id,
                employee_ids=employee_ids,
                uncertain_reason=reason,
                orders=orders_by_export.get(current.id, []),
                cost_per_hour=ora_dij,
            )
        )
    return intervals


# --------------------------------------------------------------------------
# Összesített sorok
# --------------------------------------------------------------------------
@dataclass
class OrderDetail:
    order_code: str
    interval_end: datetime
    item_count: int
    unit_count: int
    uncertain_reason: str | None
    order_value: float | None = None


@dataclass
class EfficiencyRow:
    """Egy sor: egy ember, egy együtt dolgozó csoport, vagy egy külön eset."""

    key: str
    kind: str  # "individual" | "shared" | "nobody" | "uncertain"
    employee_ids: tuple[int, ...] = ()
    names: list[str] = field(default_factory=list)
    seconds: int = 0
    interval_count: int = 0
    orders: int = 0
    items: int = 0
    units: int = 0
    sizes: dict[str, int] = field(default_factory=dict)
    details: list[OrderDetail] = field(default_factory=list)
    intervals: list[Interval] = field(default_factory=list)
    cost: int = 0
    # A csomagok összértéke, ha az export tartalmaz árat. None, ha nincs:
    # ilyenkor bevételt nem mutatunk, csak költséget.
    revenue: float | None = None

    @property
    def label(self) -> str:
        if self.kind == "nobody":
            return "Senki nem volt bent"
        if self.kind == "uncertain":
            return "Bizonytalan időszakok"
        return " + ".join(self.names) if self.names else "?"

    @property
    def hours(self) -> float:
        return round(self.seconds / 3600, 2)

    @property
    def people(self) -> int:
        return max(len(self.employee_ids), 1)

    @property
    def enough_data(self) -> bool:
        """1 óránál kevesebb adatnál nincs értelme óránkénti értéket mutatni."""
        return self.seconds / 3600 >= MIN_HOURS_FOR_RATE

    def _per_hour(self, value: int) -> float | None:
        if not self.enough_data:
            return None
        return round(value / (self.seconds / 3600), 2)

    @property
    def orders_per_hour(self) -> float | None:
        return self._per_hour(self.orders)

    @property
    def items_per_hour(self) -> float | None:
        return self._per_hour(self.items)

    @property
    def units_per_hour(self) -> float | None:
        return self._per_hour(self.units)

    @property
    def orders_per_hour_per_person(self) -> float | None:
        value = self.orders_per_hour
        return None if value is None else round(value / self.people, 2)

    def size_share(self, bucket: str) -> float:
        return round(self.sizes.get(bucket, 0) / self.orders * 100, 1) if self.orders else 0.0

    # ---- hatékonysági hányados ----
    @property
    def points(self) -> int:
        """Munkapont: a három mérőszám súlyozott összege.

        Nyersen nem adhatók össze, mert más nagyságrendűek. Egy csomag
        elindítása a legdrágább, egy új terméksor közepesen, egy további
        darab ugyanabból alig kerül munkába – ezt fejezik ki a súlyok.
        """
        return (
            self.orders * settings.points_per_order
            + self.items * settings.points_per_item
            + self.units * settings.points_per_unit
        )

    @property
    def points_per_hour(self) -> float | None:
        """A hatékonysági hányados. Ez az egy szám hasonlítható össze."""
        return self._per_hour(self.points)

    # ---- pénz ----
    @property
    def has_revenue(self) -> bool:
        return self.revenue is not None

    @property
    def profit(self) -> int | None:
        """Bevétel mínusz költség. None, ha nincs ár az exportban."""
        if self.revenue is None:
            return None
        return int(
            Decimal(str(self.revenue)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        ) - self.cost

    @property
    def revenue_rounded(self) -> int | None:
        if self.revenue is None:
            return None
        return int(Decimal(str(self.revenue)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    @property
    def cost_per_order(self) -> int | None:
        """Mennyibe került egy csomag. Ez ár nélkül is számolható."""
        if not self.orders:
            return None
        return int(
            (Decimal(self.cost) / Decimal(self.orders)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

    @property
    def profit_per_person(self) -> int | None:
        value = self.profit
        return None if value is None else int(round(value / self.people))


def _row_key(interval: Interval) -> tuple[str, str]:
    if interval.uncertain:
        return "uncertain", "uncertain"
    if not interval.employee_ids:
        return "nobody", "nobody"
    key = "+".join(str(employee_id) for employee_id in interval.employee_ids)
    return key, ("individual" if len(interval.employee_ids) == 1 else "shared")


def summarize(db: Session, intervals: list[Interval]) -> list[EfficiencyRow]:
    """Időszakokból sorok. Az egyéni és a közös munka külön sorba kerül."""
    names: dict[int, str] = {
        employee.id: employee.name for employee in db.scalars(select(Employee))
    }

    rows: dict[str, EfficiencyRow] = {}
    for interval in intervals:
        key, kind = _row_key(interval)
        row = rows.get(key)
        if row is None:
            employee_ids = () if kind in ("nobody", "uncertain") else interval.employee_ids
            row = rows[key] = EfficiencyRow(
                key=key,
                kind=kind,
                employee_ids=employee_ids,
                names=[names.get(employee_id, "?") for employee_id in employee_ids],
            )
        row.seconds += interval.seconds
        row.interval_count += 1
        row.cost += interval.cost
        row.intervals.append(interval)

        for order in interval.orders:
            # Az eleve csomagoltként felbukkant rendelés nem köthető
            # időszakhoz, ezért a bizonytalan sorba megy akkor is, ha maga az
            # időszak egyébként egyértelmű lenne.
            target = row
            if order.uncertain_reason and kind != "uncertain":
                target = rows.setdefault(
                    "uncertain", EfficiencyRow(key="uncertain", kind="uncertain")
                )
            target.orders += 1
            target.items += order.item_count
            target.units += order.unit_count
            if order.order_value is not None:
                target.revenue = (target.revenue or 0.0) + order.order_value
            bucket = size_bucket(order.item_count)
            target.sizes[bucket] = target.sizes.get(bucket, 0) + 1
            target.details.append(
                OrderDetail(
                    order_code=order.order_code,
                    interval_end=interval.end,
                    item_count=order.item_count,
                    unit_count=order.unit_count,
                    uncertain_reason=order.uncertain_reason,
                    order_value=order.order_value,
                )
            )

    order_of_kind = {"individual": 0, "shared": 1, "nobody": 2, "uncertain": 3}
    return sorted(
        rows.values(),
        key=lambda row: (order_of_kind.get(row.kind, 9), -row.seconds, row.label),
    )


@dataclass
class ShiftGroup:
    """Egy műszak (lokális nap) sorai.

    Az időszak ahhoz a naphoz tartozik, amelyiken lezárult – ugyanaz a
    szabály, mint a heti/havi nézetben, így a kettő mindig összeadódik.
    """

    local_date: date
    rows: list[EfficiencyRow] = field(default_factory=list)

    @property
    def counted(self) -> list[EfficiencyRow]:
        return [row for row in self.rows if row.kind in ("individual", "shared")]

    @property
    def extra(self) -> list[EfficiencyRow]:
        return [row for row in self.rows if row.kind in ("nobody", "uncertain")]

    @property
    def seconds(self) -> int:
        return sum(row.seconds for row in self.counted)

    @property
    def hours(self) -> float:
        return round(self.seconds / 3600, 2)

    @property
    def orders(self) -> int:
        return sum(row.orders for row in self.counted)

    @property
    def cost(self) -> int:
        return sum(row.cost for row in self.counted)

    @property
    def revenue(self) -> int | None:
        ertekek = [row.revenue_rounded for row in self.counted if row.revenue is not None]
        return sum(ertekek) if ertekek else None

    @property
    def profit(self) -> int | None:
        bevetel = self.revenue
        return None if bevetel is None else bevetel - self.cost


def group_by_shift(db: Session, intervals: list[Interval]) -> list[ShiftGroup]:
    """Napi bontás: minden nap a saját soraival."""
    naponkent: dict[date, list[Interval]] = {}
    for interval in intervals:
        naponkent.setdefault(local_date_of(interval.end), []).append(interval)

    return [
        ShiftGroup(local_date=nap, rows=summarize(db, naponkent[nap]))
        for nap in sorted(naponkent, reverse=True)
    ]


@dataclass
class EfficiencySummary:
    rows: list[EfficiencyRow] = field(default_factory=list)
    shifts: list[ShiftGroup] = field(default_factory=list)

    @property
    def counted(self) -> list[EfficiencyRow]:
        """Az átlagokba beleszámító sorok."""
        return [row for row in self.rows if row.kind in ("individual", "shared")]

    @property
    def extra(self) -> list[EfficiencyRow]:
        return [row for row in self.rows if row.kind in ("nobody", "uncertain")]

    @property
    def total_seconds(self) -> int:
        return sum(row.seconds for row in self.counted)

    @property
    def total_orders(self) -> int:
        return sum(row.orders for row in self.counted)

    @property
    def total_hours(self) -> float:
        return round(self.total_seconds / 3600, 2)

    @property
    def total_cost(self) -> int:
        return sum(row.cost for row in self.counted)

    @property
    def total_revenue(self) -> int | None:
        ertekek = [row.revenue_rounded for row in self.counted if row.revenue is not None]
        return sum(ertekek) if ertekek else None

    @property
    def total_profit(self) -> int | None:
        bevetel = self.total_revenue
        return None if bevetel is None else bevetel - self.total_cost

    @property
    def has_revenue(self) -> bool:
        return self.total_revenue is not None


def efficiency_for(db: Session, first: date, last: date) -> EfficiencySummary:
    intervals = build_intervals(db, first, last)
    return EfficiencySummary(
        rows=summarize(db, intervals), shifts=group_by_shift(db, intervals)
    )


# --------------------------------------------------------------------------
# Fejléc-adatok
# --------------------------------------------------------------------------
def who_is_in_now(db: Session) -> list[dict]:
    """Ki van bent most, és mióta. A nem csomagolók is látszanak, jelölve."""
    excluded = packer_ids(db)
    now = utcnow()
    query = (
        select(WorkSession, Employee)
        .join(Employee, Employee.id == WorkSession.employee_id)
        .where(WorkSession.ended_at.is_(None))
        .order_by(WorkSession.started_at.asc())
    )
    return [
        {
            "employee_id": employee.id,
            "name": employee.name,
            "started_at": session.started_at,
            "seconds": max(int((now - session.started_at).total_seconds()), 0),
            "is_packer": employee.id not in excluded,
        }
        for session, employee in db.execute(query).all()
    ]
