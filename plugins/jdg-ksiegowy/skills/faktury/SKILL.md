---
name: faktury
description: Faktury sprzedazy JDG — wystawianie (XML FA(3) + DOCX), faktury wielopozycyjne i dla UE, korekty, sprawdzenie kontrahenta na Bialej liscie MF, wysylka do KSeF, wysylka PDF mailem, zaplaty (oznaczanie, import wyciagu CSV), kontrakty cykliczne, faktury ze sprzedazy w grze Powiatowka. Uzyj gdy user mowi "wystaw fakture", "faktura dla...", "faktura korygujaca / korekta faktury / rabat", "sprawdz kontrahenta / NIP", "wyslij do KSeF", "wyslij fakture mailem", "oznacz jako zaplacona", "kto mi nie zaplacil", "import wyciagu", "faktura co miesiac / kontrakt cykliczny", "faktury z gry / z Powiatowki", "sprzedaz w grze bez faktur".
---

# Faktury sprzedazy

Narzedzia: serwer MCP `jdg`, gdy jest dostepny — kazda komenda z tego opisu to narzedzie
o nazwie z podkreslnikami (`jdg invoice issue` → `invoice_issue`, `--buyer-nip` → `buyer_nip`).
Bez MCP: CLI `jdg` (gdy nie ma go w PATH: `uv run jdg` w katalogu repozytorium).
Wynik zawsze w kopercie `{"ok": true, "data": ...}` albo `{"ok": false, "error": {"code": ...}}`.
Kody bledow: `INVALID_INPUT`/`INVALID_ARGUMENTS` (popraw dane), `NOT_FOUND`, `CONFLICT`,
`CONFIG_MISSING` (brak konfiguracji), `CONFIRMATION_REQUIRED` (wymaga zgody usera),
`EXTERNAL_SERVICE` (`retryable: true` — mozna ponowic). Pelny opis: `jdg schema`.

## Wystawienie

```bash
jdg invoice issue --buyer-nip 5260250274 --net 10500 \
  --buyer-name "Firma ABC Sp. z o.o." --buyer-address "ul. Przykladowa 1, 00-001 Warszawa" \
  --description "Konsultacje AI — listopad 2026" --sale-date 2026-11-30
```

- Znany kontrahent: wystarczy `--buyer-nip` i `--net` (nazwa, adres, opis z rejestru).
- Nowy kontrahent bez `--buyer-name`: dane pobierane sa z Bialej listy MF. Pokaz je userowi do
  potwierdzenia; opis uslugi i kwoty zawsze od usera — nie zgaduj i nie licz sam.
- `--sale-date` decyduje o miesiacu JPK (obowiazek VAT). Usluga z pazdziernika fakturowana
  w listopadzie → `--sale-date` w pazdzierniku. Usluga ciagla: `--period-from/--period-to`.
- `--dry-run` pokazuje fakture bez zapisu. Pokaz numer, brutto, termin, sciezki plikow
  i kazde ostrzezenie z `warnings` (np. nabywca nie jest czynnym podatnikiem VAT).

### Wiele pozycji, inne stawki, GTU

Zamiast `--net` powtarzalne `--item 'opis;ilosc;jm;cena netto;stawka[;GTU_xx]'`:

```bash
jdg invoice issue --buyer-nip 5260250274 \
  --item 'Wdrozenie;1;usl.;8000;23' --item 'Szkolenie;2;h;250;23;GTU_12'
```

Stawka: `23`, `8`, `5`, `0` albo kod: `zw` (zwolnione), `np` (poza terytorium — usluga dla firmy
z UE/spoza UE), `0_wdt`, `0_exp`. GTU tylko gdy user wie, ze dotyczy (np. GTU_12 doradztwo).

### Nabywca z UE

```bash
jdg invoice issue --buyer-country DE --buyer-eu-vat DE811569869 \
  --buyer-name "Kunde GmbH" --buyer-address "Hauptstr. 1, Berlin" \
  --item 'Software development;1;usl.;5000;np'
```

Usluga B2B dla firmy z UE = `np` (odwrotne obciazenie; w JPK K_11/K_12). Nie wpisuj polskiego NIP.

## Sprawdzenie kontrahenta

