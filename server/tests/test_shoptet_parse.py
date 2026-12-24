"""Shoptet-export feldolgozása: kódolás, formátum, hibák, titoktartás.

Minden eset kitalált adattal, hálózat nélkül.
"""

from __future__ import annotations

import logging

import pytest

from app.config import settings
from app.services import shoptet

FEJLEC = "code;date;statusName;itemName;itemCode;itemAmount"


def csv_bytes(sorok: list[str], kodolas: str = "utf-8", bom: bool = False) -> bytes:
    szoveg = "\r\n".join([FEJLEC, *sorok]) + "\r\n"
    nyers = szoveg.encode(kodolas)
    return b"\xef\xbb\xbf" + nyers if bom else nyers


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------
def test_csv_egy_rendeles_tobb_sorral():
    """Egy rendelés több sor, soronként egy tétellel."""
    nyers = csv_bytes(
        [
            "2026001;2026-12-01 10:00:00;Csomagolva;Ellenállás 10k;R10K;50",
            "2026001;2026-12-01 10:00:00;Csomagolva;Kondenzátor;C100;3",
            "2026002;2026-12-01 11:00:00;Új;Szenzor;S1;1",
        ]
    )
    rendelesek = {rendeles.code: rendeles for rendeles in shoptet.parse_export(nyers)}

    assert set(rendelesek) == {"2026001", "2026002"}
    elso = rendelesek["2026001"]
    assert elso.status == "Csomagolva"
    # 50 egyforma ellenállás + 3 kondenzátor = 2 tétel, 53 darab
    assert elso.item_count == 2
    assert elso.unit_count == 53
    assert elso.order_date is not None


def test_csv_cp1250_kodolassal():
    """A magyar ékezetek cp1250-ben is helyesen jönnek át."""
    nyers = csv_bytes(
        ["2026010;2026-12-01;KÉRDŐÍV;Fűrészlap árvíztűrő;F1;2"], kodolas="cp1250"
    )
    rendeles = shoptet.parse_export(nyers)[0]

    assert rendeles.status == "KÉRDŐÍV"
    assert rendeles.items[0].item_name == "Fűrészlap árvíztűrő"


def test_csv_utf8_bom_mal():
    rendeles = shoptet.parse_export(
        csv_bytes(["2026011;2026-12-01;Csomagolva;Árucikk;A1;1"], bom=True)
    )[0]
    assert rendeles.code == "2026011"
    assert rendeles.items[0].item_name == "Árucikk"


def test_a_nem_termek_tetelek_kimaradnak():
    nyers = csv_bytes(
        [
            "2026020;2026-12-01;Csomagolva;Termék;ABC1;2",
            "2026020;2026-12-01;Csomagolva;Szállítás;SHIPPING_GLS;1",
            "2026020;2026-12-01;Csomagolva;Utánvét;BILLING_COD;1",
            "2026020;2026-12-01;Csomagolva;Kupon;COUPON_X;1",
            "2026020;2026-12-01;Csomagolva;Kedvezmény;DISCOUNT_5;1",
        ]
    )
    rendeles = shoptet.parse_export(nyers)[0]

    assert rendeles.item_count == 1
    assert rendeles.unit_count == 2
    assert rendeles.items[0].item_code == "ABC1"


def test_hianyzo_oszlop_hiba_nem_csendes_nulla():
    nyers = "code;date;statusName;itemName\r\n2026030;2026-12-01;Csomagolva;Valami\r\n".encode()
    with pytest.raises(shoptet.ExportError) as hiba:
        shoptet.parse_export(nyers)

    uzenet = str(hiba.value)
    assert "itemcode" in uzenet and "itemamount" in uzenet
    assert "oszlopokat" in uzenet


def test_ures_export_hiba():
    with pytest.raises(shoptet.ExportError):
        shoptet.parse_export(b"   ")


