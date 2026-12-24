"""Csomagolási hatékonyság: ki mennyit csomagolt, és mikor nem tudjuk.

Minden eset kitalált adattal, hálózat nélkül: a Shoptet-export helyett
közvetlenül a feldolgozott rendeléseket adjuk át a tárolásnak.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import PackedOrder, WorkSession
from app.services import efficiency as eff
from app.services import packing
from app.services.shoptet import ExportItem, ExportOrder
from app.timeutil import parse_iso_to_utc, utcnow
from conftest import make_employee, punch_event
from test_salary import make_session

NAP = "2026-12-01"


@pytest.fixture
def allit_beallitas():
    """A Settings fagyasztott dataclass, ezért object.__setattr__-rel írjuk."""
    from app.config import settings

    eredeti: list[tuple[str, object]] = []

    def beallit(nev: str, ertek: object) -> None:
        eredeti.append((nev, getattr(settings, nev)))
        object.__setattr__(settings, nev, ertek)

    try:
        yield beallit
    finally:
        for nev, ertek in reversed(eredeti):
            object.__setattr__(settings, nev, ertek)


# --------------------------------------------------------------------------
# Segédek
# --------------------------------------------------------------------------
class Shop:
    """A Shoptet pillanatnyi állapota: minden export az egészet tartalmazza."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}

    def add(self, code: str, leadva: str, status: str = "Új", tetel: int = 1, darab: int = 1):
        self.orders[code] = {
            "status": status,
            "date": parse_iso_to_utc(leadva),
            "tetel": tetel,
            "darab": darab,
        }
        return self

    def set_status(self, code: str, status: str):
        self.orders[code]["status"] = status
        return self

    def pack(self, code: str):
        return self.set_status(code, "Csomagolva")

    def snapshot(self) -> list[ExportOrder]:
        eredmeny = []
        for code, adat in self.orders.items():
            darabok = adat["darab"]
            tetelek = adat["tetel"]
            # A darabszámot elosztjuk a tételek között, az elsőre a maradékkal.
            items = [
                ExportItem(
                    item_code=f"{code}-T{index}",
                    item_name=f"Termék {index}",
                    amount=(darabok - (tetelek - 1)) if index == 0 else 1,
                )
                for index in range(tetelek)
            ]
            eredmeny.append(
                ExportOrder(
                    code=code, status=adat["status"], order_date=adat["date"], items=items
                )
            )
        return eredmeny


def export_at(ts_local: str, shop: Shop) -> int:
    """Sikeres export rögzítése a megadott időpontban."""
    with SessionLocal() as db:
        return packing.store_export(
            db, shop.snapshot(), started_at=parse_iso_to_utc(ts_local)
        ).export_id


def failed_export_at(ts_local: str, uzenet: str = "Az export HTTP 500 hibát adott.") -> int:
    with SessionLocal() as db:
        return packing.store_failure(db, uzenet, started_at=parse_iso_to_utc(ts_local)).export_id


def sorok(elso: date = date(2026, 12, 1), utolso: date | None = None) -> dict[str, eff.EfficiencyRow]:
    with SessionLocal() as db:
        osszegzes = eff.efficiency_for(db, elso, utolso or elso)
    return {sor.label: sor for sor in osszegzes.rows}


def ora(sor: eff.EfficiencyRow) -> float:
    return round(sor.seconds / 3600, 2)


