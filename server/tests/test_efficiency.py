"""Csomagolási hatékonyság: ki mennyit csomagolt, és mikor nem tudjuk.

Minden eset kitalált adattal, hálózat nélkül: a Shoptet-export helyett
közvetlenül a feldolgozott rendeléseket adjuk át a tárolásnak.
"""

from __future__ import annotations

from datetime import date, timedelta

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