# --------------------------------------------------------------------------
# XML
# --------------------------------------------------------------------------
XML = """<?xml version="1.0" encoding="UTF-8"?>
<orders>
  <order>
    <code>2026100</code>
    <date>2026-12-01T10:00:00+01:00</date>
    <statusName>Csomagolva</statusName>
    <orderItem><itemName>Ellenállás</itemName><itemCode>R10K</itemCode><itemAmount>50</itemAmount></orderItem>
    <orderItem><itemName>Szállítás</itemName><itemCode>SHIPPING_GLS</itemCode><itemAmount>1</itemAmount></orderItem>
  </order>
  <order>
    <code>2026101</code>
    <date>2026-12-01T11:00:00+01:00</date>
    <statusName>Új</statusName>
    <orderItem><itemName>Szenzor</itemName><itemCode>S1</itemCode><itemAmount>2</itemAmount></orderItem>
  </order>
</orders>
"""


def test_xml_feldolgozas():
    rendelesek = {rendeles.code: rendeles for rendeles in shoptet.parse_export(XML.encode())}

    assert set(rendelesek) == {"2026100", "2026101"}
    elso = rendelesek["2026100"]
    assert elso.status == "Csomagolva"
    assert elso.item_count == 1  # a szállítás nem termék
    assert elso.unit_count == 50
    assert elso.order_date is not None


def test_xml_hianyzo_mezo_hiba():
    hianyos = """<?xml version="1.0"?><orders><order>
      <code>1</code><date>2026-12-01</date><statusName>Csomagolva</statusName>
    </order></orders>"""
    with pytest.raises(shoptet.ExportError) as hiba:
        shoptet.parse_export(hianyos.encode())
    assert "itemcode" in str(hiba.value)


# --------------------------------------------------------------------------
# HTML válasz
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tartalom",
    [
        b"<!DOCTYPE html>\n<html><body>Lejart link</body></html>",
        b"<html><head><title>404</title></head><body>nincs</body></html>",
        b"\n  <HTML><BODY>Bejelentkezes</BODY></HTML>",
    ],
)
def test_html_valasz_hiba_nem_ures_export(tartalom):
    with pytest.raises(shoptet.ExportError) as hiba:
        shoptet.parse_export(tartalom)

    uzenet = str(hiba.value)
    assert "HTML" in uzenet
    assert "lejárt" in uzenet


# --------------------------------------------------------------------------
# Állapot-összevetés
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "allapot",
    ["Csomagolva", "csomagolva", "  CSOMAGOLVA  ", "KÉRDŐÍV", "kerdoiv", "Kérdőív"],
)
def test_csomagolt_allapot_felismerese(allapot):
    assert shoptet.is_packed_status(allapot, ("Csomagolva", "KÉRDŐÍV")) is True


@pytest.mark.parametrize("allapot", ["Új", "Feldolgozás alatt", "", None, "Csomagolasra var"])
def test_nem_csomagolt_allapot(allapot):
    assert shoptet.is_packed_status(allapot, ("Csomagolva", "KÉRDŐÍV")) is False


def test_a_packed_statuses_felulirhato():
    assert shoptet.is_packed_status("Kiszedve", ("Kiszedve",)) is True
    assert shoptet.is_packed_status("Csomagolva", ("Kiszedve",)) is False


# --------------------------------------------------------------------------
# A link nem szivároghat ki
# --------------------------------------------------------------------------
TITKOS = "https://titkos.myshoptet.com/export/orders.csv?partnerId=12345&hash=SUPERSECRET"


@pytest.fixture
def export_beallitva():
    object.__setattr__(settings, "export_url", TITKOS)
    try:
        yield TITKOS
    finally:
        object.__setattr__(settings, "export_url", "")


