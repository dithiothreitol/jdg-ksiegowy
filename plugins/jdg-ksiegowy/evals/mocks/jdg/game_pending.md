{
  "ok": true,
  "data": {
    "source": "https://powiatowka.com",
    "ksef_env": "prod",
    "count": 2,
    "to_issue": 1,
    "to_report": 0,
    "waiting": 0,
    "conflicts": 0,
    "to_fail": 1,
    "gross_to_issue": "49.00",
    "invoices": [
      {
        "id": "2f6a4c1e-8d3b-4f7a-9c2e-1b5d7e9f0a11",
        "kind": "invoice",
        "action": "issue",
        "number": "A3/11/2026",
        "corrects": null,
        "buyer": "Firma ABC Sp. z o.o.",
        "buyer_nip": "1234563218",
        "gross": "49.00",
        "sale_date": "2026-11-19",
        "requested_at": null,
        "ksef_number": null,
        "problem": null,
        "warnings": []
      },
      {
        "id": "7c1e9a2b-3d4f-4a5b-8c6d-0e1f2a3b4c5d",
        "kind": "invoice",
        "action": "fail",
        "number": null,
        "corrects": null,
        "buyer": "Jan Kowalski",
        "buyer_nip": null,
        "gross": "899.00",
        "sale_date": "2026-11-18",
        "requested_at": null,
        "ksef_number": null,
        "problem": "Kwoty 899,00 zł brutto (pozycja „Pakiet Diamentowy”, VAT 23%) nie da się uzyskać, licząc VAT od netto jak jdg. Taka faktura wymaga metody od brutto (art. 106e ust. 7–8 ustawy o VAT) — wystaw ją ręcznie.",
        "warnings": []
      }
    ],
    "note": "`jdg game sync` (po potwierdzeniu podsumowania) wystawi `issue`, wyśle do KSeF `send`, zgłosi w grze `report` i odeśle grze przyczynę `fail`."
  }
}
