"""Mapowanie metadanych faktur z KSeF -> koszt domenowy (Expense).

Czysta logika domenowa: zero sieci, zero DB. Wejscie to surowy InvoiceMetadata
z ksef2; wyjscie to Expense gotowy do ExpenseRepository.save().

Decyzje (patrz plan):
- receive_date = data przyjecia w KSeF (decyduje o miesiacu JPK_V7M),
- vat_deduction_pct = 100 domyslnie (NIE auto-50 dla paliwa — user dopytywany),
- vat_rate liczona z agregatow (informacyjna; JPK liczy z kwot, nie ze stawki).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from jdg_ksiegowy.expenses.models import Expense, ExpenseCategory

if TYPE_CHECKING:
    from ksef2.models import InvoiceMetadata

# Stacje paliw -> kategoria PALIWO (heurystyka po nazwie sprzedawcy).
_FUEL_SELLERS = (
    "shell",
    "orlen",
    "bp ",
    "circle k",
    "circlek",
    "moya",
    "amic",
    "lotos",
    "petrolis",
)
# Typowe stawki VAT w PL — odchylenie sygnalizuje fakture wielostawkowa.
_KNOWN_VAT_RATES = {Decimal("0"), Decimal("5"), Decimal("8"), Decimal("23")}

_CENT = Decimal("0.01")


def _dec(value: float) -> Decimal:
    """float (agregaty z SDK) -> Decimal zaokraglony do groszy."""
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _infer_category(seller_name: str) -> ExpenseCategory:
    low = seller_name.casefold()
    if any(tag in low for tag in _FUEL_SELLERS):
        return ExpenseCategory.PALIWO
    return ExpenseCategory.INNE


def needs_manual_review(meta: InvoiceMetadata) -> str | None:
    """Powod, dla ktorego faktury NIE nalezy auto-zapisywac (albo None).

    Korekty (rezim okresu in minus), waluty obce (przeliczenie kursu) oraz
    samofakturowanie wymagaja swiadomej decyzji uzytkownika.
    """
    if meta.invoice_type.startswith("kor"):
        return "korekta (reżim okresu in minus — obsłuż ręcznie)"
    if (meta.currency or "PLN") != "PLN":
        return f"waluta {meta.currency} (wymaga przeliczenia na PLN)"
    if meta.is_self_invoicing:
        return "samofakturowanie (czy to koszt?)"

    # Kontrola arytmetyczna: netto + VAT musi dac brutto. Rozjazd oznacza, ze
    # agregaty nie sa w jednej jednostce — KSeF przy fakturach walutowych podaje
    # vatAmount juz przeliczony na PLN (P_14_1W), a netto/brutto w walucie faktury.
    net, vat, gross = _dec(meta.net_amount), _dec(meta.vat_amount), _dec(meta.gross_amount)
    if abs(net + vat - gross) > _CENT:
        return (
            f"niespójne kwoty: netto {net} + VAT {vat} != brutto {gross} "
            "(możliwe kwoty w różnych walutach — sprawdź XML)"
        )
    if net > 0 and _effective_vat_rate(net, vat) not in _KNOWN_VAT_RATES:
        return (
            f"nietypowa stawka VAT {_effective_vat_rate(net, vat)}% "
            "(faktura wielostawkowa? — zweryfikuj XML)"
        )
    return None


def _effective_vat_rate(net: Decimal, vat: Decimal) -> Decimal:
    """Stawka wyliczona z agregatow; 0 dla faktury zerowej (np. zaliczkowej)."""
    if net == 0:
        return Decimal("0")
    return (vat / net * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def metadata_to_expense(
    meta: InvoiceMetadata,
    *,
    xml_path: str | None = None,
    env: str | None = None,
    category: ExpenseCategory | None = None,
    vat_deduction_pct: Decimal = Decimal("100"),
) -> Expense:
    """Zmapuj metadane faktury KSeF na Expense (bez zapisu do DB)."""
    net = _dec(meta.net_amount)
    vat = _dec(meta.vat_amount)
    vat_rate = _effective_vat_rate(net, vat)

    cat = category if category is not None else _infer_category(meta.seller.name or "")
    seller_nip = meta.seller.nip or ""

    notes: list[str] = []
    if vat_rate not in _KNOWN_VAT_RATES:
        notes.append(f"multi-rate?: efektywna stawka {vat_rate}% — zweryfikuj XML")
    if cat in (ExpenseCategory.PALIWO, ExpenseCategory.SAMOCHOD) and vat_deduction_pct == Decimal(
        "100"
    ):
        notes.append("auto osobowe? rozważ --vat-deduction-pct 50")

    # id wg konwencji add.py; fallback na ksef_number gdy sprzedawca bez NIP (zagraniczny).
    record_id = f"{seller_nip}-{meta.invoice_number}" if seller_nip else meta.ksef_number
    if env:
        record_id = f"ksef:{env}:{record_id}"

    return Expense(
        id=record_id,
        seller_name=meta.seller.name or "",
        seller_nip=seller_nip,
        seller_country="PL",
        document_number=meta.invoice_number,
        issue_date=meta.issue_date,
        receive_date=meta.acquisition_date.date(),  # wplyw do KSeF -> miesiac JPK
        description="",
        category=cat,
        total_net=net,
        total_vat=vat,
        vat_rate=vat_rate,
        vat_deduction_pct=vat_deduction_pct,
        file_path=xml_path,
        notes="; ".join(notes) or None,
        ksef_number=meta.ksef_number,
        ksef_env=env,
    )