def test_a_link_kitakarodik_a_szovegbol(export_beallitva):
    tisztitott = shoptet.scrub(f"hiba a letöltéskor: {TITKOS} (timeout)")

    assert TITKOS not in tisztitott
    assert "SUPERSECRET" not in tisztitott
    assert "titkos.myshoptet.com" not in tisztitott
    assert "12345" not in tisztitott
    assert "timeout" in tisztitott  # a hasznos rész megmarad


def test_a_link_reszletei_sem_maradnak_benne(export_beallitva):
    for darab in (
        TITKOS,
        TITKOS.removeprefix("https://"),
        "titkos.myshoptet.com/export/orders.csv",
        "titkos.myshoptet.com",
    ):
        assert "myshoptet" not in shoptet.scrub(f"valami {darab} valami")


def test_barmilyen_url_kitakarodik_akkor_is_ha_nem_az_export():
    assert "http" not in shoptet.scrub("letöltés innen: https://masik.example.com/a/b?c=d")


def test_a_letoltesi_hiba_nem_tartalmazza_a_linket(export_beallitva, caplog):
    """A hálózati hiba üzenete rögzített mondat, nem a kivétel szövege."""
    import httpx

    def robbano_get(self, url, **kwargs):
        raise httpx.ConnectError(f"nem sikerült csatlakozni ide: {url}")

    eredeti = httpx.Client.get
    httpx.Client.get = robbano_get
    try:
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(shoptet.ExportError) as hiba:
                shoptet.fetch_export(TITKOS, timeout_seconds=1)
    finally:
        httpx.Client.get = eredeti

    uzenet = str(hiba.value)
    assert TITKOS not in uzenet
    assert "SUPERSECRET" not in uzenet
    assert "myshoptet" not in uzenet
    assert "SUPERSECRET" not in caplog.text


def test_a_httpx_naplozoja_nem_irhatja_ki_a_linket():
    """A httpx INFO szinten a teljes URL-t naplózná, benne a tokennel.

    Ezt élesben találtam meg: a saját kódunk sehol nem írja ki a linket, de
    a könyvtár megtette helyettünk. A repó nyilvános, ezért ez szivárgás.
    """
    import logging

    import app.main  # noqa: F401 - az induláskori elnémítás itt fut le

    for nev in ("httpx", "httpcore"):
        assert logging.getLogger(nev).level >= logging.WARNING, nev


def test_a_nemitas_idempotens_es_nem_halkit_tul():
    import logging

    naplozo = logging.getLogger("httpx")
    naplozo.setLevel(logging.ERROR)  # valaki szigorúbbra állította
    shoptet.silence_http_logging()
    assert naplozo.level == logging.ERROR  # nem lazítunk rajta

    naplozo.setLevel(logging.INFO)
    shoptet.silence_http_logging()
    assert naplozo.level == logging.WARNING


# --------------------------------------------------------------------------
# A csomag értéke (ha az export tartalmaz árat)
# --------------------------------------------------------------------------
def test_ar_nelkul_nincs_ertek():
    rendeles = shoptet.parse_export(csv_bytes(["A1;2026-12-01;Csomagolva;X;R1;3"]))[0]
    assert rendeles.value is None  # soha nem becslünk


def test_az_ar_oszlop_automatikusan_megtalalodik():
    nyers = (
        "code;date;statusName;itemName;itemCode;itemAmount;itemPriceWithVat\r\n"
        "A1;2026-12-01;Csomagolva;Ellenállás;R1;50;12,5\r\n"
        "A1;2026-12-01;Csomagolva;Szállítás;SHIPPING_X;1;1500\r\n"
    ).encode()
    rendeles = shoptet.parse_export(nyers)[0]

    assert rendeles.value == 625.0  # 50 × 12,5; a szállítás nem termék
    assert rendeles.item_count == 1


def test_magyar_es_angol_szamformatum():
    assert shoptet._parse_money("1 234,56") == 1234.56
    assert shoptet._parse_money("1234.56") == 1234.56
    assert shoptet._parse_money("1.234,56") == 1234.56
    assert shoptet._parse_money("12 500 Ft") == 12500.0
    assert shoptet._parse_money("") is None
    assert shoptet._parse_money("nincs") is None


