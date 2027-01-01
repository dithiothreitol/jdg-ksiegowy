"""Dane JPK sprawdzane przed zgodą oraz przy wykorzystaniu przyjętego XML."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from lxml import etree

from jdg_ksiegowy.app.errors import ConfigMissingError, ConflictError, InvalidInputError
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.registry.repository import Filing, filing_xml
from jdg_ksiegowy.tax.jpk import V7mScope

Form = Literal["JPK_V7M", "JPK_EWP"]


@dataclass(frozen=True)
class VatRecords:
    controls: dict[str, str]
    amounts: dict[str, Decimal]


@dataclass(frozen=True)
class JpkFacts:
    form: Form
    year: int
    month: int | None
    purpose: int
    totals: dict[str, str]
    office: str
    income_period: tuple[date, date] | None = None
    records: VatRecords | None = None

    @property
    def scope(self) -> V7mScope | None:
        if self.form != "JPK_V7M":
            return None
        if not self.totals:
            return V7mScope.RECORDS
        return V7mScope.FULL if self.records else V7mScope.DECLARATION


def _text(root: etree._Element, path: str) -> str:
    value = root.findtext(path)
    if not value or not value.strip():
        raise InvalidInputError(f"Brak pola {path.split('}')[-1]} w JPK.")
    return value.strip()


def _ewp(root: etree._Element, header: etree._Element, purpose: int, office: str) -> JpkFacts:
    start = date.fromisoformat(_text(header, "{*}DataOd"))
    end = date.fromisoformat(_text(header, "{*}DataDo"))
    if start > end or start.year != end.year:
        raise InvalidInputError(
            "Okres JPK_EWP musi mieścić się w jednym roku i mieć poprawną kolejność dat."
        )
    count = _text(root, "{*}EWPCtrl/{*}LiczbaWierszy")
    total = _text(root, "{*}EWPCtrl/{*}SumaPrzychodow")
    rows = root.findall("{*}EWPWiersz")
    if int(count) != len(rows):
        raise InvalidInputError("LiczbaWierszy nie zgadza się z liczbą pozycji JPK_EWP.")
    revenue = Decimal(0)
    for row in rows:
        if not start <= date.fromisoformat(_text(row, "{*}K_3")) <= end:
            raise InvalidInputError("Data przychodu K_3 jest poza okresem JPK_EWP.")
        revenue += Decimal(_text(row, "{*}K_8"))
    if not revenue.is_finite() or revenue != Decimal(total):
        raise InvalidInputError("SumaPrzychodow nie zgadza się z sumą pozycji K_8 w JPK_EWP.")
    totals = {"SumaPrzychodow": total, "LiczbaWierszy": count}
    return JpkFacts("JPK_EWP", start.year, None, purpose, totals, office, (start, end))


def _records(node: etree._Element) -> VatRecords:
    # Reguły SprzedazCtrl i ZakupCtrl z opisu pól w schemacie V7M(3).
    amounts: dict[str, Decimal] = defaultdict(Decimal)
    controls: dict[str, str] = {}
    for kind, count in (("Sprzedaz", "LiczbaWierszySprzedazy"), ("Zakup", "LiczbaWierszyZakupow")):
        rows = node.findall(f"{{*}}{kind}Wiersz")
        controls[count] = _text(node, f"{{*}}{kind}Ctrl/{{*}}{count}")
        if int(controls[count]) != len(rows):
            raise InvalidInputError(f"{count} nie odpowiada liczbie wierszy JPK_V7M.")
        for row in rows:
            if kind == "Sprzedaz" and row.findtext("{*}TypDokumentu") == "FP":
                continue
            for field in row:
                tag = etree.QName(field).localname
                if tag.startswith("K_"):
                    amounts[tag] += Decimal(field.text or "0")

    def total(*numbers: int) -> Decimal:
        return sum((amounts[f"K_{number}"] for number in numbers), Decimal(0))

    due = total(16, 18, 20, 24, 26, 28, 30, 32, 33, 34) - total(35, 36, 360)
    deductible = total(41, 43, 44, 45, 46, 47)
    for kind, tag, expected in (
        ("Sprzedaz", "PodatekNalezny", due),
        ("Zakup", "PodatekNaliczony", deductible),
    ):
        controls[tag] = _text(node, f"{{*}}{kind}Ctrl/{{*}}{tag}")
        if Decimal(controls[tag]) != expected:
            raise InvalidInputError(f"{tag} nie odpowiada sumie wierszy JPK_V7M.")
    return VatRecords(controls, {k: v for k, v in amounts.items() if v})


def read_facts(xml: bytes) -> JpkFacts:
    """Sprawdź zakres obsługiwany przez rejestr JDG. Walidacja XSD jest osobnym krokiem."""
    if not settings.seller.nip:
        raise ConfigMissingError("Brak SELLER_NIP do porównania z JPK.")
    try:
        parser = etree.XMLParser(remove_comments=True, remove_pis=True, resolve_entities=False)
        root = etree.fromstring(xml, parser)
        nip = root.findtext("{*}Podmiot1/{*}OsobaFizyczna/{*}NIP")
        if not nip or nip.strip() != settings.seller.nip:
            raise ConflictError(
                "NIP podatnika w JPK jest nieobecny lub różni się od SELLER_NIP.",
                hint="Sprawdź Podmiot1 i wybór katalogu JDG_HOME dla tego podatnika.",
            )
        header = root.find("{*}Naglowek")
        if header is None:
            raise InvalidInputError("Brak nagłówka JPK.")
        purpose = int(_text(header, "{*}CelZlozenia"))
        office = _text(header, "{*}KodUrzedu")
        code = _text(header, "{*}KodFormularza")
        if purpose not in (1, 2) and not (code == "JPK_EWP" and purpose == 0):
            raise InvalidInputError("Nieobsługiwany cel złożenia JPK.")
        if code == "JPK_EWP":
            return _ewp(root, header, purpose, office)
        if code != "JPK_VAT":
            raise InvalidInputError("Nieobsługiwany formularz JPK.")
        year = int(_text(header, "{*}Rok"))
        month = int(_text(header, "{*}Miesiac"))
        date(year, month, 1)
        fields = root.find("{*}Deklaracja/{*}PozycjeSzczegolowe")
        node = root.find("{*}Ewidencja")
        if purpose == 1 and (fields is None or node is None):
            raise InvalidInputError("Pierwsze złożenie JPK_V7M wymaga deklaracji i ewidencji.")
        records = _records(node) if node is not None else None
        if fields is None:
            if records is None or root.find("{*}Deklaracja") is not None:
                raise InvalidInputError("Brak danych korekty JPK_V7M.")
            return JpkFacts("JPK_V7M", year, month, purpose, {}, office, records=records)
        totals = {
            "P_38": fields.findtext("{*}P_38") or "0",
            "P_48": fields.findtext("{*}P_48") or "0",
            "P_51": _text(fields, "{*}P_51"),
            "P_62": fields.findtext("{*}P_62") or "0",
        }
        if not all(Decimal(value).is_finite() for value in totals.values()):
            raise InvalidInputError("Nieprawidłowe kwoty VAT w JPK_V7M.")
        return JpkFacts("JPK_V7M", year, month, purpose, totals, office, records=records)
    except (etree.XMLSyntaxError, ValueError, ArithmeticError) as exc:
        raise InvalidInputError("Nieprawidłowe dane w pliku JPK.") from exc


def recorded_facts(filing: Filing) -> JpkFacts:
    try:
        facts = read_facts(filing_xml(filing))
    except InvalidInputError as exc:
        raise ConflictError(f"Nie można wykorzystać deklaracji {filing.id}. {exc}") from exc
    if (facts.form, facts.year, facts.month, facts.purpose) != (
        filing.form,
        filing.year,
        filing.month,
        filing.purpose,
    ):
        raise ConflictError(f"Nagłówek XML nie odpowiada wpisowi deklaracji {filing.id}.")
    return facts


def latest_declaration(accepted: Sequence[Filing]) -> tuple[Filing, JpkFacts]:
    """Od najnowszego wpisu. Pomiń tylko zweryfikowaną korektę samej ewidencji."""
    for filing in accepted:
        facts = recorded_facts(filing)
        if facts.scope != V7mScope.RECORDS:
            return filing, facts
    raise ConflictError("Brak przyjętej części deklaracyjnej za ten okres. Uzgodnij historię JPK.")
