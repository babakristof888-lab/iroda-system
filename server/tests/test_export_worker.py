"""Az export háttérszála: mi indítja, mennyit vár, meddig próbálkozik.

Hálózat nincs: a letöltést mindenhol kicseréljük.
"""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import func, select

from app import config
from app.config import settings
from app.db import SessionLocal
from app.models import ShoptetExport
from app.services import export_worker, packing
from app.services.shoptet import ExportError, ExportOrder, ParseResult
from conftest import make_employee, punch_event

UID = "04A1B2C3"


@pytest.fixture
def allit():
    """A Settings fagyasztott dataclass, ezért object.__setattr__-rel írjuk."""
    eredeti: list[tuple[str, object]] = []

    def beallit(nev: str, ertek: object) -> None:
        eredeti.append((nev, getattr(settings, nev)))
        object.__setattr__(settings, nev, ertek)

    try:
        yield beallit
    finally:
        for nev, ertek in reversed(eredeti):
            object.__setattr__(settings, nev, ertek)


@pytest.fixture
def export_beallitva(allit):
    allit("export_url", "https://pelda.invalid/export.csv?t=titok")
    return "https://pelda.invalid/export.csv?t=titok"


@pytest.fixture
def gyors_ujraprobalas(monkeypatch, allit):
    monkeypatch.setattr(export_worker, "RETRY_BACKOFF_SECONDS", (0, 0))
    allit("export_delay_seconds", 0)


# --------------------------------------------------------------------------
# Mi indít exportot
# --------------------------------------------------------------------------
def _kereseket_gyujto(monkeypatch) -> list:
    keresek = []
    monkeypatch.setattr(export_worker, "request_export", lambda *a, **k: keresek.append(1))
    return keresek


def test_ervenyes_belyegzes_exportot_ker(gateway, monkeypatch, export_beallitva):
    make_employee()
    keresek = _kereseket_gyujto(monkeypatch)

    gateway.events([punch_event(UID, "2026-12-01T08:00:00+01:00")])

    assert len(keresek) == 1


def test_debounce_olt_esemeny_nem_ker_exportot(gateway, monkeypatch, export_beallitva):
    make_employee()
    keresek = _kereseket_gyujto(monkeypatch)

    # Az első érvényes, a második 30 másodpercen belül -> debounce.
    gateway.events(
        [
            punch_event(UID, "2026-12-01T08:00:00+01:00"),
            punch_event(UID, "2026-12-01T08:00:30+01:00"),
        ]
    )
    assert len(keresek) == 1  # csak az elsőre

    keresek.clear()
    gateway.events([punch_event(UID, "2026-12-01T08:00:45+01:00")])
    assert keresek == []  # a külön kötegben érkező debounce-olt sem indít


def test_ismeretlen_kartya_nem_ker_exportot(gateway, monkeypatch, export_beallitva):
    keresek = _kereseket_gyujto(monkeypatch)

    gateway.events([punch_event("DEADBEEF", "2026-12-01T08:00:00+01:00")])

    assert keresek == []


def test_hibas_esemeny_nem_ker_exportot(gateway, monkeypatch, export_beallitva):
    make_employee()
    keresek = _kereseket_gyujto(monkeypatch)

    gateway.events([punch_event(UID, "nem egy datum")])

    assert keresek == []


def test_az_export_keres_nem_buktathatja_el_a_belyegzest(gateway, monkeypatch, export_beallitva):
    """A gateway válasza nem múlhat azon, elérhető-e a Shoptet."""
    make_employee()

    def robban(*args, **kwargs):
        raise RuntimeError("a szál nem érhető el")

    monkeypatch.setattr(export_worker, "request_export", robban)

    valasz = gateway.events([punch_event(UID, "2026-12-01T08:00:00+01:00")])
    assert valasz.status_code == 200
    assert len(valasz.json()["accepted"]) == 1


def test_export_nelkul_a_keres_nem_csinal_semmit():
    """EXPORT hiányában nincs mit letölteni, de az app működik tovább."""
    assert settings.export_configured is False
    export_worker.worker.request()  # nem dob kivételt
    assert export_worker.worker._requested_at is None


# --------------------------------------------------------------------------
# A ciklus: késleltetés, újrapróbálás, keret
# --------------------------------------------------------------------------
def test_a_keslekedes_utan_fut_le_az_elso_proba(monkeypatch, export_beallitva, allit):
    hivasok = []
    allit("export_delay_seconds", 1)

    def rogzit(started_at, trigger, attempts):
        hivasok.append(time.monotonic())
        return packing.ExportOutcome(export_id=1, status="ok")

    monkeypatch.setattr(export_worker, "_run_attempt", rogzit)

    munkas = export_worker.ExportWorker()
    kezdet = time.monotonic()
    munkas._run_cycle(__import__("app.timeutil", fromlist=["utcnow"]).utcnow())

    assert len(hivasok) == 1
    assert hivasok[0] - kezdet >= 0.9  # megvárta az EXPORT_DELAY_SECONDS-öt


def test_harom_proba_utan_felad(monkeypatch, export_beallitva, gyors_ujraprobalas):
    probak = []

    def mindig_bukik(started_at, trigger, attempts):
        probak.append(attempts)
        raise ExportError("Az export HTTP 500 hibát adott.")

    monkeypatch.setattr(export_worker, "_run_attempt", mindig_bukik)

    from app.timeutil import utcnow

    export_worker.ExportWorker()._run_cycle(utcnow())

    assert probak == [1, 2, 3]
    with SessionLocal() as db:
        futas = db.scalar(select(ShoptetExport))
        assert futas.status == "error"
        assert futas.attempts == 3
        assert "500" in futas.error_message