def test_az_ar_oszlop_nevet_meg_lehet_adni(monkeypatch):
    from app.config import settings

    object.__setattr__(settings, "order_value_column", "sajatar")
    try:
        nyers = (
            "code;date;statusName;itemName;itemCode;itemAmount;itemPrice;sajatAr\r\n"
            "A1;2026-12-01;Csomagolva;X;R1;2;999;100\r\n"
        ).encode()
        # A megadott oszlop nyer, nem az automatikusan talált itemPrice.
        assert shoptet.parse_export(nyers)[0].value == 200.0
    finally:
        object.__setattr__(settings, "order_value_column", "")


def test_sorertek_oszlop_eseten_nem_szorzunk():
    """A "total" nevű oszlop a sor teljes értéke -- nem szorozzuk a mennyiséggel.

    Élesben az itemTotalPriceWithVat oszlopot találta meg az automatika.
    Szorzással egy 50 darabos sor ötvenszeres összeget adott volna.
    """
    nyers = (
        "code;date;statusName;itemName;itemCode;itemAmount;itemTotalPriceWithVat\r\n"
        "A1;2026-12-01;Csomagolva;X;R1;50;6250\r\n"
    ).encode()
    assert shoptet.parse_export(nyers)[0].value == 6250.0


def test_egysegar_oszlopot_viszont_szorozzuk():
    nyers = (
        "code;date;statusName;itemName;itemCode;itemAmount;itemPriceWithVat\r\n"
        "A1;2026-12-01;Csomagolva;X;R1;50;125\r\n"
    ).encode()
    assert shoptet.parse_export(nyers)[0].value == 6250.0


def test_a_sorertek_kezzel_felulbirálhato():
    from app.config import settings

    # A név egységárat sugall, de mi tudjuk, hogy sorérték.
    object.__setattr__(settings, "order_value_is_line_total", True)
    try:
        nyers = (
            "code;date;statusName;itemName;itemCode;itemAmount;itemPriceWithVat\r\n"
            "A1;2026-12-01;Csomagolva;X;R1;50;6250\r\n"
        ).encode()
        assert shoptet.parse_export(nyers)[0].value == 6250.0
    finally:
        object.__setattr__(settings, "order_value_is_line_total", None)


def test_a_szorzas_is_kikenyszerithetо():
    from app.config import settings

    object.__setattr__(settings, "order_value_is_line_total", False)
    try:
        nyers = (
            "code;date;statusName;itemName;itemCode;itemAmount;itemTotalPrice\r\n"
            "A1;2026-12-01;Csomagolva;X;R1;2;100\r\n"
        ).encode()
        assert shoptet.parse_export(nyers)[0].value == 200.0
    finally:
        object.__setattr__(settings, "order_value_is_line_total", None)


@pytest.mark.parametrize(
    "oszlop,sorertek",
    [
        ("itemTotalPriceWithVat", True),
        ("itemTotalPrice", True),
        ("totalPrice", True),
        ("itemPriceWithVat", False),
        ("itemPrice", False),
        ("price", False),
    ],
)
def test_az_oszlopnevbol_kovetkeztetunk(oszlop, sorertek):
    assert shoptet.is_line_total_column(oszlop) is sorertek


def test_xml_bol_is_kiolvassuk_az_arat():
    xml = """<?xml version="1.0"?><orders><order>
      <code>A1</code><date>2026-12-01</date><statusName>Csomagolva</statusName>
      <orderItem><itemName>X</itemName><itemCode>R1</itemCode>
        <itemAmount>3</itemAmount><itemPriceWithVat>100</itemPriceWithVat></orderItem>
    </order></orders>"""
    assert shoptet.parse_export(xml.encode())[0].value == 300.0
