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

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from decimal import ROUND_HALF_UP, Decimal

from ..config import BOUNDARY_TOLERANCE_SECONDS, settings
from ..models import Employee, PackedOrder, ShoptetExport, ShoptetOrderState, WorkSession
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


def build_interval(
    db: Session,
    previous: ShoptetExport,
    current: ShoptetExport,
    excluded: set[int] | None = None,
    rates: RateResolver | None = None,
    orders: list[PackedOrder] | None = None,
) -> Interval:
    """Egy időszak két egymást követő sikeres export között.

    Egy helyen van, hogy a kimutatás és a csomagkereső pontosan ugyanazt
    számolja – két külön megvalósítás előbb-utóbb elcsúszna egymástól.
    """
    excluded = packer_ids(db) if excluded is None else excluded
    rates = RateResolver(db) if rates is None else rates
    tolerance = timedelta(seconds=BOUNDARY_TOLERANCE_SECONDS)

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

    return Interval(
        start=start,
        end=end,
        export_id=current.id,
        employee_ids=employee_ids,
        uncertain_reason=reason,
        orders=orders or [],
        cost_per_hour=ora_dij,
    )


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
        intervals.append(
            build_interval(
                db,
                previous,
                current,
                excluded=excluded,
                rates=rates,
                orders=orders_by_export.get(current.id, []),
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


# --------------------------------------------------------------------------
# Csomagkereső: ki csomagolta ezt a rendelést?
# --------------------------------------------------------------------------
LOOKUP_PACKED = "packed"
LOOKUP_UNCERTAIN = "uncertain"
LOOKUP_NOBODY = "nobody"
LOOKUP_BASELINE = "baseline"
LOOKUP_NOT_PACKED = "not_packed"
LOOKUP_UNKNOWN = "unknown"


@dataclass
class OrderLookup:
    """Egy keresett rendelés: mikor lett csomagolt, és ki volt akkor bent."""

    query: str
    status: str = LOOKUP_UNKNOWN
    order_code: str | None = None
    packed_day: date | None = None
    interval: Interval | None = None
    names: list[str] = field(default_factory=list)
    item_count: int | None = None
    unit_count: int | None = None
    order_value: float | None = None
    uncertain_reason: str | None = None
    last_status: str | None = None
    order_date: datetime | None = None
    suggestions: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return self.status != LOOKUP_UNKNOWN

    @property
    def who(self) -> str:
        return " + ".join(self.names) if self.names else ""


def lookup_order(db: Session, query: str) -> OrderLookup:
    """Megkeresi, melyik napon és kik csomagolták a megadott rendelést.

    A választ mindig a work_sessions-ből számoljuk, nem tárolt hozzárendelésből,
    ezért egy utólag javított bélyegzés után ez a keresés is magától helyes lesz.
    """
    kereses = (query or "").strip()
    eredmeny = OrderLookup(query=kereses)
    if not kereses:
        return eredmeny

    # Pontos egyezés, kis/nagybetűtől függetlenül.
    packed = db.scalar(
        select(PackedOrder).where(func.lower(PackedOrder.order_code) == kereses.lower())
    )
    state = db.scalar(
        select(ShoptetOrderState).where(
            func.lower(ShoptetOrderState.order_code) == kereses.lower()
        )
    )

    if packed is None and state is None:
        # Nincs pontos találat: ajánljunk hasonlókat, hogy ne kelljen találgatni.
        eredmeny.suggestions = list(
            db.scalars(
                select(ShoptetOrderState.order_code)
                .where(ShoptetOrderState.order_code.ilike(f"%{kereses}%"))
                .order_by(ShoptetOrderState.order_code)
                .limit(8)
            )
        )
        return eredmeny

    if state is not None:
        eredmeny.order_code = state.order_code
        eredmeny.last_status = state.last_status
        eredmeny.order_date = state.order_date

    if packed is None:
        # Ismerjük a rendelést, de még nem vált csomagolttá a mérés alatt.
        eredmeny.status = LOOKUP_NOT_PACKED
        return eredmeny

    eredmeny.order_code = packed.order_code
    eredmeny.item_count = packed.item_count
    eredmeny.unit_count = packed.unit_count
    eredmeny.order_value = packed.order_value
    eredmeny.uncertain_reason = packed.uncertain_reason
    if eredmeny.order_date is None:
        eredmeny.order_date = packed.order_date

    current = db.get(ShoptetExport, packed.export_id)
    previous = (
        db.get(ShoptetExport, packed.prev_export_id)
        if packed.prev_export_id is not None
        else None
    )
    if current is None or previous is None:
        # Kiindulóponthoz tartozó sor: nincs előző export, nincs időszak.
        eredmeny.status = LOOKUP_BASELINE
        return eredmeny

    eredmeny.packed_day = local_date_of(current.started_at)
    interval = build_interval(db, previous, current)
    eredmeny.interval = interval

    nevek = {
        employee.id: employee.name
        for employee in db.scalars(
            select(Employee).where(Employee.id.in_(interval.employee_ids or [0]))
        )
    }
    eredmeny.names = [nevek.get(azonosito, "?") for azonosito in interval.employee_ids]

    if packed.uncertain_reason:
        # Eleve csomagoltként bukkant fel: nem köthető biztosan időszakhoz.
        eredmeny.status = LOOKUP_UNCERTAIN
    elif interval.uncertain:
        eredmeny.status = LOOKUP_UNCERTAIN
        eredmeny.uncertain_reason = interval.uncertain_reason
    elif not interval.employee_ids:
        eredmeny.status = LOOKUP_NOBODY
    else:
        eredmeny.status = LOOKUP_PACKED

    return eredmeny


# --------------------------------------------------------------------------
# Egy nap részletesen
# --------------------------------------------------------------------------
@dataclass
class DaySession:
    """Egy munkamenet azon a napon, a felületen megjeleníthető formában."""

    employee_id: int
    name: str
    started_at: datetime
    ended_at: datetime | None
    seconds: int
    auto_closed: bool
    is_packer: bool

    @property
    def still_open(self) -> bool:
        return self.ended_at is None


@dataclass
class DayDetail:
    """Egy konkrét nap: ki volt bent, mit csomagoltak, milyen sorokban."""

    day: date
    rows: list[EfficiencyRow] = field(default_factory=list)
    sessions: list[DaySession] = field(default_factory=list)
    interval_count: int = 0
    export_count: int = 0

    @property
    def counted(self) -> list[EfficiencyRow]:
        return [row for row in self.rows if row.kind in ("individual", "shared")]

    @property
    def extra(self) -> list[EfficiencyRow]:
        return [row for row in self.rows if row.kind in ("nobody", "uncertain")]

    @property
    def orders(self) -> int:
        return sum(row.orders for row in self.rows)

    @property
    def seconds(self) -> int:
        return sum(row.seconds for row in self.counted)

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

    @property
    def has_data(self) -> bool:
        return bool(self.rows or self.sessions)


def parse_day(raw: str | None) -> date | None:
    """A felületről érkező nap. Hibás bemenetnél None."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def day_detail(db: Session, day: date) -> DayDetail:
    """Egy nap teljes képe, a kiválasztott hét/hónap szűrőtől függetlenül.

    A munkameneteket akkor is felsoroljuk, ha aznap nem futott export – abból
    derül ki, hogy valaki bent volt, csak nincs mihez kötni a csomagokat.
    """
    intervals = build_intervals(db, day, day)
    reszletek = DayDetail(
        day=day,
        rows=summarize(db, intervals),
        interval_count=len(intervals),
        export_count=len({interval.export_id for interval in intervals}),
    )

    start_utc, end_utc = local_range_bounds_utc(day, day)
    excluded = packer_ids(db)
    now = utcnow()

    query = (
        select(WorkSession, Employee)
        .join(Employee, Employee.id == WorkSession.employee_id)
        .where(
            WorkSession.started_at < end_utc,
            or_(WorkSession.ended_at.is_(None), WorkSession.ended_at >= start_utc),
        )
        .order_by(WorkSession.started_at.asc())
    )
    for session, employee in db.execute(query).all():
        vege = session.ended_at
        reszletek.sessions.append(
            DaySession(
                employee_id=employee.id,
                name=employee.name,
                started_at=session.started_at,
                ended_at=vege,
                seconds=max(int(((vege or now) - session.started_at).total_seconds()), 0),
                auto_closed=bool(session.auto_closed),
                is_packer=employee.id not in excluded,
            )
        )
    return reszletek
