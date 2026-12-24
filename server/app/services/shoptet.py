"""Shoptet-export letöltése és feldolgozása.

Két dolog számít itt a legjobban:

1. **Az EXPORT link titkos.** A repó nyilvános, ezért a link nem kerülhet
   naplóba, hibaüzenetbe, adatbázisba vagy a felületre. A hibaüzeneteket nem
   a kivétel szövegéből építjük, hanem rögzített mondatokból, és ezen felül
   minden kifelé menő szöveg átmegy a `scrub()`-on.
2. **Vevői adatot nem tárolunk.** Az exportban lehet név, cím, e-mail,
   telefon – ezeket nem olvassuk ki és nem naplózzuk. Csak a rendelésszám,
   az állapot, a leadás dátuma és a tételek kellenek.
"""

from __future__ import annotations

import codecs
import csv
import io
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from xml.etree import ElementTree

from ..timeutil import parse_iso_to_utc

# A hat oszlop, ami nélkül az export nem használható.
REQUIRED_FIELDS = ("code", "date", "statusname", "itemname", "itemcode", "itemamount")

# Ezek nem termékek, hanem a rendelésre rakott díjak és kedvezmények.
NON_PRODUCT_PREFIXES = ("SHIPPING", "BILLING", "COUPON", "DISCOUNT")

MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
REDACTED = "«EXPORT link»"


class ExportError(Exception):
    """Már megtisztított, emberi nyelvű hibaüzenet.

    Amit ide adunk át, az kerül az adatbázisba és a felületre is, ezért soha
    nem tartalmazhat linket vagy nyers kivételszöveget.
    """


# --------------------------------------------------------------------------
# A link kitakarása
# --------------------------------------------------------------------------
def scrub(text: str, url: str | None = None) -> str:
    """Kitakarja az EXPORT linket (és a hostját) a szövegből.

    Második védvonal: a hibaüzeneteket amúgy is rögzített mondatokból
    építjük, de ha valahol mégis átszivárogna egy kivételszöveg, itt elakad.
    """
    if not text:
        return text

    from ..config import settings

    candidates = [url, settings.export_url]
    cleaned = text
    for candidate in candidates:
        if not candidate:
            continue
        cleaned = cleaned.replace(candidate, REDACTED)
        # A link darabjai külön is: séma nélkül, query nélkül, csak a host.
        without_scheme = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", candidate)
        if without_scheme:
            cleaned = cleaned.replace(without_scheme, REDACTED)
        base = without_scheme.split("?", 1)[0]
        if base:
            cleaned = cleaned.replace(base, REDACTED)
        host = base.split("/", 1)[0]
        if host and len(host) > 3:
            cleaned = cleaned.replace(host, REDACTED)

    # Bármilyen bennmaradt URL kitakarása, hogy semmiképp ne szökjön ki.
    cleaned = re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+", REDACTED, cleaned)
    return cleaned


# --------------------------------------------------------------------------
# Adatszerkezetek
# --------------------------------------------------------------------------
@dataclass
class ParseResult:
    """A feldolgozás eredménye és az, amit az exportról megtudtunk.

    Az oszlopnevekre azért van szükség, hogy a felület meg tudja mondani,
    melyik oszlopból jön az ár – és ha egyikből sem, mik közül lehet
    választani. Így nem kell kézzel megnyitni a CSV-t.
    """

    orders: list["ExportOrder"] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    value_column: str | None = None


@dataclass
class ExportItem:
    item_code: str
    item_name: str
    amount: int
    # A sor értéke forintban, ha az export tartalmaz árat. None, ha nincs.
    line_value: float | None = None


