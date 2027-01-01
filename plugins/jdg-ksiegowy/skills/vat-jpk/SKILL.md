---
name: vat-jpk
description: Deklaracja VAT JPK_V7M (miesiecznie) i ewidencja JPK_EWP (rocznie) — budowa z rejestru, walidacja XSD, wysylka do bramki MF z UPO, status, korekty. Uzyj gdy user mowi "wygeneruj JPK", "JPK za pazdziernik", "deklaracja VAT", "wyslij JPK do MF", "zloz deklaracje", "korekta JPK", "biuro wyslalo zerowa deklaracje", "ewidencja przychodow / JPK_EWP", "czy MF przyjelo".
---

# JPK_V7M i JPK_EWP

Narzedzia: serwer MCP `jdg`, gdy jest dostepny — kazda komenda z tego opisu to narzedzie
o nazwie z podkreslnikami (`jdg invoice issue` → `invoice_issue`, `--buyer-nip` → `buyer_nip`).
Bez MCP: CLI `jdg` (gdy nie ma go w PATH: `uv run jdg` w katalogu repozytorium).
Kontrakt wyniku i kody bledow: `jdg schema`.

## Budowa

```bash
jdg jpk build                                # poprzedni miesiac (domyslnie)
jdg jpk build --year 2026 --month 10
jdg jpk build-ewp --year 2026                # ewidencja ryczaltu, sklada sie do 30.04
jdg jpk validate data/jpk/JPK_V7M_2026_10.xml
```

Wynik zawiera P_38 (`vat_due`), P_39 (`vat_carry_forward` — nadwyzka z poprzedniej deklaracji,
pobierana automatycznie z P_62 poprzedniego okresu), P_48 (`vat_deductible`), P_51 (`vat_to_pay`),
P_62 (`vat_surplus` — przechodzi na nastepny miesiac) i `xsd_valid`.
`invoice_count == 0` → ostrzez usera (brak faktur albo zly miesiac).
Faktury z numerem KSeF dostaja w JPK `NrKSeF`, pozostale `BFK` — przed budowa sprawdz, czy
faktury z okresu zostaly wyslane do KSeF. Sprzedaz z kodami `np`, `zw`, `0_wdt`, `0_exp`
trafia do wlasciwych pol (K_11/K_12, K_10, K_21, K_22); GTU z pozycji faktury.

## Wysylka — nieodwracalna

Przed zgodą pokaż końcówkę NIP i `KodUrzedu`. W przypadku konfliktu NIP
sprawdź wybór katalogu `JDG_HOME` dla podatnika. Zachowaj oryginalny XML.
Walidacja XSD sama nie potwierdza zgodności z rejestrem.

Przy EWP pokaż `zakres`, `LiczbaWierszy`, `SumaPrzychodow` i rozbieżności
z fakturami. Do ponownego zbudowania użyj `jdg jpk build-ewp`. Każda korekta
roczna ma cel 2. Dla EWP(4) na żądanie użyj celu 0 i dokładnych dat z żądania.
Przykład budowy pliku za październik 2026 r.

```bash
jdg jpk build-ewp --year 2026 --on-request --date-from 2026-10-01 --date-to 2026-10-31
```

W MCP podaj `on_request=true`, `year`, `date_from` i `date_to`. Sprawdź
w podglądzie `cel` równy `na żądanie`, `DocumentType` równy `JPKAH`,
obie daty, kod urzędu oraz kwoty. Nie łącz tego trybu z korektą roczną.
Okres obejmujący kilka lat przekaż operatorowi do uzgodnienia.

Jeżeli masz identyfikator żądania, podaj go w obu wywołaniach `jpk_submit`
jako `request_id` lub w CLI jako `--request-id`. Pokaż oznaczenie sprawy
przy zatwierdzaniu. Identyfikator jest lokalny. Nie wymyślaj oznaczenia
ani nie zmieniaj go w celu ponowienia wysyłki. Przy ostrzeżeniu
`ten_sam_plik_w_innych_sprawach` sprawdź z użytkownikiem, czy żądania
są odrębne. Każde wymaga osobnej zgody. Gdy brakuje identyfikatora przy
powtórzonym zakresie, uzgodnij poprzednią wysyłkę z operatorem.

```bash
# Ustaw JPK_PATH na file_path sprawdzonej wersji deklaracji.
jdg jpk submit "$JPK_PATH"
# Dopiero po akceptacji użytkownika podstaw token z tego podsumowania.
jdg jpk submit "$JPK_PATH" --confirm "$TOKEN"
```

1. Pierwsze wywolanie (bez `--confirm` / `confirm`) waliduje XSD i zwraca podsumowanie (formularz, okres, cel, P_38/P_48/P_51/P_62,
   srodowisko) oraz token. Nic nie wysyla. W podsumowaniu sa tez:
   - `poprzednio` — obowiazujaca deklaracja do porownania (przy zlozeniu: za poprzedni okres,
     przy korekcie: korygowana) z wartoscia i zmiana kazdego pola, albo informacja, ze jej brak;
   - `uwaga` (tylko przy rozbieznosci) — kwoty pliku roznia sie od rejestru, np. deklaracja
     zerowa mimo faktur za okres albo plik zbudowany przed dopisaniem faktury.