# --------------------------------------------------------------------------
# A prompt alapesete
# --------------------------------------------------------------------------
def test_nimrod_dani_pelda():
    """Nimród 15:00 be, Dani 16:00 be, Dani 18:00 ki, Nimród 19:00 ki.

    A 15–16 és a 18–19 óra közötti rendelések és órák Nimródéi, a 16–18 óra
    közöttiek a "Nimród + Dani" soré. A közös munka egyikük egyéni sorába
    sem számít bele.
    """
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_employee(name="Dani", code="E002", uid="BBBB2222")

    make_session(nimrod, f"{NAP}T15:00:00+01:00", f"{NAP}T19:00:00+01:00")
    make_session(2, f"{NAP}T16:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop()
    shop.add("A1", f"{NAP}T14:30:00+01:00").add("B1", f"{NAP}T15:30:00+01:00")
    shop.add("B2", f"{NAP}T15:40:00+01:00").add("C1", f"{NAP}T17:30:00+01:00")
    export_at(f"{NAP}T14:00:00+01:00", shop)  # kiindulópont

    shop.pack("A1")
    export_at(f"{NAP}T15:00:00+01:00", shop)  # Nimród belép

    shop.pack("B1").pack("B2")
    export_at(f"{NAP}T16:00:00+01:00", shop)  # Dani belép -> a B-k Nimródéi

    shop.pack("C1")
    export_at(f"{NAP}T18:00:00+01:00", shop)  # Dani kilép -> a C közös

    shop.add("D1", f"{NAP}T18:20:00+01:00").pack("D1")
    export_at(f"{NAP}T19:00:00+01:00", shop)  # Nimród kilép -> a D Nimródé

    tabla = sorok()

    assert "Nimród" in tabla and "Nimród + Dani" in tabla
    egyeni, kozos = tabla["Nimród"], tabla["Nimród + Dani"]

    # 15–16 és 18–19 = 2 óra egyedül, 16–18 = 2 óra közösen
    assert ora(egyeni) == 2.0
    assert ora(kozos) == 2.0

    # A B-k Nimródéi (15–16), a D is (18–19); a C a közös soré.
    assert {reszlet.order_code for reszlet in egyeni.details} == {"B1", "B2", "D1"}
    assert {reszlet.order_code for reszlet in kozos.details} == {"C1"}
    assert egyeni.orders == 3
    assert kozos.orders == 1

    # Az A1 a kiindulópont utáni első időszakban lett csomagolt, amikor még
    # senki nem volt bent -> külön sor.
    assert tabla["Senki nem volt bent"].orders == 1

    assert egyeni.kind == "individual"
    assert kozos.kind == "shared"


def test_a_kozos_sor_egy_fore_jutó_erteket_is_ad():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")
    make_session(2, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop()
    for index in range(8):
        shop.add(f"X{index}", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)

    for index in range(8):
        shop.pack(f"X{index}")
    export_at(f"{NAP}T10:30:00+01:00", shop)  # 2 óra, 8 rendelés

    kozos = sorok()["Nimród + Dani"]
    assert ora(kozos) == 2.0
    assert kozos.orders == 8
    assert kozos.orders_per_hour == 4.0
    assert kozos.orders_per_hour_per_person == 2.0


def test_harom_ember_egyszerre():
    a = make_employee(name="Anna", code="E001", uid="AAAA1111")
    make_employee(name="Bence", code="E002", uid="BBBB2222")
    make_employee(name="Cili", code="E003", uid="CCCC3333")
    for employee_id in (a, 2, 3):
        make_session(employee_id, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T10:30:00+01:00", shop)

    tabla = sorok()
    assert "Anna + Bence + Cili" in tabla
    sor = tabla["Anna + Bence + Cili"]
    assert sor.kind == "shared"
    assert sor.people == 3
    assert sor.orders == 1


def test_nem_csomagolo_kollega_nem_valtoztatja_meg_a_sort():
    """Ha egy nem csomagoló is bent van, a sor attól még az egyéné marad."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    fonok = make_employee(name="Főnök", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")
    make_session(fonok, f"{NAP}T09:00:00+01:00", f"{NAP}T11:00:00+01:00")

    with SessionLocal() as db:
        packing.set_packer(db, fonok, False)
        db.commit()

    shop = Shop().add("X1", f"{NAP}T09:30:00+01:00")
    export_at(f"{NAP}T09:30:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T10:30:00+01:00", shop)

    tabla = sorok()
    assert "Nimród" in tabla
    assert "Nimród + Főnök" not in tabla
    assert tabla["Nimród"].orders == 1
    # A főnök ki-be járása sem tette bizonytalanná az időszakot.
    assert "Bizonytalan időszakok" not in tabla


def test_a_nem_csomagolo_egyedul_nem_kap_sort():
    fonok = make_employee(name="Főnök", code="E002", uid="BBBB2222")
    make_session(fonok, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")
    with SessionLocal() as db:
        packing.set_packer(db, fonok, False)
        db.commit()

    shop = Shop().add("X1", f"{NAP}T09:30:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T10:00:00+01:00", shop)

    tabla = sorok()
    assert "Főnök" not in tabla
    assert tabla["Senki nem volt bent"].orders == 1


# --------------------------------------------------------------------------
# Kiindulópont és ismétlődés
# --------------------------------------------------------------------------
def test_az_elso_export_csak_kiindulopont():
    """Az első sikeres exportkor már csomagolt rendelések senkihez nem számítanak."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop()
    shop.add("REGI1", f"{NAP}T07:00:00+01:00", status="Csomagolva")
    shop.add("REGI2", f"{NAP}T07:10:00+01:00", status="KÉRDŐÍV")
    shop.add("UJ1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)

    with SessionLocal() as db:
        assert db.scalar(select(func.count(PackedOrder.id))) == 0

    shop.pack("UJ1")
    export_at(f"{NAP}T10:30:00+01:00", shop)

    with SessionLocal() as db:
        csomagoltak = [sor.order_code for sor in db.scalars(select(PackedOrder))]
    assert csomagoltak == ["UJ1"]


def test_ketszer_csomagoltta_valo_rendeles_csak_egyszer_szamit():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)

    shop.pack("X1")
    export_at(f"{NAP}T10:30:00+01:00", shop)

    shop.set_status("X1", "Új")  # visszaállítják
    export_at(f"{NAP}T12:30:00+01:00", shop)

    shop.pack("X1")  # majd újra csomagolt lesz
    export_at(f"{NAP}T14:30:00+01:00", shop)

    with SessionLocal() as db:
        assert db.scalar(select(func.count(PackedOrder.id))) == 1

    assert sorok()["Nimród"].orders == 1


def test_az_order_code_az_adatbazisban_is_egyedi():
    """Az UNIQUE index védi azt is, amit a logika esetleg átengedne."""
    from sqlalchemy.exc import IntegrityError

    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)
    shop.pack("X1")
    export_id = export_at(f"{NAP}T10:30:00+01:00", shop)

    with SessionLocal() as db:
        db.add(PackedOrder(order_code="X1", export_id=export_id, item_count=1, unit_count=1))
        try:
            db.commit()
            raise AssertionError("a duplikált rendelésszámnak el kellett volna buknia")
        except IntegrityError:
            db.rollback()


def test_eleve_csomagoltkent_felbukkano_rendeles():
    """Csak akkor számít, ha a leadási dátuma az előző export utáni."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("ALAP", f"{NAP}T08:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)

    # FRISS: az előző export UTÁN adták le -> hozzá tartozik.
    # REGI: az előző export ELŐTT -> nem tudjuk, mikor csomagolták.
    shop.add("FRISS", f"{NAP}T09:30:00+01:00", status="Csomagolva")
    shop.add("REGI", f"{NAP}T08:30:00+01:00", status="Csomagolva")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    with SessionLocal() as db:
        allapot = {
            sor.order_code: sor.uncertain_reason for sor in db.scalars(select(PackedOrder))
        }
    assert allapot["FRISS"] is None
    assert allapot["REGI"] == packing.REASON_ALREADY_PACKED

    tabla = sorok()
    assert {r.order_code for r in tabla["Nimród"].details} == {"FRISS"}
    assert {r.order_code for r in tabla["Bizonytalan időszakok"].details} == {"REGI"}


# --------------------------------------------------------------------------
# Bizonytalan időszakok
# --------------------------------------------------------------------------
def test_sikertelen_export_utan_osszetett_idoszak():
    """Kimaradt export: a hosszabb időszak alatt változott a jelenlét."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")
    make_session(2, f"{NAP}T10:00:00+01:00", f"{NAP}T16:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)

    # Dani 10:00-s belépésekor az export elbukik -> nincs határ 10:00-nál.
    failed_export_at(f"{NAP}T10:00:00+01:00")

    shop.pack("X1")
    export_at(f"{NAP}T12:00:00+01:00", shop)

    tabla = sorok()
    # A 08:30–12:00 időszak alatt Dani belépett, tehát nem tudjuk, ki csomagolt.
    assert "Bizonytalan időszakok" in tabla
    assert tabla["Bizonytalan időszakok"].orders == 1
    assert "Nimród" not in tabla
    assert "Nimród + Dani" not in tabla


def test_a_sikertelen_export_nem_vag_idoszakhatart():
    with SessionLocal() as db:
        assert packing.last_successful_export(db) is None

    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:00:00+01:00", shop)
    failed_export_at(f"{NAP}T09:00:00+01:00")
    shop.pack("X1")
    export_at(f"{NAP}T10:00:00+01:00", shop)

    with SessionLocal() as db:
        idoszakok = eff.build_intervals(db, date(2026, 12, 1), date(2026, 12, 1))
        utolso_ok = packing.last_successful_export(db)

    assert len(idoszakok) == 1  # 08:00 -> 10:00, a hibás futás nem vág bele
    assert idoszakok[0].seconds == 2 * 3600
    assert utolso_ok.started_at == parse_iso_to_utc(f"{NAP}T10:00:00+01:00")


def test_automatikus_zaras_minden_atfedo_idoszakot_bizonytalanna_tesz():
    """Nem csak az az időszak, amelyikbe a 23:59 esik.

    Egy nyitva felejtett munkamenetnél nem tudjuk, mikor ment el valójában az
    illető, ezért a munkamenet TELJES hossza alatt bizonytalan a jelenlét.
    """
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(
        nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T23:59:00+01:00", auto_closed=True
    )

    shop = Shop()
    for index in range(3):
        shop.add(f"X{index}", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)

    for index, ora_ in enumerate((10, 12, 14)):
        shop.pack(f"X{index}")
        export_at(f"{NAP}T{ora_}:00:00+01:00", shop)

    with SessionLocal() as db:
        idoszakok = eff.build_intervals(db, date(2026, 12, 1), date(2026, 12, 1))

    # Mindhárom időszak a munkamenet alatt van, egyik sem a 23:59 körül.
    assert len(idoszakok) == 3
    assert all(idoszak.uncertain for idoszak in idoszakok)
    assert all(
        idoszak.uncertain_reason == eff.UNCERTAIN_AUTO_CLOSED for idoszak in idoszakok
    )

    tabla = sorok()
    assert "Nimród" not in tabla
    assert tabla["Bizonytalan időszakok"].orders == 3


def test_a_lezart_munkamenet_nem_tesz_bizonytalanna():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    tabla = sorok()
    assert tabla["Nimród"].orders == 1
    assert "Bizonytalan időszakok" not in tabla


def test_a_bizonytalan_sor_nem_szamit_az_atlagokba():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")
    make_session(nimrod, f"{NAP}T13:00:00+01:00", f"{NAP}T23:59:00+01:00", auto_closed=True)

    shop = Shop().add("JO", f"{NAP}T09:00:00+01:00").add("ROSSZ", f"{NAP}T14:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("JO")
    export_at(f"{NAP}T11:00:00+01:00", shop)
    shop.pack("ROSSZ")
    export_at(f"{NAP}T15:00:00+01:00", shop)

    with SessionLocal() as db:
        osszegzes = eff.efficiency_for(db, date(2026, 12, 1), date(2026, 12, 1))

    beszamito = {sor.label for sor in osszegzes.counted}
    kulon = {sor.label for sor in osszegzes.extra}
    assert "Nimród" in beszamito
    assert "Bizonytalan időszakok" in kulon
    assert osszegzes.total_orders == 1  # csak a biztos rendelés


# --------------------------------------------------------------------------
# Késve érkező bélyegzés
# --------------------------------------------------------------------------
def test_kesve_erkezo_belyegzes_utan_a_besorolas_helyes(gateway):
    """A besorolás a work_sessions-ből számolódik, nincs eltárolva.

    Ezért egy utólag felérkező bélyegzés magától a helyére teszi a korábbi
    időszakokat is – nem kell újra exportálni.
    """
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_employee(name="Dani", code="E002", uid="BBBB2222")

    gateway.events([punch_event("AAAA1111", f"{NAP}T08:00:00+01:00")])
    gateway.events([punch_event("AAAA1111", f"{NAP}T16:00:00+01:00")])

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    # Eddig a 09–11 óra Nimródé.
    assert {sor.order_code for sor in sorok()["Nimród"].details} == {"X1"}

    # Most érkezik fel Dani két bélyegzése az offline pufferből: végig bent volt.
    gateway.events(
        [
            punch_event("BBBB2222", f"{NAP}T07:30:00+01:00"),
            punch_event("BBBB2222", f"{NAP}T16:30:00+01:00"),
        ]
    )

    tabla = sorok()
    assert "Nimród + Dani" in tabla
    assert {sor.order_code for sor in tabla["Nimród + Dani"].details} == {"X1"}
    assert "Nimród" not in tabla


# --------------------------------------------------------------------------
# Méret és óránkénti értékek
# --------------------------------------------------------------------------
def test_meret_szerinti_bontas():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop()
    shop.add("KICSI", f"{NAP}T09:00:00+01:00", tetel=2, darab=50)
    shop.add("KOZEPES", f"{NAP}T09:00:00+01:00", tetel=5, darab=5)
    shop.add("NAGY", f"{NAP}T09:00:00+01:00", tetel=12, darab=12)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    for code in ("KICSI", "KOZEPES", "NAGY"):
        shop.pack(code)
    export_at(f"{NAP}T11:00:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert sor.sizes == {eff.SIZE_SMALL: 1, eff.SIZE_MEDIUM: 1, eff.SIZE_LARGE: 1}
    assert sor.size_share(eff.SIZE_SMALL) == 33.3
    # 2 tétel és 50 darab: 50 egyforma termék egy tétel, de ötven darab.
    assert sor.items == 2 + 5 + 12
    assert sor.units == 50 + 5 + 12


def test_egy_oranal_kevesebb_adatnal_nincs_oránkenti_ertek():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T09:30:00+01:00", shop)  # 30 perc

    sor = sorok()["Nimród"]
    assert sor.seconds == 1800
    assert sor.enough_data is False
    assert sor.orders_per_hour is None
    assert sor.items_per_hour is None
    assert sor.units_per_hour is None


def test_egy_oranal_tobb_adatnal_van_oránkenti_ertek():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop()
    for index in range(6):
        shop.add(f"X{index}", f"{NAP}T09:00:00+01:00", tetel=2, darab=4)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    for index in range(6):
        shop.pack(f"X{index}")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert sor.enough_data is True
    assert sor.orders_per_hour == 3.0
    assert sor.items_per_hour == 6.0
    assert sor.units_per_hour == 12.0


def test_az_ures_idoszak_ideje_is_beleszamit():
    """Ha bent volt, de nem csomagolt, az óra akkor is az övé."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T08:30:00+01:00", shop)
    export_at(f"{NAP}T09:30:00+01:00", shop)  # semmi nem lett csomagolva
    shop.pack("X1")
    export_at(f"{NAP}T10:30:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert ora(sor) == 2.0  # mindkét óra az övé
    assert sor.orders == 1
    assert sor.orders_per_hour == 0.5


# --------------------------------------------------------------------------
# Felület
# --------------------------------------------------------------------------
def test_a_hatekonysag_oldal_renderel(admin):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")
    shop = Shop().add("X1", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("X1")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    assert oldal.status_code == 200
    assert "Hatékonyság" in oldal.text
    assert "Nimród" in oldal.text
    assert "Rendelésméret" in oldal.text
    assert "X1" in oldal.text  # a rendeléslista lenyitható


def test_a_hatekonysag_oldal_belepes_nelkul_atiranyit(client):
    valasz = client.get("/efficiency", follow_redirects=False)
    assert valasz.status_code == 303
    assert valasz.headers["location"].startswith("/login")


def test_export_nelkul_a_ful_leirja_a_teendot(admin):
    oldal = admin.get("/efficiency")
    assert oldal.status_code == 200
    assert "EXPORT" in oldal.text
    assert "nincs beállítva" in oldal.text


def test_a_csomagolo_kapcsolo_a_feluletrol(admin):
    employee_id = make_employee(name="Főnök", code="E001", uid="AAAA1111")

    with SessionLocal() as db:
        assert packing.is_packer(db, employee_id) is True

    admin.post(f"/employees/{employee_id}/packer")

    with SessionLocal() as db:
        assert packing.is_packer(db, employee_id) is False

    from app.models import AuditLog

    with SessionLocal() as db:
        bejegyzes = db.scalar(select(AuditLog).where(AuditLog.action == "toggle_packer"))
        assert bejegyzes is not None
        assert '"is_packer": false' in bejegyzes.after_json

    admin.post(f"/employees/{employee_id}/packer")
    with SessionLocal() as db:
        assert packing.is_packer(db, employee_id) is True


def test_a_dolgozok_listajan_latszik_a_csomagolo_allapot(admin):
    employee_id = make_employee(name="Főnök", code="E001", uid="AAAA1111")
    assert "Csomagoló" in admin.get("/employees").text

    admin.post(f"/employees/{employee_id}/packer")
    oldal = admin.get("/employees")
    assert "nem" in oldal.text


def test_nyitott_munkamenet_latszik_a_fejlecben(admin):
    employee_id = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    with SessionLocal() as db:
        db.add(
            WorkSession(
                employee_id=employee_id,
                started_at=utcnow() - timedelta(hours=2),
                auto_closed=False,
            )
        )
        db.commit()

    oldal = admin.get("/efficiency")
    assert "Jelenleg bent (1)" in oldal.text
    assert "Nimród" in oldal.text


# --------------------------------------------------------------------------
# Hatékonysági hányados (munkapont)
# --------------------------------------------------------------------------
def test_a_pontszam_a_harom_merőszam_sulyozott_osszege():
    """A három mérőszám más nagyságrendű, ezért súlyozva adódik össze."""
    from app.config import settings

    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop()
    shop.add("A", f"{NAP}T09:00:00+01:00", tetel=1, darab=50)   # 1 tétel, 50 darab
    shop.add("B", f"{NAP}T09:00:00+01:00", tetel=3, darab=6)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A").pack("B")
    export_at(f"{NAP}T11:00:00+01:00", shop)  # 2 óra

    sor = sorok()["Nimród"]
    vart = (
        2 * settings.points_per_order
        + 4 * settings.points_per_item
        + 56 * settings.points_per_unit
    )
    assert sor.orders == 2 and sor.items == 4 and sor.units == 56
    assert sor.points == vart == 2 * 10 + 4 * 3 + 56
    assert sor.points_per_hour == round(vart / 2, 2)


def test_a_pontsulyok_allithatok(allit_beallitas):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00", tetel=2, darab=10)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    # Csak a csomagok számítsanak, a tétel és a darab ne.
    allit_beallitas("points_per_order", 1)
    allit_beallitas("points_per_item", 0)
    allit_beallitas("points_per_unit", 0)
    assert sorok()["Nimród"].points == 1


def test_kevés_adatnal_nincs_pont_per_ora():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T12:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T09:30:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert sor.points > 0
    assert sor.points_per_hour is None  # 30 perc -> "kevés adat"


# --------------------------------------------------------------------------
# Pénz: költség, bevétel, eredmény
# --------------------------------------------------------------------------
def test_a_koltseg_az_orabér_es_a_rezsi_osszege(allit_beallitas):
    """2000 Ft órabér + 1000 Ft rezsi = 3000 Ft/óra."""
    from app.services import salary

    allit_beallitas("overhead_huf_per_hour", 1000)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    with SessionLocal() as db:
        salary.add_rate(db, nimrod, 2000, date(2026, 1, 1))
        db.commit()
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)  # 2 óra

    sor = sorok()["Nimród"]
    assert sor.cost == 2 * 3000
    assert sor.cost_per_order == 6000  # egyetlen csomag


def test_kozos_sornal_mindenki_ideje_szamit(allit_beallitas):
    from app.services import salary

    allit_beallitas("overhead_huf_per_hour", 1000)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    dani = make_employee(name="Dani", code="E002", uid="BBBB2222")
    with SessionLocal() as db:
        salary.add_rate(db, nimrod, 2000, date(2026, 1, 1))
        salary.add_rate(db, dani, 2500, date(2026, 1, 1))
        db.commit()
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    make_session(dani, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    sor = sorok()["Nimród + Dani"]
    # 2 óra × ((2000+1000) + (2500+1000)) = 13 000
    assert sor.cost == 2 * (3000 + 3500)


def test_egy_kesobbi_emeles_nem_irja_at_a_regi_muszak_koltseget(allit_beallitas):
    from app.services import salary

    allit_beallitas("overhead_huf_per_hour", 0)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    with SessionLocal() as db:
        salary.add_rate(db, nimrod, 2000, date(2026, 1, 1))
        db.commit()
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    elotte = sorok()["Nimród"].cost
    assert elotte == 4000

    with SessionLocal() as db:  # emelés a műszak UTÁN
        salary.add_rate(db, nimrod, 5000, date(2026, 12, 15))
        db.commit()

    assert sorok()["Nimród"].cost == elotte


def test_ar_nelkul_nincs_bevetel_csak_koltseg():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert sor.has_revenue is False
    assert sor.revenue is None
    assert sor.profit is None  # nem találunk ki bevételt
    assert sor.cost > 0
    assert sor.cost_per_order is not None  # a költségoldal ár nélkül is megy


def test_arral_kiszamolodik_az_eredmeny(allit_beallitas):
    from app.services.shoptet import ExportItem, ExportOrder

    allit_beallitas("overhead_huf_per_hour", 1000)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    from app.services import salary

    with SessionLocal() as db:
        salary.add_rate(db, nimrod, 2000, date(2026, 1, 1))
        db.commit()
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    def csomag(status):
        return ExportOrder(
            code="A",
            status=status,
            order_date=parse_iso_to_utc(f"{NAP}T09:00:00+01:00"),
            items=[ExportItem(item_code="R1", item_name="R", amount=2, line_value=10000.0)],
        )

    with SessionLocal() as db:
        packing.store_export(db, [csomag("Új")], started_at=parse_iso_to_utc(f"{NAP}T09:00:00+01:00"))
        packing.store_export(
            db, [csomag("Csomagolva")], started_at=parse_iso_to_utc(f"{NAP}T11:00:00+01:00")
        )

    sor = sorok()["Nimród"]
    assert sor.has_revenue is True
    assert sor.revenue_rounded == 10000
    assert sor.cost == 6000  # 2 óra × 3000
    assert sor.profit == 4000
    assert sor.details[0].order_value == 10000.0


# --------------------------------------------------------------------------
# Műszakonkénti bontás
# --------------------------------------------------------------------------
def test_a_napok_osszege_kiadja_az_osszesitest():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, "2026-12-01T08:00:00+01:00", "2026-12-01T18:00:00+01:00")
    make_session(nimrod, "2026-12-02T08:00:00+01:00", "2026-12-02T18:00:00+01:00")

    shop = Shop()
    shop.add("A", "2026-12-01T09:00:00+01:00").add("B", "2026-12-02T09:00:00+01:00")
    export_at("2026-12-01T09:00:00+01:00", shop)
    shop.pack("A")
    export_at("2026-12-01T11:00:00+01:00", shop)
    export_at("2026-12-02T09:00:00+01:00", shop)
    shop.pack("B")
    export_at("2026-12-02T11:00:00+01:00", shop)

    with SessionLocal() as db:
        osszegzes = eff.efficiency_for(db, date(2026, 12, 1), date(2026, 12, 2))

    napok = {muszak.local_date.isoformat(): muszak for muszak in osszegzes.shifts}
    assert set(napok) == {"2026-12-01", "2026-12-02"}
    assert napok["2026-12-01"].orders == 1
    assert napok["2026-12-02"].orders == 1

    # A napok összege pontosan az összesítés.
    assert sum(muszak.orders for muszak in osszegzes.shifts) == osszegzes.total_orders
    assert sum(muszak.seconds for muszak in osszegzes.shifts) == osszegzes.total_seconds
    assert sum(muszak.cost for muszak in osszegzes.shifts) == osszegzes.total_cost


def test_egy_napon_belul_kulon_sor_az_egyeni_es_a_kozos():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    dani = make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T15:00:00+01:00", f"{NAP}T19:00:00+01:00")
    make_session(dani, f"{NAP}T16:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T15:30:00+01:00")
    export_at(f"{NAP}T15:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T16:00:00+01:00", shop)
    export_at(f"{NAP}T18:00:00+01:00", shop)
    export_at(f"{NAP}T19:00:00+01:00", shop)

    with SessionLocal() as db:
        osszegzes = eff.efficiency_for(db, date(2026, 12, 1), date(2026, 12, 1))

    assert len(osszegzes.shifts) == 1
    cimkek = {sor.label for sor in osszegzes.shifts[0].rows}
    assert "Nimród" in cimkek and "Nimród + Dani" in cimkek


def test_a_sor_tudja_mely_idoszakokbol_all():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    export_at(f"{NAP}T10:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    sor = sorok()["Nimród"]
    assert sor.interval_count == 2
    assert len(sor.intervals) == 2
    assert all(idoszak.seconds == 3600 for idoszak in sor.intervals)


# --------------------------------------------------------------------------
# Felület
# --------------------------------------------------------------------------
def test_a_felulet_mutatja_a_pontot_es_a_koltseget(admin, allit_beallitas):
    from app.services import salary

    allit_beallitas("overhead_huf_per_hour", 1000)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    with SessionLocal() as db:
        salary.add_rate(db, nimrod, 2000, date(2026, 1, 1))
        db.commit()
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    szoveg = oldal.text.replace("\u00a0", " ")
    assert "Pont/óra" in szoveg
    assert "Napi bontás" in szoveg
    assert "2026-12-01" in szoveg
    assert "6 000 Ft" in szoveg  # 2 óra × 3000
    assert "nincs ár az exportban" in szoveg or "ORDER_VALUE_COLUMN" in szoveg


def test_a_penzoldal_eltunik_ha_a_ber_ki_van_kapcsolva(admin, allit_beallitas):
    allit_beallitas("salary_enabled", False)
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("A")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    assert oldal.status_code == 200
    assert "Költség" not in oldal.text
    assert "Pont/óra" in oldal.text  # a hatékonyság marad


# --------------------------------------------------------------------------
# Az ár oszlopának kiírása a felületen
# --------------------------------------------------------------------------
def test_a_felulet_megmondja_melyik_oszlopbol_jon_az_ar(admin):
    from app.models import ShoptetExportColumns
    from app.services.shoptet import ExportItem, ExportOrder

    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    def csomag(status):
        return ExportOrder(
            code="A", status=status, order_date=parse_iso_to_utc(f"{NAP}T09:00:00+01:00"),
            items=[ExportItem(item_code="R1", item_name="R", amount=1, line_value=5000.0)],
        )

    with SessionLocal() as db:
        packing.store_export(
            db, [csomag("Új")], started_at=parse_iso_to_utc(f"{NAP}T09:00:00+01:00"),
            columns=["code", "itemPriceWithVat"], value_column="itempricewithvat",
        )
        packing.store_export(
            db, [csomag("Csomagolva")], started_at=parse_iso_to_utc(f"{NAP}T11:00:00+01:00"),
            columns=["code", "itemPriceWithVat"], value_column="itempricewithvat",
        )
        assert db.scalar(select(ShoptetExportColumns)) is not None

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    assert "itempricewithvat" in oldal.text
    assert "Ár oszlopa" in oldal.text


def test_ar_oszlop_nelkul_felsoroljuk_a_valaszthatokat(admin):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("A", f"{NAP}T09:00:00+01:00")
    with SessionLocal() as db:
        packing.store_export(
            db, shop.snapshot(), started_at=parse_iso_to_utc(f"{NAP}T09:00:00+01:00"),
            columns=["code", "date", "statusName", "vatRate", "weight"], value_column=None,
        )

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    assert "Nem találtam ár oszlopot" in oldal.text
    # Felsoroljuk, mik közül lehet választani.
    assert "vatRate" in oldal.text and "weight" in oldal.text
    assert "ORDER_VALUE_COLUMN" in oldal.text


# --------------------------------------------------------------------------
# Csomagkereső: ki csomagolta ezt a rendelést?
# --------------------------------------------------------------------------
def _keres(kod: str):
    with SessionLocal() as db:
        return eff.lookup_order(db, kod)


def test_a_kereso_megmondja_a_napot_es_hogy_ki_volt_bent():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("R-101", f"{NAP}T09:00:00+01:00", tetel=3, darab=7)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-101")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    talalat = _keres("R-101")
    assert talalat.status == eff.LOOKUP_PACKED
    assert talalat.order_code == "R-101"
    assert talalat.packed_day == date(2026, 12, 1)
    assert talalat.who == "Nimród"
    assert talalat.item_count == 3 and talalat.unit_count == 7
    # Az időszak két vége is látszik, hogy ellenőrizhető legyen.
    assert talalat.interval.start == parse_iso_to_utc(f"{NAP}T09:00:00+01:00")
    assert talalat.interval.end == parse_iso_to_utc(f"{NAP}T11:00:00+01:00")


def test_a_kereso_kozos_munkanal_mindkettojuket_kiirja():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    dani = make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    make_session(dani, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")

    shop = Shop().add("R-102", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-102")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    talalat = _keres("R-102")
    assert talalat.status == eff.LOOKUP_PACKED
    assert talalat.who == "Nimród + Dani"
    assert len(talalat.names) == 2


def test_a_kereso_nem_erzekeny_a_kis_es_nagybetukre():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    shop = Shop().add("ab-99", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("ab-99")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    assert _keres("  AB-99 ").order_code == "ab-99"


def test_a_kereso_jelzi_ha_meg_nem_csomagolt():
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    shop = Shop().add("R-200", f"{NAP}T09:00:00+01:00", status="Új")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    export_at(f"{NAP}T11:00:00+01:00", shop)

    talalat = _keres("R-200")
    assert talalat.status == eff.LOOKUP_NOT_PACKED
    assert talalat.last_status == "Új"
    assert talalat.packed_day is None


def test_a_kereso_jelzi_a_kiindulopontot():
    """A mérés indulásakor már csomagolt rendelés senkihez nem tartozik."""
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    shop = Shop().add("R-300", f"{NAP}T07:00:00+01:00", status="Csomagolva")
    export_at(f"{NAP}T09:00:00+01:00", shop)

    talalat = _keres("R-300")
    assert talalat.status == eff.LOOKUP_NOT_PACKED  # állapota ismert, de nem számított
    assert talalat.last_status == "Csomagolva"


def test_a_kereso_jelzi_ha_senki_nem_volt_bent():
    make_employee(name="Nimród", code="E001", uid="AAAA1111")  # nincs munkamenete
    shop = Shop().add("R-400", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-400")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    talalat = _keres("R-400")
    assert talalat.status == eff.LOOKUP_NOBODY
    assert talalat.names == []
    assert talalat.packed_day == date(2026, 12, 1)


def test_a_kereso_jelzi_a_bizonytalan_idoszakot():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(
        nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T23:59:00+01:00", auto_closed=True
    )
    shop = Shop().add("R-500", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-500")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    talalat = _keres("R-500")
    assert talalat.status == eff.LOOKUP_UNCERTAIN
    assert talalat.uncertain_reason == eff.UNCERTAIN_AUTO_CLOSED


def test_ismeretlen_rendelesszamra_hasonlokat_ajanl():
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    shop = Shop()
    for kod in ("R-1001", "R-1002", "X-9999"):
        shop.add(kod, f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)

    talalat = _keres("R-100")
    assert talalat.found is False
    assert set(talalat.suggestions) == {"R-1001", "R-1002"}

    assert _keres("NINCSILYEN").suggestions == []


def test_a_kesve_erkezo_belyegzes_a_keresest_is_javitja(gateway):
    """A kereső is a work_sessions-ből számol, nem tárolt hozzárendelésből."""
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_employee(name="Dani", code="E002", uid="BBBB2222")

    gateway.events([punch_event("AAAA1111", f"{NAP}T08:00:00+01:00")])
    gateway.events([punch_event("AAAA1111", f"{NAP}T16:00:00+01:00")])

    shop = Shop().add("R-600", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-600")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    assert _keres("R-600").who == "Nimród"

    # Dani bélyegzései utólag érkeznek fel: végig bent volt.
    gateway.events(
        [
            punch_event("BBBB2222", f"{NAP}T07:30:00+01:00"),
            punch_event("BBBB2222", f"{NAP}T16:30:00+01:00"),
        ]
    )

    assert _keres("R-600").who == "Nimród + Dani"


def test_ures_kereses_nem_csinal_semmit():
    talalat = _keres("   ")
    assert talalat.found is False
    assert talalat.suggestions == []


# ---- felület ----
def test_a_kereso_a_feluleten(admin):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    shop = Shop().add("R-700", f"{NAP}T09:00:00+01:00", tetel=2, darab=5)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-700")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?order=R-700")
    assert oldal.status_code == 200
    assert "Rendelésszám" in oldal.text
    assert "2026-12-01" in oldal.text
    assert "Nimród" in oldal.text
    assert "2 tétel · 5 darab" in oldal.text


def test_a_kereso_ismeretlen_rendelesre(admin):
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    oldal = admin.get("/efficiency?order=NINCSILYEN")
    assert "Nincs" in oldal.text and "NINCSILYEN" in oldal.text


def test_a_kereso_nelkul_is_renderel_az_oldal(admin):
    oldal = admin.get("/efficiency")
    assert oldal.status_code == 200
    assert "Rendelésszám" in oldal.text


# --------------------------------------------------------------------------
# Napra keresés
# --------------------------------------------------------------------------
def test_a_nap_reszletei_mutatjak_ki_volt_bent_es_mit_csomagoltak():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    dani = make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")
    make_session(dani, f"{NAP}T10:00:00+01:00", f"{NAP}T14:00:00+01:00")

    shop = Shop().add("R-900", f"{NAP}T09:00:00+01:00", tetel=2, darab=4)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-900")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 12, 1))

    assert nap.day == date(2026, 12, 1)
    assert nap.has_data is True
    assert {munkamenet.name for munkamenet in nap.sessions} == {"Nimród", "Dani"}
    assert nap.orders == 1
    # Dani az időszak KÖZEPÉN jött (10:00), ezért a 09–11 időszak bizonytalan:
    # nem tudjuk, ki csomagolt. A nap mégis mutatja, hogy mindketten bent voltak.
    assert [sor.kind for sor in nap.rows] == ["uncertain"]


def test_a_nap_kozos_sort_mutat_ha_vegig_ugyanazok_voltak_bent():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    dani = make_employee(name="Dani", code="E002", uid="BBBB2222")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")
    make_session(dani, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")

    shop = Shop().add("R-910", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-910")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 12, 1))

    assert [sor.label for sor in nap.counted] == ["Nimród + Dani"]
    assert nap.orders == 1


def test_a_nap_akkor_is_latszik_ha_nem_futott_export():
    """Aki bent volt, az akkor is látszik, ha nincs mihez kötni a csomagokat."""
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")

    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 12, 1))

    assert nap.has_data is True
    assert len(nap.sessions) == 1
    assert nap.sessions[0].name == "Nimród"
    assert nap.sessions[0].seconds == 8 * 3600
    assert nap.rows == []  # nincs két export, nincs mit kimutatni
    assert nap.orders == 0


def test_az_ures_nap_jelzi_hogy_nincs_adat():
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 11, 11))
    assert nap.has_data is False
    assert nap.sessions == [] and nap.rows == []


def test_a_nap_jelzi_a_nyitott_es_az_automatikusan_zart_munkamenetet():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(
        nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T23:59:00+01:00", auto_closed=True
    )

    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 12, 1))

    assert nap.sessions[0].auto_closed is True
    assert nap.sessions[0].still_open is False


def test_a_nap_a_nem_csomagolot_is_megjeloli():
    fonok = make_employee(name="Főnök", code="E001", uid="AAAA1111")
    make_session(fonok, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")
    with SessionLocal() as db:
        packing.set_packer(db, fonok, False)
        db.commit()
        nap = eff.day_detail(db, date(2026, 12, 1))

    assert nap.sessions[0].is_packer is False


def test_a_nap_osszege_egyezik_a_muszakbontassal():
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    shop = Shop().add("R-901", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-901")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    with SessionLocal() as db:
        nap = eff.day_detail(db, date(2026, 12, 1))
        osszegzes = eff.efficiency_for(db, date(2026, 12, 1), date(2026, 12, 1))

    muszak = next(m for m in osszegzes.shifts if m.local_date == date(2026, 12, 1))
    assert nap.orders == muszak.orders
    assert nap.seconds == muszak.seconds
    assert nap.cost == muszak.cost


def test_a_hibas_datum_nem_torik_el():
    assert eff.parse_day("nem-datum") is None
    assert eff.parse_day("") is None
    assert eff.parse_day(None) is None
    assert eff.parse_day("2026-12-01") == date(2026, 12, 1)


# ---- felület ----
def test_a_napra_kereses_a_feluleten(admin):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T16:00:00+01:00")
    shop = Shop().add("R-902", f"{NAP}T09:00:00+01:00", tetel=2, darab=4)
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-902")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?day=2026-12-01")
    assert oldal.status_code == 200
    assert "2026-12-01" in oldal.text
    assert "Ki volt bent" in oldal.text
    assert "Nimród" in oldal.text
    assert "A nap csomagjai" in oldal.text
    assert "R-902" in oldal.text


def test_a_napra_kereses_ures_napra(admin):
    make_employee(name="Nimród", code="E001", uid="AAAA1111")
    oldal = admin.get("/efficiency?day=2026-11-11")
    assert oldal.status_code == 200
    assert "nem volt se bélyegzés, se export" in oldal.text


def test_a_hibas_nap_nem_dob_hibat(admin):
    oldal = admin.get("/efficiency?day=nem-datum")
    assert oldal.status_code == 200


def test_a_napi_bontas_cime_es_a_kattinthato_datum(admin):
    nimrod = make_employee(name="Nimród", code="E001", uid="AAAA1111")
    make_session(nimrod, f"{NAP}T08:00:00+01:00", f"{NAP}T18:00:00+01:00")
    shop = Shop().add("R-903", f"{NAP}T09:00:00+01:00")
    export_at(f"{NAP}T09:00:00+01:00", shop)
    shop.pack("R-903")
    export_at(f"{NAP}T11:00:00+01:00", shop)

    oldal = admin.get("/efficiency?mode=week&anchor=2026-12-01")
    assert "Napi bontás" in oldal.text
    # A dátum átvisz a nap részleteire.
    assert "day=2026-12-01" in oldal.text
