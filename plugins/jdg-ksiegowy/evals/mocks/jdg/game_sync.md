---
error: true
---

{
  "ok": false,
  "error": {
    "code": "CONFIRMATION_REQUIRED",
    "message": "Czynność 'game.sync' wymaga potwierdzenia przez człowieka.",
    "hint": "Pokaż podsumowanie użytkownikowi; po akceptacji powtórz z --confirm 1a2b3c4d5e6f",
    "retryable": false,
    "details": {
      "action": "game.sync",
      "token": "1a2b3c4d5e6f",
      "summary": {
        "env": "prod",
        "gra": "https://powiatowka.com",
        "potwierdzenia": {"issued": "json", "failed": "json"},
        "do_wystawienia": [
          "A3/11/2026: Firma ABC Sp. z o.o. (NIP 1234563218), 49,00 zł"
        ],
        "odrzucone": [
          "7c1e9a2b-3d4f-4a5b-8c6d-0e1f2a3b4c5d: Jan Kowalski (osoba prywatna), 899,00 zł — wymaga metody od brutto, wystaw ręcznie"
        ],
        "brutto_do_wystawienia": "49.00"
      }
    }
  }
}