2. **Pokaz podsumowanie razem ze zmianami wzgledem `poprzednio` i zapytaj usera o zgode.**
   `env: prod` = realna deklaracja w urzedzie. Pole `uwaga` pokaz na poczatku i zapytaj wprost,
   czy wysylac mimo niego; zwykle wlasciwe jest przebudowanie pliku (`jdg jpk build`).
3. Dopiero po wyraznym "tak" na to podsumowanie — `--confirm <token>`. Nigdy bez zgody; zgoda
   "z gory", zanim user zobaczyl podsumowanie, nie wystarcza.

Przy `submitted` lub `uncertain` sprawdź `jdg jpk status --reference <numer>` albo
`jdg jpk status --year 2026 --month 10`. W MCP użyj `jpk_status`. Błąd pobierania
statusu nie potwierdza odrzucenia. Przy braku referencji lub utrzymującym się
`submitting` uzgodnij wynik z operatorem. Nie powtarzaj wysyłki.

`accepted` oznacza przyjęcie przez MF. Sprawdź oddzielnie `upo_path` i `error`.
Gdy brakuje pliku, pokaż użytkownikowi ostrzeżenie i ponów sprawdzenie statusu
po referencji. Zapisany plik znajdziesz w `data/upo/<env>/`. Przy kodzie 300 sprawdź
numer referencyjny. Przy 407 lub 411 uzgodnij pierwotne zgłoszenie z MF. W żadnym
z tych przypadków nie ponawiaj automatycznie wysyłki.

Przy 407 lub 411 pokaż `duplicate_of`. To lokalne ID przyjętego wpisu z identycznym
XML. Aplikacja zachowuje kod duplikatu i przestaje odpytywać tę referencję.
Gdy brakuje dopasowania albo referencja jest niejednoznaczna, zatrzymaj wysyłkę
i poproś operatora o sprawdzenie historii oraz dowodów. Przed zgodą na nową
korektę pokaż pary referencji z `duplikaty` i poproś o ich potwierdzenie w MF.
Po zmianie podsumowania lub historii wysyłek pokaż nowy podgląd i uzyskaj zgodę.

Podaj osobno wynik `upo_verification`. Tylko `signed_reference_match` potwierdza
zgodność podpisu z ustawionym kluczem i zgodność odczytanej referencji. To ograniczona
kontrola XMLDSig. Nie przesądza o ważności prawnej podpisu ani zgodności kwot JPK.
Przy `signed_reference_mismatch` zachowaj plik i zgłoś rozbieżność. Przy
`not_configured` lub `certificate_error` poproś operatora o sprawdzenie certyfikatu
podpisu UPO dla właściwego środowiska. Nigdy nie wybieraj certyfikatu z otrzymanego
dokumentu jako źródła zaufania.

## Korekta

Gdy za okres jest juz przyjety plik (twoj lub pelnomocnika) — korekta, nie ponowne zlozenie
(`jdg jpk submit` odmowi zlozenia pierwotnego, jesli zna przyjeta deklaracje):

```bash
jdg jpk build --year 2026 --month 3 --correction \
  --reason "Pelnomocnik omylkowo zlozyl deklaracje zerowa; korekta przywraca rozliczenie."
```

Powstaje `JPK_V7M_2026_03_K1.xml`. Kolejne korekty mają osobne numery.
Ustal z użytkownikiem, które części mają zostać skorygowane. W MCP przekaż
`correction=true` i pole `scope` do `jpk_build`.

- `--scope full` obejmuje obie części i jest domyślny.
- `--scope declaration` obejmuje samą deklarację. Pokaż porównanie pól P_*
  z ostatnią przyjętą deklaracją. Sprawdź, czy ewidencja pozostaje aktualna.
- `--scope records` obejmuje samą ewidencję. Pomiń `--reason`. Pokaż sumy
  kontrolne, liczby wierszy, rozbieżności i `deklaracja_bez_zmian`. Sprawdź
  poprawione wiersze z użytkownikiem. Nie przełączaj automatycznie zakresu po
  konflikcie kwot lub braku dowodów. Puste pola VAT wyniku budowy oznaczają
  brak deklaracji w przesyłanym pliku.

Nie wiesz, co jest w urzedzie → user sprawdza w e-Urzedzie Skarbowym; brak UPO lokalnie nie
znaczy, ze nic nie zlozono. Pelnomocnik skladal za usera → przypomnij o OPL-1.

## Terminy i dane

JPK_V7M do 25. dnia nastepnego miesiaca; JPK_EWP do 30.04 za rok poprzedni (terminy
w weekend lub swieto przesuwaja sie na najblizszy dzien roboczy). VAT placi sie na mikrorachunek
(`tax_microaccount` w `jdg status`); po zaplacie `jdg tax pay vat --amount ... --year R --month M`.
Wymagane w `.env`: `SELLER_NIP/FIRST_NAME/LAST_NAME/BIRTH_DATE/TAX_OFFICE_CODE`, `MF_PESEL`,
`MF_PRIOR_INCOME` (przychod z PIT za rok N-2; brak zeznania = 0), `MF_ENV` (test|prod).
Klucz publiczny MF jest wbudowany; po rotacji przez MF — `MF_CERT_PATH`/`MF_CERT_URL`.