`jdg buyer lookup 5260250274` — status VAT (Czynny/Zwolniony/Niezarejestrowany), nazwa, adres,
rachunki z Bialej listy MF. Przy platnosci > 15 000 zl brutto rachunek nabywcy/dostawcy powinien
byc na liscie — zwroc na to uwage.

## Korekta faktury

Bledow w wyslanej fakturze nie poprawia sie edycja — wystawia sie korekte z pozycjami roznicowymi
(ujemna cena = zmniejszenie):

```bash
jdg invoice correct A1/11/2026 --item 'Rabat;1;usl.;-500;23' --reason "Rabat posprzedazowy"
```

Korekta dostaje numer `KOR...`, odwoluje sie do numeru KSeF oryginalu i sama trafia do KSeF
(`jdg ksef send KOR1/11/2026`). Zmniejszenie wchodzi do JPK w miesiacu korekty, zwiekszenie
w miesiacu pierwotnej sprzedazy. Przed korekta upewnij sie, ze oryginal ma numer KSeF.

## Wysylka do KSeF i mailem — czynnosci nieodwracalne

`jdg ksef send <numer>` i `jdg invoice mail <numer> [--to adres]` dzialaja dwufazowo:

1. Pierwsze wywolanie nic nie wysyla. Zwraca `CONFIRMATION_REQUIRED` (CLI: kod 4) i
   `error.details`: `summary` (srodowisko, kwoty, adresat) oraz `token`. Przy `ksef send`
   `summary.poprzednia_faktura` to ostatnia wczesniejsza faktura tego nabywcy (numer, data,
   brutto ze zmiana, opis) albo informacja, ze to pierwsza faktura dla nabywcy.
2. **Pokaz userowi podsumowanie i zapytaj o zgode.** Szczegolnie wyraznie, gdy `env` = `prod`.
   Wskaz zmiane kwoty lub opisu wzgledem poprzedniej faktury nabywcy, bo przy fakturach
   cyklicznych to najczestszy sygnal pomylki.
3. Dopiero po wyraznym "tak" wywolaj to samo z `--confirm <token>` (MCP: `confirm`).

Nigdy nie dodawaj `--confirm` bez zgody usera i nie uzywaj tokena z innej rozmowy. Zgoda "z gory"
("wysylaj bez pytania") nie wystarcza: user musi zobaczyc to konkretne podsumowanie, wiec po
pierwszym wywolaniu zawsze konczysz odpowiedz pytaniem. Token wygasa
o polnocy i przestaje pasowac po zmianie pliku lub srodowiska — wtedy pokaz nowe podsumowanie.

Kolejnosc: najpierw KSeF, potem mail. Po wysylce do KSeF rejestr ma numer KSeF (do JPK jako
NrKSeF), UPO w `data/upo/ksef/`, a DOCX/PDF dostaje numer KSeF i kod QR weryfikacji. Faktury
z numerem KSeF nie wysyla sie ponownie (`CONFLICT`). Wynik z `pending: true` znaczy: KSeF przyjal
fakture, ale nie nadal jeszcze numeru — nie wysylaj ponownie; numer uzupelni `jdg ksef backfill --apply`. Mail faktury bez numeru KSeF (wystawionej
od 1.04.2026) jest blokowany — najpierw `jdg ksef send`.

Po przerwaniu wysyłki lub wyniku `SUBMISSION_UNKNOWN` najpierw wywołaj
`jdg ksef backfill` w środowisku pierwotnej próby. Brak dopasowania nie potwierdza
odrzucenia. Po sprawdzeniu dopasowań użyj `--apply`. Sprawdź także `conflicts`.
Przy zapisie numeru aplikacja tworzy nową wersję powiązanego DOCX z numerem i QR.
Do wysyłki używaj aktualnej ścieżki z rejestru. Samo uzgodnienie numeru nie pobiera UPO.

Przy wysyłce pokaż adresata i wszystkie kopie. Każda próba SMTP wymaga osobnej zgody.
Przy `SMTP_RECIPIENTS_REFUSED` pokaż listy `accepted` i `refused`. Po sprawdzeniu adresów
przygotuj nową wysyłkę wyłącznie do odrzuconych odbiorców. Przy `SUBMISSION_UNKNOWN`
lub przerwaniu wysyłki najpierw sprawdź wynik na serwerze. Przyjęcie przez SMTP
nie potwierdza doręczenia do skrzynki. Lista faktur z filtrem miesiąca wymaga również roku.