def test_a_masodik_proba_mar_sikerulhet(monkeypatch, export_beallitva, gyors_ujraprobalas):
    probak = []

    def masodikra_sikerul(started_at, trigger, attempts):
        probak.append(attempts)
        if attempts == 1:
            raise ExportError("időtúllépés")
        with SessionLocal() as db:
            return packing.store_export(db, [], started_at=started_at, attempts=attempts)

    monkeypatch.setattr(export_worker, "_run_attempt", masodikra_sikerul)

    from app.timeutil import utcnow

    export_worker.ExportWorker()._run_cycle(utcnow())

    assert probak == [1, 2]
    with SessionLocal() as db:
        futasok = list(db.scalars(select(ShoptetExport)))
    assert len(futasok) == 1
    assert futasok[0].status == "ok"


def test_a_kereten_tul_nem_probalkozik(monkeypatch, export_beallitva, allit):
    """A késleltetés és az újrapróbálás együtt a tűrésen belül marad."""
    monkeypatch.setattr(config, "BOUNDARY_TOLERANCE_SECONDS", 1)
    allit("export_delay_seconds", 2)

    probak = []
    monkeypatch.setattr(
        export_worker, "_run_attempt", lambda *a, **k: probak.append(1)
    )

    from app.timeutil import utcnow

    export_worker.ExportWorker()._run_cycle(utcnow())

    assert probak == []  # a késleltetés már kilógott a keretből
    with SessionLocal() as db:
        futas = db.scalar(select(ShoptetExport))
    assert futas.status == "error"
    assert "keretbe" in futas.error_message


def test_a_hibauzenet_nem_tartalmazza_a_linket(monkeypatch, export_beallitva, gyors_ujraprobalas):
    def bukik_linkkel(started_at, trigger, attempts):
        raise ExportError(f"nem sikerült: {settings.export_url}")

    monkeypatch.setattr(export_worker, "_run_attempt", bukik_linkkel)

    from app.timeutil import utcnow

    export_worker.ExportWorker()._run_cycle(utcnow())

    with SessionLocal() as db:
        futas = db.scalar(select(ShoptetExport))
    assert "pelda.invalid" not in futas.error_message
    assert "titok" not in futas.error_message


# --------------------------------------------------------------------------
# Egyszerre egy fut
# --------------------------------------------------------------------------
def test_egyszerre_egy_fut_es_kozben_erkezo_keres_utan_jon_meg_egy(
    monkeypatch, export_beallitva, gyors_ujraprobalas
):
    egyszerre = []
    csucs = []
    zar = threading.Lock()
    befejezve = threading.Event()
    futasok = []

    def lassu(started_at, trigger, attempts):
        with zar:
            egyszerre.append(1)
            csucs.append(len(egyszerre))
        time.sleep(0.15)
        with zar:
            egyszerre.pop()
            futasok.append(1)
            if len(futasok) >= 2:
                befejezve.set()
        return packing.ExportOutcome(export_id=len(futasok), status="ok")

    monkeypatch.setattr(export_worker, "_run_attempt", lassu)

    munkas = export_worker.ExportWorker()
    munkas.start()
    try:
        munkas.request()
        time.sleep(0.05)
        munkas.request()  # futás közben érkezik -> utána jöjjön még egy
        assert befejezve.wait(timeout=5.0), "a második futás nem indult el"
    finally:
        munkas.stop()

    assert max(csucs) == 1  # soha nem futott kettő egyszerre
    assert len(futasok) == 2


# --------------------------------------------------------------------------
# Kézi futtatás
# --------------------------------------------------------------------------
def test_run_now_export_nelkul_hibat_dob():
    with pytest.raises(ExportError) as hiba:
        export_worker.run_now()
    assert "EXPORT" in str(hiba.value)


def test_run_now_sikeres_futast_rogzit(monkeypatch, export_beallitva):
    monkeypatch.setattr(export_worker, "fetch_export", lambda url, **k: b"nem szamit")
    monkeypatch.setattr(
        export_worker,
        "parse_export_detailed",
        lambda raw: ParseResult(
            orders=[ExportOrder(code="X1", status="Csomagolva")],
            columns=["code", "statusName", "itemPriceWithVat"],
            value_column="itempricewithvat",
        ),
    )

    eredmeny = export_worker.run_now(trigger="manual")

    assert eredmeny.ok is True
    assert eredmeny.order_count == 1
    with SessionLocal() as db:
        futas = db.scalar(select(ShoptetExport))
    assert futas.trigger == "manual"


def test_run_now_hibat_rogzit_es_nem_dob(monkeypatch, export_beallitva):
    def bukik(url, **kwargs):
        raise ExportError("Az export HTTP 404 hibát adott.")

    monkeypatch.setattr(export_worker, "fetch_export", bukik)

    eredmeny = export_worker.run_now(trigger="manual")

    assert eredmeny.ok is False
    assert "404" in eredmeny.error_message
    with SessionLocal() as db:
        assert db.scalar(select(func.count(ShoptetExport.id))) == 1


def test_a_kezi_gomb_a_feluletrol(admin, monkeypatch, export_beallitva):
    monkeypatch.setattr(export_worker, "fetch_export", lambda url, **k: b"nem szamit")
    monkeypatch.setattr(
        export_worker,
        "parse_export_detailed",
        lambda raw: ParseResult(orders=[ExportOrder(code="X1", status="Új")], columns=["code"]),
    )

    valasz = admin.post(
        "/efficiency/run-export", data={"mode": "week", "anchor": ""}, follow_redirects=False
    )
    assert valasz.status_code == 303
    assert "msg=" in valasz.headers["location"]

    with SessionLocal() as db:
        assert db.scalar(select(ShoptetExport)).status == "ok"