@dataclass
class ExportOrder:
    code: str
    status: str
    order_date: datetime | None = None
    items: list[ExportItem] = field(default_factory=list)

    @property
    def item_count(self) -> int:
        """Különböző termékek száma. 50 egyforma ellenállás = 1 tétel."""
        return len(self.items)

    @property
    def unit_count(self) -> int:
        """Összes mennyiség. 50 egyforma ellenállás = 50 darab."""
        return sum(item.amount for item in self.items)

    @property
    def value(self) -> float | None:
        """A csomag értéke, ha az exportban van ár. Különben None.

        Soha nem becslünk: ha nincs ár, a felület a költségoldalt mutatja,
        nem talál ki bevételt.
        """
        ertekek = [item.line_value for item in self.items if item.line_value is not None]
        return round(sum(ertekek), 2) if ertekek else None


# --------------------------------------------------------------------------
# Állapot-összevetés
# --------------------------------------------------------------------------
def normalize_status(value: str | None) -> str:
    """Kis/nagybetűtől, ékezettől és szóközöktől független alak."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_accents.casefold().split())


def is_packed_status(value: str | None, packed_statuses: tuple[str, ...]) -> bool:
    normalized = normalize_status(value)
    if not normalized:
        return False
    return any(normalized == normalize_status(candidate) for candidate in packed_statuses)


def is_product(item_code: str | None) -> bool:
    code = (item_code or "").strip().upper()
    if not code:
        return True  # névvel azonosított tétel is termék
    return not code.startswith(NON_PRODUCT_PREFIXES)


# --------------------------------------------------------------------------
# Dekódolás és formátumfelismerés
# --------------------------------------------------------------------------
def decode_bytes(raw: bytes) -> str:
    """UTF-8 (BOM-mal vagy anélkül), különben cp1250.

    A sorrend fontos: a cp1250 szinte bármilyen bájtsort elfogad, ezért
    előbb az UTF-8-at kell megpróbálni.
    """
    if raw.startswith(codecs.BOM_UTF8):
        return raw[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def _looks_like_html(text: str) -> bool:
    head = text.lstrip().lower()[:2000]
    if head.startswith("<!doctype html") or head.startswith("<html"):
        return True
    return "<html" in head or "<body" in head


def _looks_like_xml(text: str) -> bool:
    head = text.lstrip()[:200].lower()
    return head.startswith("<?xml") or head.startswith("<")


def _local_name(tag: str) -> str:
    """Névtér nélküli, kisbetűs elemnév."""
    return tag.rsplit("}", 1)[-1].strip().lower()


def _parse_date(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return parse_iso_to_utc(text)
    except ValueError:
        pass
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d.%m.%Y", "%Y.%m.%d."):
        try:
            return parse_iso_to_utc(datetime.strptime(text, pattern).isoformat())
        except ValueError:
            continue
    return None


def find_value_column(available: set[str]) -> str | None:
    """Melyik oszlopból jön a csomag értéke.

    Ha az ORDER_VALUE_COLUMN be van állítva, azt használjuk (és ha nincs az
    exportban, akkor nincs ár – nem keresgélünk tovább a háta mögött).
    Egyébként végigmegyünk az ismert Shoptet-oszlopneveken.
    """
    from ..config import ORDER_VALUE_COLUMN_CANDIDATES, settings

    if settings.order_value_column:
        return settings.order_value_column if settings.order_value_column in available else None
    for jelolt in ORDER_VALUE_COLUMN_CANDIDATES:
        if jelolt in available:
            return jelolt
    return None


def _parse_money(raw: str | None) -> float | None:
    """"1 234,56" / "1234.56" / "1 234 Ft" -> 1234.56. Hibásnál None."""
    text = (raw or "").strip()
    if not text:
        return None
    text = re.sub(r"[^0-9,.\-]", "", text)
    if not text:
        return None
    # Magyar alak: a vessző a tizedesjel, a pont ezreselválasztó lehet.
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def is_line_total_column(column: str | None) -> bool:
    """Sorérték-e az oszlop, vagy egységár.

    A `ORDER_VALUE_IS_LINE_TOTAL` felülbírál. Üresen hagyva a névből
    következtetünk: a "total"-t tartalmazó oszlop (pl. itemTotalPriceWithVat)
    a sor TELJES értéke, azt nem szabad megszorozni a mennyiséggel – abból
    a darabszám-szorosa jönne ki.
    """
    from ..config import settings

    if settings.order_value_is_line_total is not None:
        return settings.order_value_is_line_total
    return "total" in (column or "").lower()


def _line_value(raw: str | None, amount: int, column: str | None = None) -> float | None:
    """Egy tételsor értéke forintban."""
    ar = _parse_money(raw)
    if ar is None:
        return None
    if is_line_total_column(column):
        return round(ar, 2)
    return round(ar * max(amount, 0), 2)


def _parse_amount(raw: str | None) -> int:
    text = (raw or "").strip().replace(",", ".").replace(" ", "")
    if not text:
        return 0
    try:
        return max(int(round(float(text))), 0)
    except ValueError:
        return 0


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------
def _parse_csv(text: str) -> ParseResult:
    reader = csv.reader(io.StringIO(text), delimiter=";")
    try:
        header = next(reader)
    except StopIteration:
        return ParseResult()

    # A fejléc első cellájáról leszedjük az esetleg bennmaradt BOM-ot.
    header = [cell.strip().lstrip("\ufeff") for cell in header]
    index = {cell.lower(): position for position, cell in enumerate(header)}

    missing = [name for name in REQUIRED_FIELDS if name not in index]
    if missing:
        raise ExportError(
            "Az export nem tartalmazza a szükséges oszlopokat: "
            + ", ".join(sorted(missing))
            + ". Ellenőrizd az export beállítását a Shoptetben."
        )

    value_column = find_value_column(set(index))

    def cell(row: list[str], name: str) -> str:
        position = index[name]
        return row[position].strip() if position < len(row) else ""

    def value_cell(row: list[str]) -> str:
        if value_column is None:
            return ""
        position = index[value_column]
        return row[position].strip() if position < len(row) else ""

    orders: dict[str, ExportOrder] = {}
    for row in reader:
        if not any(value.strip() for value in row):
            continue
        code = cell(row, "code")
        if not code:
            continue

        order = orders.get(code)
        if order is None:
            order = orders[code] = ExportOrder(
                code=code,
                status=cell(row, "statusname"),
                order_date=_parse_date(cell(row, "date")),
            )
        elif not order.status:
            order.status = cell(row, "statusname")

        item_code = cell(row, "itemcode")
        item_name = cell(row, "itemname")
        if (item_code or item_name) and is_product(item_code):
            mennyiseg = _parse_amount(cell(row, "itemamount"))
            order.items.append(
                ExportItem(
                    item_code=item_code,
                    item_name=item_name,
                    amount=mennyiseg,
                    line_value=_line_value(value_cell(row), mennyiseg, value_column),
                )
            )
    return ParseResult(
        orders=list(orders.values()), columns=header, value_column=value_column
    )


# --------------------------------------------------------------------------
# XML
# --------------------------------------------------------------------------
def _parse_xml(text: str) -> ParseResult:
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise ExportError(f"Az export XML-je nem olvasható (sor {exc.position[0]}).") from exc

    seen_names: set[str] = set()
    for element in root.iter():
        seen_names.add(_local_name(element.tag))

    missing = [name for name in REQUIRED_FIELDS if name not in seen_names]
    if missing:
        raise ExportError(
            "Az export nem tartalmazza a szükséges mezőket: "
            + ", ".join(sorted(missing))
            + ". Ellenőrizd az export beállítását a Shoptetben."
        )

    def child_text(element, name: str) -> str:
        for candidate in element:
            if _local_name(candidate.tag) == name:
                return (candidate.text or "").strip()
        return ""

    value_column = find_value_column(seen_names)

    def has_item_fields(element) -> bool:
        return any(
            _local_name(candidate.tag) in ("itemcode", "itemname") for candidate in element
        )

    orders: dict[str, ExportOrder] = {}
    for element in root.iter():
        code = child_text(element, "code")
        if not code:
            continue

        order = orders.get(code)
        if order is None:
            order = orders[code] = ExportOrder(
                code=code,
                status=child_text(element, "statusname"),
                order_date=_parse_date(child_text(element, "date")),
            )

        # A tételek rendszerint külön gyerekelemek; ha nincsenek, a rendelés
        # maga hordozza az egyetlen tételt (a CSV-hez hasonló, lapos alak).
        item_elements = [candidate for candidate in element if has_item_fields(candidate)]
        if not item_elements and has_item_fields(element):
            item_elements = [element]

        for item_element in item_elements:
            item_code = child_text(item_element, "itemcode")
            item_name = child_text(item_element, "itemname")
            if (item_code or item_name) and is_product(item_code):
                mennyiseg = _parse_amount(child_text(item_element, "itemamount"))
                order.items.append(
                    ExportItem(
                        item_code=item_code,
                        item_name=item_name,
                        amount=mennyiseg,
                        line_value=_line_value(
                            child_text(item_element, value_column) if value_column else "",
                            mennyiseg,
                            value_column,
                        ),
                    )
                )
    return ParseResult(
        orders=list(orders.values()),
        columns=sorted(seen_names),
        value_column=value_column,
    )


# --------------------------------------------------------------------------
# Belépési pontok
# --------------------------------------------------------------------------
def parse_export_detailed(raw: bytes) -> ParseResult:
    """Nyers bájtokból rendelések + amit az export oszlopairól megtudtunk."""
    if not raw.strip():
        raise ExportError("Az export üres választ adott.")

    text = decode_bytes(raw)

    if _looks_like_html(text):
        raise ExportError(
            "Az export HTML oldalt adott vissza CSV vagy XML helyett – "
            "a link valószínűleg lejárt vagy hibás. Kérj újat a Shoptetben."
        )

    if _looks_like_xml(text):
        return _parse_xml(text)

    return _parse_csv(text)


def parse_export(raw: bytes) -> list[ExportOrder]:
    """Csak a rendelések. A formátumot tartalom szerint ismerjük fel."""
    return parse_export_detailed(raw).orders


def silence_http_logging() -> None:
    """Elnémítja a HTTP könyvtárak kérés-naplóját.

    A httpx INFO szinten kiírja minden kérés TELJES URL-jét, benne a
    tokennel. A saját kódunk sehol nem naplózza a linket, de enélkül a
    könyvtár megtenné helyettünk – és a repó nyilvános.
    """
    for nev in ("httpx", "httpcore"):
        naplozo = logging.getLogger(nev)
        if naplozo.level < logging.WARNING:
            naplozo.setLevel(logging.WARNING)


def fetch_export(url: str, timeout_seconds: float = 60.0) -> bytes:
    """Letölti az exportot. Hiba esetén ExportError, link nélküli üzenettel."""
    import httpx

    silence_http_logging()

    try:
        with httpx.Client(timeout=timeout_seconds, follow_redirects=True) as client:
            response = client.get(url)
    except httpx.TimeoutException as exc:
        raise ExportError(f"Az export letöltése időtúllépéssel leállt ({timeout_seconds:.0f} mp).") from exc
    except httpx.HTTPError as exc:
        # Szándékosan nem a kivétel szövegét adjuk tovább: abban benne lehet a link.
        raise ExportError("Az export nem érhető el (hálózati hiba).") from exc

    if response.status_code != 200:
        raise ExportError(f"Az export HTTP {response.status_code} hibát adott.")

    raw = response.content
    if len(raw) > MAX_DOWNLOAD_BYTES:
        raise ExportError("Az export nagyobb a megengedettnél (64 MB).")
    return raw