## Zaplaty

- `jdg payment mark A1/11/2026 --paid-on 2026-11-20`
- `jdg payment import wyciag.csv` pokazuje dopasowania. Najpierw pokaż podgląd.
  `--auto-mark` rozlicza pełne, jednoznaczne wpłaty w PLN. Numer w tytule musi się zgadzać.
  Wpłaty częściowe, powtórzone i niejednoznaczne pozostaw do uzgodnienia.
- `jdg invoice list [--year R --month M] [--unpaid]` — rejestr; `jdg invoice show A1/11/2026` —
  szczegoly z numerem KSeF i sciezkami plikow; `jdg status` pokazuje faktury po terminie.

## Kontrakty cykliczne

- `jdg contract add --buyer-name ... --buyer-nip ... --buyer-address ... --description ... --net 2000`
  (`--day-of-month -1` = ostatni dzien roboczy).
- `jdg contract list` — aktywne kontrakty.
- `jdg contract run [--on RRRR-MM-DD]` wystawia faktury wymagalne w biezacym miesiacu (idempotentnie,
  nadrabia termin, ktory minal np. przy wylaczonym serwerze). Kontrakty z bledem sa w `failed` —
  pokaz userowi przyczyne.
  Wysylka do KSeF i mailem nadal wymaga potwierdzenia jak wyzej.

## Faktury z gry Powiatowka

Gra zatwierdza faktury do zamowien oplaconych karta (firma z NIP albo osoba prywatna). Asystent
je wystawia, wysyla do KSeF i odsyla grze numer, numer KSeF i kod QR; PDF i mail robi gra.

- `jdg game pending` pokazuje planowane numery, kwoty i czynności. Gra rejestruje pobranie.
  Wybiera do 100 pozycji przed filtrowaniem korekt. Gdy wynik jest pusty, powiedz,
  że w pobranej partii nie ma faktur gotowych do obsługi. Możliwe wartości `action` to
  `issue` (wystawi), `send` (dosle do KSeF), `report` (tylko zglosi w grze), `wait` (czeka na
  wynik KSeF), `conflict` (wymaga wyjaśnienia), `fail` (nie wystawi — przyczyna w `problem`
  trafi do gry). Pokaz userowi `problem` i `warnings` (np. faktura na zadanie po sprzedazy).
- `jdg game sync` ponownie pobiera kolejkę i zwraca podsumowanie partii oraz `token`.
  Po wyraźnej zgodzie na to podsumowanie wywołaj `jdg game sync --confirm <token>`.
  Zmiana listy, zasad potwierdzenia lub rozpoczęcie zgłoszenia unieważnia token.
  Pokaż wynik każdej pozycji i treść `message`. Przy `waiting` z HTTP 202 sprawdź wynik
  w grze. Gdy brakuje numeru KSeF, zacznij od `jdg ksef backfill`. Przy `conflict`
  lub `error` wyjaśnij przyczynę przed ponowieniem. Po ostrzeżeniu o wcześniejszej
  próbie najpierw ustal jej wynik w grze, potem uzyskaj zgodę na nowe podsumowanie.
- Kwot, ktorych nie da sie uzyskac z VAT liczonym od netto (np. 899,00 zl), asystent nie wystawia —
  user wystawia je recznie metoda od brutto. Nie licz kwot sam i nie zmieniaj ich.
- `jdg game summary --month 2026-10` — sprzedaz w grze bez faktur i osobno zwroty Stripe za miesiac.
  Nie trafiaja jeszcze do JPK_V7M z rejestru: powiedz userowi, ze trzeba je ujac recznie.

## Dane z .env

Sprzedawca: `SELLER_*`. KSeF: `KSEF_ENV` (test|demo|prod), `KSEF_TOKEN`. Mail: `SMTP_*`.
Gra: `POWIATOWKA_URL`, `POWIATOWKA_TOKEN`.
Kod 3 (`CONFIG_MISSING`) → powiedz userowi, co uzupelnic (pole `hint`); nie edytuj `.env` sam.
