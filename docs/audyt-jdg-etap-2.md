# Audyt JDG Księgowy, etap 2

Punktem odniesienia jest kod `bacd607` z 31 grudnia 2026 r. Zakres obejmuje JDG bez integracji z grą. Najpierw przedstawiono stan po poprawkach. Od sekcji o decyzji wdrożeniowej dla wersji bazowej opisano pierwotne obserwacje i plan.

## Oddzielne sprawy EWP za ten sam okres

**Weryfikacja.** Przeszły 592 testy offline JDG z wcześniejszymi wyłączeniami. Mypy sprawdził 93 pliki źródłowe, Ruff 11 plików zmienionych w tej serii. [Próba migracji](../tests/test_reconciliation.py) obejmowała przerwanie przed utworzeniem indeksu, kontrolę powrotu do 0007, ponowienie aktualizacji i próbę naruszenia unikalności. [Próba CLI i MCP](../tests/test_cli_safety.py) objęła dwie odrębne sprawy z identycznym XML i różnymi referencjami na imitacji bramki MF. [Test rezerwacji](../tests/test_consent_summary.py) potwierdził odrzucenie starej zgody, gdy druga sprawa pojawiła się pomiędzy podglądem a zapisem.

Pierwotna kontrola blokowała kolejne żądania za te same daty po przyjęciu pierwszej wysyłki. Teraz opcjonalny `request_id` wiąże zgłoszenie z konkretną sprawą. Podaje się go przy podglądzie i potwierdzaniu wysyłki. W CLI służy do tego `--request-id`. W MCP należy podać `request_id` w wywołaniu `jpk_submit`. Identyfikator jest widoczny lokalnie w historii, w dzienniku zgód i w `jpk_status`. Nie jest dopisywany do JPK ani do metadanych MF.

| Sytuacja w tym samym roku i środowisku MF | Wynik |
|---|---|
| Ten sam identyfikator | Aktywna lub przyjęta próba blokuje kolejną wysyłkę, także po zmianie nazwy pliku, jego treści lub dat. Program normalizuje zapis Unicode, wielkość liter i odstępy. |
| Dwa różne znane identyfikatory | Każde żądanie wymaga własnej zgody. Przy identycznym XML podgląd wskazuje wcześniejsze aktywne lub przyjęte wysyłki w polu `ten_sam_plik_w_innych_sprawach`. Zmiana samej daty wygenerowania może już zmienić skrót XML. Operator musi potwierdzić, że to odrębne żądania. |
| Co najmniej jeden identyfikator nieznany | Otwarta próba blokuje kolejne żądanie w roku. Wcześniejsze przyjęcie blokuje powtórzenie tego samego zakresu dat. |

**Zmiana bazy.** [Migracja 0008](../src/jdg_ksiegowy/registry/migrations/versions/0008_ewp_request.py) dodaje opcjonalną kolumnę i częściowy indeks unikalny. Wcześniejsze wpisy pozostają bez identyfikatora. Przed aktualizacją wykonać kopię, sprawdzić migrację na odtworzonej bazie i zweryfikować `schema_version` w raporcie. Sam wynik `--check` potwierdza uzgodnienie wpłat i zakupów, również w wersji 0007. Cofnięcie migracji przy zapisanych identyfikatorach jest blokowane.

## JPK_EWP(4) na żądanie

**Weryfikacja.** Przeszło 587 testów JDG w kontenerze bez sieci, z wcześniejszymi wyłączeniami. [Testy integracji CLI i MCP](../tests/test_cli_safety.py) sprawdziły cel XML, typ w podglądzie, rzeczywistą treść żądania do imitacji bramki i odczyt statusu. [Testy rejestru](../tests/test_consent_summary.py) objęły oba końce przedziału, błędne daty, pusty zakres, blokadę duplikatu oraz odrębne historie rozliczeń i żądań. Ruff sprawdził 12 plików, mypy 92 pliki źródłowe.

**Rozbieżność źródeł.** [Ogólna strona MF](https://podatki.gov.pl/podatki-firmowe/jednolity-plik-kontrolny/jpk-na-zadanie) podaje cel 1. Dla tej wersji formularza zastosowano [broszurę MF dotyczącą EWP(4), s. 6](https://www.podatki.gov.pl/media/0qmfysqh/broszura_informacyjna_dot_jpk_ewp-4.pdf#page=6) oraz opis typu `TCelZlozenia` we wbudowanym XSD. Oba wskazują cel 0 dla żądania. [Specyfikacja interfejsów JPK 5.6.0, s. 17 i 20](https://podatki.gov.pl/media/bngboylg/specyfikacja-interfejs%C3%B3w-us%C5%82ug-jpk-wersja-560.pdf#page=17) rozróżnia także typy dokumentu w metadanych.

| Zastosowanie | Cel w XML | DocumentType w InitUploadSigned | Historia wykorzystywana do porównań |
|---|---|---|---|
| EWP na żądanie | 0 | JPKAH | Daty z żądania, bez porównania z rozliczeniem rocznym |
| EWP roczna | 1 | JPK | Poprzedni rok, bez żądań |
| Korekta roczna | 2 | JPK | Przyjęte rozliczenie za ten sam rok, bez żądań |

**Ograniczenia programu.** Zakres żądania obejmuje obie daty i mieści się w jednym roku. Przed zatwierdzeniem trzeba porównać zakres, urząd i dane z otrzymanym żądaniem. Zasady rozdzielania spraw opisano powyżej. Roczne wysyłki mają osobną blokadę. Wpisy z dawnych wersji z celem 0 wymagają sprawdzenia wcześniejszego odbioru w MF, ponieważ sam XML nie potwierdza użytego wówczas typu transportowego.

**Odbiór integracji.** Przed wdrożeniem produkcyjnym potwierdzić przyjęcie wariantu EWP(4) z celem 0 i typem JPKAH w środowisku testowym MF, sprawdzić referencję i otrzymane UPO. Próby lokalne nie wysyłały plików do MF.

## Korekta V7M z wyborem części

**Weryfikacja.** Przeszło 577 testów offline JDG z wcześniejszymi wyłączeniami. Sprawdzono m.in. budowę przez MCP, wysyłkę przez CLI do lokalnej imitacji bramki, zgodność kontraktów oraz zachowanie kwot po kolejnych korektach. Mypy sprawdził 92 pliki źródłowe.

Pierwsza próba z poprawioną nazwą kontrahenta i bez części deklaracyjnej przeszła XSD. Podgląd zatrzymał się na braku kwot VAT. [Broszura MF dotycząca JPK_VAT od lutego 2026 r., s. 4](https://www.podatki.gov.pl/media/wgbkrejs/broszura-jpk_vat-z-deklaracj%C4%85-od-1-lutego-2026-r.pdf#page=4) rozróżnia korektę obu części, samej deklaracji i samej ewidencji.

| `scope` w CLI i MCP | Zawartość poza nagłówkiem i podatnikiem | Źródło kwot VAT w historii po przyjęciu |
|---|---|---|
| `full` | Deklaracja i ewidencja. Domyślne ustawienie i jedyny zakres pierwszego złożenia. | Bieżący plik |
| `declaration` | Tylko deklaracja. Można podać uzasadnienie. | Bieżący plik |
| `records` | Tylko ewidencja. Podgląd podaje liczby wierszy, sumy kontrolne i wcześniejszą deklarację w `deklaracja_bez_zmian`. | Ostatni sprawdzony plik zawierający deklarację |

**Kontrola przed wysyłką.** Dla samej ewidencji aplikacja wymaga lokalnej przyjętej deklaracji i ewidencji za okres we właściwym środowisku. Mogą pochodzić z różnych wysyłek. Zmiana sum poszczególnych pól K_* blokuje ten tryb. Jest to ostrożne ograniczenie programu. Równość sum nie przesądza o poprawności danych poszczególnych faktur ani o wyborze właściwego zakresu. Przy korekcie samej deklaracji operator sprawdza oddzielnie, czy ewidencja pozostaje aktualna. Program nie generuje automatycznych storn.

**Historia i odzyskiwanie.** Zakres wynika z przechowywanego XML po kontroli SHA-256. Dla wcześniejszych wpisów nie trzeba przepisywać bazy. Przy obliczaniu P_39, kwoty przypomnienia i porównania z poprzednią deklaracją aplikacja przegląda przyjęte pliki od najnowszego. Przechodzi do starszego tylko po potwierdzeniu, że nowszy obejmuje samą ewidencję. Brak lub podmiana potrzebnego dowodu blokuje obliczenie. W widoku statusu brak możliwości odczytu zakresu oznacza `scope=null`. Decyzja MF pozostaje bez zmian.

## Tożsamość podatnika, historia VAT i korekty JPK_EWP

**Weryfikacja.** Przeszło 566 testów offline JDG, w tym 19 nowych przypadków. Zachowano wcześniejsze wyłączenia. Kontener działał bez sieci na syntetycznej bazie. Ruff sprawdził dziewięć zmienionych plików Pythona, mypy sprawdził 92 pliki źródłowe. [Próby CLI](../tests/test_cli_safety.py) potwierdziły zatrzymanie wysyłki po zmianie NIP już po wydaniu tokena. [Próby porównania](../tests/test_consent_summary.py) objęły także rozbieżności nagłówka i EWP za część roku.

**Próba przed poprawką.** Dziesięć nowych prób odtworzyło błędy. Pliki V7M i EWP z innym NIP podatnika przechodziły walidację XSD i otrzymywały token. Po zmianie podatnika program pobierał kwoty z wcześniejszego XML. Przy drugiej korekcie EWP w nagłówku pojawiał się cel 3. W osobnej próbie dopisanie faktury po podglądzie EWP pozostawiało ważny token. Test zatrzymał wywołanie przed połączeniem z MF.

| Obszar | Zmiana | Granica kontroli |
|---|---|---|
| [Odczyt XML](../src/jdg_ksiegowy/tax/filing.py) | Przed zgodą i przy ponowieniu aplikacja porównuje NIP osoby fizycznej z `SELLER_NIP`. Podgląd pokazuje końcówkę NIP i kod urzędu. Błąd konfiguracji PESEL, daty urodzenia lub ujemnej kwoty nie ujawnia wartości. | Porównanie NIP nie potwierdza pełnomocnictwa ani właściwości urzędu. Rejestr pozostaje przeznaczony dla jednego podatnika. |
| [Historia VAT](../src/jdg_ksiegowy/tax/vat_period.py) | Dla wykorzystywanej deklaracji po sprawdzeniu SHA-256 aplikacja sprawdza podatnika, formularz, okres i cel. Konflikt wstrzymuje przeniesienie nadwyżki i pozostawia kwotę do uzgodnienia w historii przypomnień. | Plik V7M bez części deklaracyjnej nie dostarcza kwot. Obsługę korekt samej ewidencji opisano powyżej. |
| [Generator EWP](../src/jdg_ksiegowy/tax/ewp.py) | Kolejna korekta otrzymuje następny numer pliku i zawsze cel 2. Odczyt sprawdza liczbę pozycji, sumę K_8 i daty K_3. Podgląd porównuje liczbę oraz sumę z fakturami w podanym przedziale. | Zgodne sumy i liczebność nie przesądzają o zgodności poszczególnych wierszy. Model rejestru rozróżnia lata, nie rozdziela kilku niezależnych ewidencji w roku. |

**Przed zmianą integracji.** [Wbudowany schemat EWP](../src/jdg_ksiegowy/schemas/jpk_ewp_4/schemat.xsd) dopuszcza również cel 0, który oznacza przekazanie na żądanie. Oddzielenie takich zgłoszeń od rocznych rozliczeń opisano powyżej. Wbudowany typ `TNaturalnyJPK` wymaga dodatniej liczby wierszy. Pusta EWP nadal zwraca `xsd_valid=false`. Nie dodawać sztucznych pozycji.

## Korekta po duplikacie i ważność zgody JPK

**Weryfikacja.** W kontenerze bez sieci przeszło 547 testów JDG. Zachowano wcześniejsze wyłączenia, w tym testy zewnętrzne. Ruff sprawdził siedem zmienionych plików Pythona, mypy sprawdził 91 plików źródłowych. Użyto danych syntetycznych i lokalnych odpowiedzi bramki MF.

W [próbach przed zmianą](../tests/test_consent_summary.py) oba wpisy o duplikacie blokowały podgląd korekty mimo zgodnego przyjętego XML. Po dopisaniu faktury stary token pozwalał przejść do tworzenia klienta MF. Test przerwał operację w tym miejscu.

| Przypadek | Zachowanie po zmianie |
|---|---|
| MF zgłosiło duplikat | `duplicate_of` wskazuje lokalne ID jedynego przyjętego wpisu z kodem 200, zgodnym formularzem, okresem, celem i środowiskiem. Obie referencje muszą być różne i jednoznaczne. Oba XML muszą mieć identyczną treść oraz zgadzać się z zapisanymi skrótami. Powiązanie jest wyliczane przy odczycie. |
| Podgląd nowej korekty | `duplikaty` pokazuje pary ID i referencji do sprawdzenia z MF. Nadal obowiązują blokady ponownego złożenia i wysłania przyjętego pliku. Zwykłe odblokowanie przez `recovery` i spóźniona odpowiedź nie usuwają kodów 407 ani 411. |
| Zmiana po podglądzie | Zmiana pliku, podsumowania lub historii prób za okres unieważnia token. Rezerwacja w transakcji ponownie sprawdza historię za okres i dowody dopasowania. Rejestr faktur może się jeszcze zmienić po wyliczeniu podsumowania. |
| Kolizja referencji MF | [Próby CLI](../tests/test_cli_safety.py) obejmują przerwanie przed przesłaniem pliku. Dla wcześniejszych kolizji w jednym środowisku odczyt po numerze zgłasza konflikt, a lista pokazuje ostrzeżenie i pomija odpytanie MF dla obu wpisów. |

**Granica uzgodnienia.** Dopasowanie lokalne nie obejmuje weryfikacji podpisu UPO. Operator porównuje referencje z MF przed wyrażeniem zgody na korektę. Gdy brakuje przyjętego oryginału lub dowodów, wysyłka pozostaje zablokowana. [Instrukcja operatora](../INSTALL.md#reconciling-jpk-duplicates) opisuje dalsze kroki.

## UPO i kody statusu MF

**Weryfikacja.** Przeszło 525 testów offline JDG z wcześniejszymi wyłączeniami. Kontener działał bez dostępu do sieci. Ruff sprawdził dziewięć plików Pythona zmienionych w tej serii, mypy sprawdził 91 plików źródłowych. Kontrola `uv lock --check --offline` potwierdziła zgodność listy zależności po dodaniu SignXML jako bezpośredniej zależności programu.

**Zgodność ze specyfikacją.** [Specyfikacja interfejsów usług JPK 5.6.0, s. 39–41](https://podatki.gov.pl/media/bngboylg/specyfikacja-interfejs%C3%B3w-us%C5%82ug-jpk-wersja-560.pdf#page=39) opisuje kod w tabeli jako tekst, a w przykładzie używa liczby. Klient obsługuje obie postacie trzycyfrowego kodu. Kod 300 sygnalizuje nieprawidłowy numer referencyjny. Kody 407 i 411 sygnalizują duplikat. Do prób trwającej weryfikacji wykorzystano kod 120. Odpowiedź HTTP i kod w treści JSON mają odrębne znaczenie.

| Obserwacja | Zabezpieczenie | Dalsze działanie |
|---|---|---|
| Kod 300 wcześniej powodował dalsze oczekiwanie. | Odczyt kończy się ostrzeżeniem, stan wysyłki pozostaje otwarty. | Sprawdzić referencję i środowisko. |
| Kody 407 i 411 pozwalały ponownie złożyć ten sam dokument po oznaczeniu go jako odrzucony. | Także historyczny wpis `rejected` blokuje ponowienie. Wyjątek dla nowej korekty z jednoznacznym dopasowaniem opisano powyżej. | Potwierdzić oryginał w MF. Historia decyzji pozostaje bez zmian. |
| Lokalna ścieżka UPO nie gwarantuje zgodności podpisu i numeru referencyjnego. | `upo_verification` pokazuje wynik dla aktualnej zawartości pliku. Zaufany klucz wybierany jest według środowiska wpisu. Porównanie korzysta tylko z XML zwróconego przez [SignXML](https://github.com/XML-Security/signxml#see-what-is-signed). | Skonfigurować [certyfikat podpisu](../INSTALL.md#checking-signed-jpk-receipts-offline) pozyskany niezależnie dla każdego środowiska. Brak certyfikatu pozostawia jawny wynik `not_configured`. |

**Granice testu.** [Testy podpisów](../tests/test_mf_receipt.py) korzystają z lokalnych certyfikatów i syntetycznych XMLDSig oraz XAdES. Sprawdzono także inny klucz, podmianę pliku, podpis fragmentu i niejednoznaczną referencję. Obsługiwany wariant wymaga podpisu całego dokumentu oraz jednego pola `NumerReferencyjny` lub `ReferenceNumber` do porównania. Rzeczywisty układ podpisu i pola referencji MF wymaga potwierdzenia na niezależnie pozyskanym UPO. Kontrola nie obejmuje pełnej walidacji XAdES, łańcucha, unieważnienia, czasu podpisu ani powiązania przez skrót wysłanego JPK. Zmiana wyniku weryfikacji nie zmienia decyzji MF o przyjęciu deklaracji.

## Odzyskiwanie wyniku wysyłki do MF i KSeF

**Weryfikacja.** Przeszło 512 testów offline JDG z wcześniejszymi wyłączeniami. Po przeniesieniu sprawdzenia formatu numerów przed pierwszy zapis partii KSeF wykonano jeszcze 12 prób. Osiem z nich powtarzało testy KSeF, cztery dotyczyły pomiaru B14 i parametrów B15. Kontrola formatu całej partii zapobiega rozpoczęciu zapisu z błędnym numerem. Konflikty poszczególnych dokumentów nadal wymagają sprawdzenia listy `conflicts`.

| Obszar | Wykryty problem | Zmiana i sposób sprawdzenia |
|---|---|---|
| MF · status | Awaria transportu lub niepoprawna treść odpowiedzi mogła przerwać sprawdzanie po wysłaniu deklaracji. | Błąd HTTP, zerwane połączenie, błędny JSON, niewłaściwy typ kodu albo inna referencja w odpowiedzi nie zmieniają złożenia w odrzucenie. Testy CLI potwierdzają zachowanie numeru referencyjnego i blokadę ponownej wysyłki. |
| MF · UPO | Po przyjęciu deklaracji bez UPO aplikacja kończyła sprawdzanie. Po utracie pliku w rejestrze pozostawała niedziałająca ścieżka. | `jdg jpk status --reference NUMER` i `jpk_status` pobierają brakujące potwierdzenie. Przyjęcie przez MF i dostępność UPO są pokazywane osobno. Spóźniona odpowiedź nie zmienia przyjęcia w odrzucenie. Nowy plik powstaje pod osobną nazwą. |
| KSeF · uzgodnienie | Po przekroczeniu czasu oczekiwania na numer uzupełnienie go w bazie pozostawiało powiązany DOCX bez numeru i QR. | Po sprawdzeniu XML `jdg ksef backfill --apply` przygotowuje nową wersję powiązanego DOCX. Numer, skrót XML i ścieżka są zapisywane w jednej transakcji po ponownym sprawdzeniu stanu faktury. W próbie błędu zapisu wpis pozostał bez zmian. Po ponowieniu sprawdzono numer i obraz QR w DOCX oraz liczbę wywołań wysyłki. |

**Granice odbioru.** Próby korzystają z lokalnych odpowiedzi testowych. Przy zapisie aplikacja sprawdza dekodowanie i składnię XML. Opcjonalną kontrolę podpisu podczas odczytu opisano powyżej. Starsze UPO, które istnieją na dysku, nie są automatycznie wymieniane. Uzgadnianie numerów KSeF nie pobiera UPO i nie przebudowuje starszych dokumentów z numerem już wpisanym do bazy. Zgłoszenie bez referencji wymaga odrębnego uzgodnienia z operatorem. Przy zmianie stanu faktury tuż po wygenerowaniu dokumentu na dysku może zostać niepowiązana kopia DOCX.

## Próba migracji 0006 → 0007

**Weryfikacja.** W kontenerze bez sieci przeszło 498 testów w zakresie JDG z wcześniejszymi wyłączeniami. Osobno uruchomiono [testy uzgodnień](../tests/test_reconciliation.py) i [próby diagnostyczne](../tests/audit_jdg.py) w czystym procesie pytest. Przeszło 29 przypadków, w tym 25 powtórzonych i cztery diagnostyczne. Ruff sprawdził zmienione pliki Pythona, mypy sprawdził 90 plików źródłowych.

**Porównanie po awarii.** W próbie kontrolnej z pominięciem jawnego początku transakcji SQLite zachował kolumnę `ksef_env` i indeks `uq_tax_payment_period` przy wersji 0006. Ponowienie zatrzymał istniejący indeks. Po poprawce identyczne przerwanie pozwoliło ponowić migrację. Jeśli wcześniejsza próba pozostawiła częściowo zmieniony schemat, odtworzyć sprawdzoną kopię sprzed migracji do osobnego katalogu i uzgodnić ewentualne późniejsze operacje przed przełączeniem. Nowa transakcja zabezpiecza kolejne próby, nie naprawia wcześniejszych zmian.

**Wynik lokalny.** W odizolowanym kontenerze na danych syntetycznych przerwano migrację tuż przed utworzeniem tabeli `bank_matches`. Po wycofaniu zmian baza pozostała w wersji 0006 bez nowej kolumny i indeksu. Sterownik SQLite w dotychczasowym trybie nie rozpoczynał samodzielnie transakcji przy zmianach schematu. Aplikacja rozpoczyna teraz `BEGIN IMMEDIATE` przed odczytem wersji przez Alembic. Wątki procesu korzystają ze wspólnej blokady na czas migracji.

**Uzgodnienie wpłat B19.** Dwa wpisy VAT za maj, 2300 i 2100 groszy, zatrzymały migrację. Wykonano szyfrowaną kopię i odtworzono ją do nowego katalogu. Narzędzie odrzuciło identyfikator grupy z innej ścieżki. Na kopii wskazano wpis 2300 groszy. W rejestrze pozostała wybrana kwota, a oba oryginalne wpisy trafiły do dziennika. Po dwóch równoległych wywołaniach migracji na kopii potwierdzono poprawność SQLite, rozliczenie grupy oraz brak zmian we wpłatach bazy źródłowej.

**Decyzja operatora.** Opcji `--keep-payment` wolno użyć po potwierdzeniu, że tylko jeden wpis odpowiada całej wpłacie, a pozostałe są duplikatami. Jeśli potwierdzenia wskazują różne rzeczywiste przelewy, trzeba pozostawić konflikt do indywidualnego uzgodnienia. Opcja usuwa pozostałe wpisy z aktywnego rejestru. Raport `--check` sprawdza wersję 0007, powtórzone wpłaty i nieprzypisane zakupy KSeF. Pełny [przebieg aktualizacji](../INSTALL.md#upgrading-from-schema-0006) wymaga osobnego sprawdzenia dowodów, sald i zgodności z bankiem.

## Stan po trzeciej serii poprawek

**494 testy offline przeszły** w rozłącznych grupach 482 i 12, z wyłączeniami opisanymi poniżej. Osobno przeszły cztery próby B14 i B15. Ruff sprawdził 47 zmienionych plików Pythona, mypy sprawdził 90 plików źródłowych. Dane, serwer SMTP, kalendarz i odpowiedzi OCR w testach są syntetyczne. Testy nie potwierdzają doręczenia poczty ani poprawności istniejących rozliczeń.

| Obszar | Wynik | Co trzeba uwzględnić przy aktualizacji |
|---|---|---|
| B7, B8 · [wysyłka](../tests/test_delivery_integrity.py) | Zgoda obejmuje skrót DOCX, adresatów i konfigurację wysyłki. Konwersja ma oddzielny profil i katalog. Po otwarciu wszystkich stron PDF aplikacja wysyła sprawdzone bajty. Rejestruje próbę ze skrótami przed SMTP. Przeplatane wywołania z tą samą zgodą wysłały jedną wiadomość. | Klient ma obsłużyć `SMTP_RECIPIENTS_REFUSED` z listą przyjętych i mapą odmów. Po częściowej odmowie uzyskać nową zgodę tylko dla odrzuconych odbiorców. Po `SUBMISSION_UNKNOWN` lub przerwaniu procesu uzgodnić stan z serwerem przed ponowieniem. |
| B11 · OCR | Zatwierdzony odczyt netto 100 trafia do bazy bez drugiego wywołania OCR. Zmiana pliku, ścieżki lub zapisanego wyniku zatrzymuje zapis. Sprzeczne kwoty blokują zatwierdzenie. Kopia dokumentu trafia do `data/attachments/ocr/`. | CLI wymaga `--save --preview-id`, MCP wymaga `save: true` i `preview_id`. Odczyty zawierają dane faktury. Plik w `data/.ocr-previews/` jest ważny 24 godziny. Aplikacja usuwa go po zapisie, a przeterminowane pliki sprząta przy kolejnym poprawnym podglądzie. |
| B12 · listy | Miesiąc bez roku w listach kosztów i faktur daje `INVALID_INPUT`. | Przekazywać oba pola albo pominąć miesiąc. |
| B16 · [zaległości](../tests/test_calendar_sync.py) | `jdg status` zwraca wcześniejsze okresy w `review_required`. Zmiana miesiąca lub roku nie usuwa nierozliczonego terminu. Brak danych do weryfikacji starego wydarzenia powoduje konflikt. | Odtwarzanie korzysta z dostępnych dokumentów, wpłat i obecnych ustawień. Lista nie dowodzi kompletności historii. Kalendarz zachowuje otwarte wydarzenia, bez masowego tworzenia zaległych terminów. |
| B15 · zmiana roku | Grudniowe i styczniowe ostrzeżenia rozróżniają składki społeczne i zdrowotne. Niepełna tabela blokuje zależny od niej wynik. W styczniu 2027 można obliczyć grudzień 2026. | Przed naliczeniem za styczeń uzupełnić i sprawdzić parametry według sekcji B15. |

### Próba kontenerowa B7 i B18

Zastany lokalny obraz `jdg-ksiegowy:local` miał Pythona 3.12 i brakowało w nim bibliotek `pypdfium2` oraz `alembic`. Do prób zbudowano oddzielny obraz z bieżącego Dockerfile. Uruchomiono tymczasowe kontenery jako `node`, z wyłączoną siecią i bez produkcyjnego pliku `.env`. Wykorzystano ścieżki montowania z Compose oraz puste katalogi testowe.

1. LibreOffice utworzył PDF z dwustronicowego DOCX. PDFium odczytał oczekiwany tekst na każdej stronie. Dokument zapisano jako dowód kosztu. Domyślna ścieżka kopii przyjęła zweryfikowane, zaszyfrowane archiwum.
2. Po usunięciu pierwszego kontenera drugiemu udostępniono wyłącznie katalog kopii do odczytu. Po odtworzeniu w nowej lokalizacji `PRAGMA integrity_check` zwróciło `ok`. Ścieżka dowodu wskazywała na katalog odtworzenia. SHA-256 PDF zgadzał się z wartością zapisaną przed wykonaniem kopii.
3. W osobnym kontenerze bez montowań sprawdzono `jdg config`, kalkulację za maj 2026, wystawienie faktury testowej oraz budowę i walidację XSD JPK_V7M. Polecenia księgowe w [instrukcji wdrożenia](../DEPLOYMENT.md) skierowano do usługi `jdg-mcp`.

**Przed wdrożeniem** przebudować obraz docelowy, sprawdzić uprawnienia na właściwym hoście, potwierdzić odtworzenie archiwum przeniesionego poza ten host i wykonać [kontrolę przed migracją 0007](../INSTALL.md#upgrading-from-schema-0006). Próby lokalne nie obejmowały działających usług ani bazy użytkownika.

### Pomiar B14

Polecenie `python -m pytest tests/audit_jdg.py -q -s` porównuje nadwyżkę i historię VAT z obliczeniami kolejnych miesięcy. Każdy wariant ma 5000 pozycji sprzedaży i 5000 zakupów z powtarzanych modeli. Czas to mediana pięciu pomiarów `carry_forward`. Szczyt dodatkowej pamięci Pythona zmierzono osobno przez `tracemalloc`. Pomiar po załadowaniu danych pomija SQL i odczyt XML.

| Liczba miesięcy | Odwiedziny elementów list wejściowych | Czas | Pamięć |
|---|---|---|---|
| 1 | 10 000 | 48,5 ms | 2194,1 KiB |
| 12 | 10 000 | 46,6 ms | 265,6 KiB |
| 120 | 10 000 | 51,5 ms | 144,2 KiB |

## Stan po drugiej serii poprawek

**458 testów offline przeszło** w rozłącznych grupach 446 i 12. Oprócz wcześniejszych wyłączeń pominięto test identyfikatora wyłączonej integracji w module migracji. Osobno wykonano osiem prób diagnostycznych. Ruff sprawdził zmienione pliki Pythona, a mypy 90 plików źródłowych.

Zabezpieczenia dla trzech pozostałych błędów P0 sprawdzono na odizolowanych bazach. Przed włączeniem automatyzacji na docelowych danych trzeba przejść [procedurę aktualizacji z 0006](../INSTALL.md#upgrading-from-schema-0006). Kontrola nie obejmowała rzeczywistej bazy użytkownika.

| Obszar | Wynik regresji | Ograniczenia |
|---|---|---|
| B20 · źródło kosztów | Zakup testowy dawał nadwyżkę 34 w teście i 0 w produkcyjnym JPK. Po imporcie z produkcyjnego klienta zastąpionego atrapą wynik produkcyjny wyniósł 34. Ten sam numer może istnieć w oddzielnych środowiskach. | Lista kosztów korzysta z KSEF_ENV. JPK i dashboard wybierają zakupy według MF_ENV, z obsługą demo przy testowym MF. Koszty ręczne, OCR i sprzedaż nadal są wspólne w jednej bazie. Używać oddzielnych katalogów JDG_HOME i baz dla testów i produkcji. |
| B5 · wyciągi | Wpłata 0,01 na 123 pozostaje do uzgodnienia. Powtórzenie importu i równoczesny import nie zamykają kolejnej faktury. Sprawdzono numer w tytule mBanku, walutę i wieloznaczne dopasowanie. | Przy braku identyfikatora bankowego klucz powstaje z daty, kwoty, waluty i znormalizowanego opisu. Dwa identyczne przelewy mogą wymagać ręcznego uzgodnienia. Zmiana tych danych między eksportami może zmienić klucz. Brak kolumny waluty oznacza PLN. Historia kluczy zaczyna się od migracji 0007. |
| B19 · wpłaty | Równoległy zapis tej samej sumy 100 daje jeden rekord i odliczenie 100. Migracja wykrywa duplikaty przed zmianami schematu. Kopia i raport działają także przy zablokowanej migracji. | Ewidencja zachowuje jedną sumę i datę na rodzaj oraz miesiąc. Ostatni zapis zastępuje poprzedni. Wiele osobnych wpłat z różnymi datami wymaga uzgodnienia. |
| B6 · przypomnienia | MCP odrzuca 0,004. Nadpłata zdrowotnej nie pokrywa składki społecznej. Sama wpłata VAT pozostawia przypomnienie o złożeniu JPK. | Widok nadal obejmuje poprzedni okres. Starsze zaległości pozostają osobnym zadaniem B16. |

Raport `python -m jdg_ksiegowy.registry.review BAZA` odczytuje bazę bez migracji. Podaje identyfikatory i kwoty duplikatów oraz zakupy KSeF bez ustalonego źródła. Migracja nie usuwa wpłat i nie zgaduje środowiska. Dopiero po weryfikacji dokumentu można przypisać jego pochodzenie przez `--assign`. Zmiana trafia do dziennika. [Regresje migracji i rozliczeń](../tests/test_reconciliation.py) obejmują również odmowę ponownego przypisania.

Po drugiej serii pozostały B7, B8, B11, B12, B15, B16 i odbiór infrastruktury kopii B18.

## Stan po pierwszej serii poprawek

W dwóch rozłącznych grupach przeszło **438 testów offline** (426 i 12). Zakres wyłączeń pozostaje taki sam jak w badaniu bazowym. Ruff sprawdził 18 zmienionych plików Pythona, mypy sprawdził 88 plików źródłowych. Próby diagnostyczne są liczone osobno.

| Obszar | Zmiana | Ograniczenia i dalszy odbiór |
|---|---|---|
| B1, B2, B14 · JPK | Aplikacja wybiera ostatnią przyjętą deklarację we właściwym środowisku MF. Sprawdza SHA-256 przed obliczeniem i porównaniem. Nowa wysyłka ma osobny XML, a kolejne wersje V7M i EWP mają różne nazwy. W próbie B1 wynik P_39 wynosi 25. W B14 liczba odwiedzin spadła do 10 000, a z deklaracją bezpośrednio poprzedzającą okres do zera. | Historyczne wpisy nadal wskazują stare pliki. W razie konfliktu trzeba odtworzyć oryginał. Pomiar B14 dotyczy obliczenia w pamięci, bez zapytań SQL. |
| B3, B4 · koszty | Rola sprzedawcy umożliwia podgląd. Zapis zakupów sprawdza skrót KSeF, XSD FA(3), NIP obu stron, numer, datę, walutę i kwoty. Błąd weryfikacji zatrzymuje partię przed dodaniem kosztów. Ręczne dodanie kosztu o istniejącym kluczu i innych danych zwraca konflikt. | Osobny tryb edycji z historią pozostaje do zaprojektowania. W przypadku awarii bazy po zapisaniu plików mogą pozostać XML bez wpisu. Ponowienie dopuszcza plik o identycznej treści. |
| B9, B10, B13, B17 · kopie | Nowy manifest, kontrola ścieżek i skrótów, próbne rozpakowanie i publikacja przed retencją. MCP sygnalizuje usuwanie starych kopii. Sprawdzono równoległy zapis i odtworzenie wszystkich sześciu pól dokumentów po odłączeniu katalogu źródłowego. [Instrukcja odtworzenia](../INSTALL.md#13-backup--maintenance) | Wymagany jest klucz i nowy katalog docelowy. Stare archiwa bez manifestu wymagają ręcznego odzyskania. Skrót dokumentu bez wcześniejszego skrótu w bazie potwierdza zgodność z chwilą wykonania kopii. |
| B18 · Compose | Domyślny katalog kopii kontenera MCP ma osobne montowanie na hoście. | Sprawdzono konfigurację statycznie. W działającym wdrożeniu trzeba potwierdzić uprawnienia, trwałość po wymianie kontenera i odtworzenie spoza hosta. |

## Decyzja o wdrożeniu dla wersji bazowej

**Wstrzymać automatyczne księgowanie zakupów i wpłat oraz automatyczne przygotowywanie JPK do wysyłki do czasu usunięcia błędów P0 w tych ścieżkach.** Najpoważniejsze próby kończyły się poprawnym technicznie wynikiem z błędną kwotą. Operator może nie otrzymać żadnego ostrzeżenia.

| Obszar | Dowód z próby na kopii roboczej | Doraźne ograniczenie |
|---|---|---|
| VAT | W deklaracji oznaczonej lokalnie jako produkcyjna pole P_39 wyniosło 970 zamiast 25. XML przeszedł XSD. | Oddzielić bazy i katalogi testowe od produkcyjnych. Przed wysyłką porównać P_39 z przyjętą deklaracją właściwego okresu i środowiska. |
| Zakupy | Własna faktura sprzedaży trafiła do kosztów przez MCP. Wynik obliczenia VAT do zapłaty zmienił się z 23 na 0. | Do importu zakupów wybierać wyłącznie rolę nabywcy. Przed zapisem sprawdzić dokument i strony transakcji. |
| Płatności | Powtórzenie importu jednego przelewu zamknęło drugą fakturę. Przeplatane zapisy tej samej składki zwiększyły odliczenie ze 100 do 200. | Używać podglądu wyciągu, bez `--auto-mark`. Uzgadniać wpłaty przed zapisem i unikać równoległego rejestrowania składek. |
| Kopie | Kopia aktywnego pliku bazy pominęła zatwierdzoną fakturę mimo prawidłowego wyniku kontroli SQLite. Osobno `jdg backup` zgłosił sukces przy braku XML. | Korzystać z `jdg backup` do osobnego, trwałego miejsca. Wykonać próbne odtworzenie i sprawdzić dokumenty przed migracją lub usunięciem starego katalogu. |

Wyniki dotyczą odtworzonych przypadków. Nie ustalono, czy wystąpiły w rzeczywistych rozliczeniach. Nie sprawdzano danych użytkownika. Nie wysyłano deklaracji ani poczty.

## Metoda i zakres pewności

- **413 istniejących testów offline** przeszło w dwóch rozłącznych grupach, 401 i 12. Pominięto testy zewnętrzne oraz pliki dotyczące wyłączonej integracji, w tym dwa mieszane moduły `test_doctor.py` i `test_integration_integrity.py`. Wynik dotyczy wybranego zestawu.
- **27 prób diagnostycznych** wykonano dla stanu bazowego. Po trzeciej serii [tests/audit_jdg.py](../tests/audit_jdg.py) zawiera pomiary B14 i kontrolę parametrów B15. Naprawione przypadki obejmują zwykłe testy regresji, m.in. [test_jdg_integrity.py](../tests/test_jdg_integrity.py), [test_delivery_integrity.py](../tests/test_delivery_integrity.py) i [test_reconciliation.py](../tests/test_reconciliation.py).
- Użyto tymczasowych baz SQLite, rzeczywistych generatorów dokumentów, walidacji XSD, lokalnego wywołania narzędzi MCP i odtworzenia archiwów. Statusy przyjęcia przez MF wprowadzono do rejestru testowego. KSeF, OCR, LibreOffice i SMTP zastąpiono atrapami. W B19 kontrolowano kolejność operacji dwóch sesji. W B18 odtworzono wybór katalogu i sprawdzono statycznie konfigurację Compose.
- Audyt nie jest opinią podatkową ani testem penetracyjnym. Nie potwierdza kompletności wszystkich wariantów PIT, VAT i ZUS. Nie obejmował zewnętrznych usług, pełnego odtworzenia środowiska ani obciążenia produkcyjnego. Priorytety są rekomendacją na podstawie skutku, bez szacowania częstości.

## P0. Błędy wpływające na wiarygodność zapisów

| ID i miejsce | Odtworzony skutek | Warunek odbioru poprawki |
|---|---|---|
| B1 · [vat_period.py](../src/jdg_ksiegowy/tax/vat_period.py#L39) | `VatLedger.load` bierze najnowszy przyjęty wpis okresu bez filtra MF. Wspólna baza i dwa odrębne, poprawne według XSD pliki dały w kolejnym miesiącu 970 zamiast 25. Poprzednia poprawka statusu JPK nie obejmowała tego odczytu. | Jawnie przekazać środowisko do obliczenia, porównania, budowy i kontroli deklaracji. Odwrócenie kolejności wpisów test i prod nie zmienia kwot. |
| B2 · [app/jpk.py](../src/jdg_ksiegowy/app/jpk.py#L89), [vat_period.py](../src/jdg_ksiegowy/tax/vat_period.py#L39) | Ponowna budowa oryginału nadpisała plik zapisany przy przyjętej deklaracji. Skrót w bazie pozostał stary. Przeniesienie spadło z 23 do 0. W innej próbie brak pliku ostatniej korekty cofnął 75 do 25. | Zachować dokładne bajty zgłoszenia i skrót pod niezmiennym adresem. Najpierw wybrać obowiązujący wpis, potem zweryfikować jego dowód. Brak lub zmiana oznacza jawny konflikt. Objąć też porównanie w podsumowaniu i JPK_EWP. |
| B3 · [app/ksef.py](../src/jdg_ksiegowy/app/ksef.py#L279) | `ksef_inbox` z rolą `seller` i zapisem dodał własną sprzedaż jako zakup. Dla roli `buyer` zapisano także nieczytelny XML. | Odrzucić zapis sprzedaży w warstwie aplikacji przed pobraniem. Przy zakupie sprawdzić poprawność XML i zgodność identyfikatorów stron, numeru i kwot. Rozbieżność pozostawia rejestr bez zmian. |
| B20 · [app/ksef.py](../src/jdg_ksiegowy/app/ksef.py#L306), [repository.py](../src/jdg_ksiegowy/registry/repository.py#L549) | Zakup z testowego KSeF pozostał w obliczeniu po przełączeniu na prod. Inny numer KSeF o tej samej parze NIP i numer dokumentu dostał `exists` mimo różnych kwot. W obliczeniu pozostało 34. | Rozdzielić konteksty ksiąg, oznaczyć źródło zakupów i wykrywać sprzeczne klucze. Nie przypisywać dawnych zakupów do prod wyłącznie na podstawie bieżącego ustawienia. |
| B5 · [payments.py](../src/jdg_ksiegowy/registry/payments.py#L112), [app/contracts.py](../src/jdg_ksiegowy/app/contracts.py#L143) | Wpłata 0,01 z numerem należności na 123 zamknęła całość. Przy dwóch fakturach na 123 ten sam CSV przetworzony drugi raz zamknął drugą. | Trwale identyfikować operacje bankowe. Przy jawnym numerze nie przechodzić do innej faktury. Automatyczny zapis tylko przy pełnej kwocie i jednym zgodnym kandydacie. Przypadki częściowe i niejednoznaczne przekazać do uzgodnienia. |
| B19 · [repository.py](../src/jdg_ksiegowy/registry/repository.py#L757), [db.py](../src/jdg_ksiegowy/registry/db.py#L176) | Dwie sesje zdążyły odczytać brak wpłaty za ten sam okres. Obie dopisały po 100. Raport PIT-28 wykazał 200 odliczenia. | Ustalić model jednej sumy za okres albo wielu odrębnych wpłat. W obecnym modelu dodać ograniczenie unikalności i atomowy zapis. Przed migracją wylistować duplikaty do uzgodnienia. Nie usuwać ani nie sumować ich automatycznie. |
| B17 · [INSTALL.md](../INSTALL.md#13-backup--maintenance) | Skopiowanie samego pliku aktywnej bazy jak w instrukcji dało 0 faktur zamiast 1. `integrity_check` zwrócił `ok`. W tym samym scenariuszu `jdg backup` zachował rekord. | Wycofać instrukcję kopiowania aktywnej bazy. Przetestować kopię pod obciążeniem, odtworzyć do nowego katalogu i porównać ostatnie zatwierdzone wpisy. [SQLite opisuje rolę pliku WAL](https://www.sqlite.org/wal.html). |

W B1 i B2 kryterium sprawdzenia P_39 wynika z [broszury MF dla JPK_VAT od lutego 2026 r.](https://www.podatki.gov.pl/media/wgbkrejs/broszura-jpk_vat-z-deklaracj%C4%85-od-1-lutego-2026-r.pdf#page=59). Dla badanych przykładów bez odrębnej decyzji punktem odniesienia jest P_62 poprzedniej deklaracji. Sama zgodność ze schematem XML nie rozstrzyga, z którego zgłoszenia pobrano tę wartość.

## P1. Integralność, uwierzytelnione operacje i odzyskiwanie danych

| ID i miejsce | Odtworzony skutek | Warunek odbioru poprawki |
|---|---|---|
| B4 · [app/expenses.py](../src/jdg_ksiegowy/app/expenses.py#L89), [repository.py](../src/jdg_ksiegowy/registry/repository.py#L516) | Ręczne dodanie kosztu o istniejącym kluczu zmieniło kwotę i wyzerowało odwołania do XML i numeru KSeF. Nie stwierdzono usunięcia samego pliku. | Oddzielić tworzenie od edycji. Dla identycznego importu pokazać istniejący wpis. Dla rozbieżności zwrócić konflikt. Zachować historię zmian i powiązania z dowodami. |
| B6 · [app/tax.py](../src/jdg_ksiegowy/app/tax.py#L226), [dashboard.py](../src/jdg_ksiegowy/status/dashboard.py#L103) | Przy dodatniej składce społecznej sama wpłata zdrowotnej wygasiła łączne przypomnienie. MCP przyjął 0,004, pokazał 0,004, a rejestr zapisał 0,00 jako wpłatę i zgasił przypomnienie VAT. | Walidować kwoty po ustaleniu precyzji i odrzucać niepełne grosze. Zwracać kwotę faktycznie zapisaną. Rozdzielić składniki zobowiązania i odróżnić wpłatę od potwierdzenia złożenia JPK. |
| B7 · [pdf.py](../src/jdg_ksiegowy/invoice/pdf.py#L40), [app/invoices.py](../src/jdg_ksiegowy/app/invoices.py#L391) | Atrapa konwertera zakończyła pracę z kodem 0 bez utworzenia pliku. Do SMTP trafił stary PDF istniejący pod oczekiwaną nazwą. Ponowienie z tą samą zgodą wykonało drugi raz wysyłkę do atrapy. | Konwertować zatwierdzone bajty DOCX w osobnym pustym katalogu, wymagać nowego poprawnego PDF i wysyłać dokładnie zweryfikowane bajty. Zarejestrować próbę przed SMTP i wymagać nowej zgody na ponowienie. |
| B8 · [mailer.py](../src/jdg_ksiegowy/invoice/mailer.py) | Odrzucenie adresata kopii kodem 550 przy przyjęciu pozostałych dało pełny sukces. | Uwzględnić słownik odmów zwracany przez [smtplib](https://docs.python.org/3/library/smtplib.html#smtplib.SMTP.sendmail). Raportować częściowe przyjęcie. Nie powtarzać całej listy ani nie utożsamiać przyjęcia przez SMTP z doręczeniem. |
| B9 · [app/system.py](../src/jdg_ksiegowy/app/system.py#L206) | `verified=true` pomimo brakującego XML faktury. Przy odtworzeniu kompletnej kopii pod inną ścieżką plik był w archiwum, lecz rekord nadal wskazywał starą lokalizację. | Dodać manifest plików z rejestru, skróty, raport brakujących dokumentów oraz procedurę przeliczenia ścieżek. Sprawdzić także UPO, JPK i dowody kosztów spoza katalogu danych. Przy niepełnym archiwum nie uruchamiać retencji dobrych kopii. |
| B10 · [app/system.py](../src/jdg_ksiegowy/app/system.py#L247) | Przy kontrolowanym zegarze dwie różne kopie w tej samej sekundzie miały tę samą nazwę. Druga zastąpiła pierwszą. | Zapewnić niepowtarzalną nazwę i atomową publikację po weryfikacji. Przetestować równoległy zapis i przerwanie przed retencją. |
| B11 · [app/expenses.py](../src/jdg_ksiegowy/app/expenses.py#L132), [ocr.py](../src/jdg_ksiegowy/expenses/ocr.py#L128) | Dla tego samego pliku atrapa OCR pokazała netto 100 w podglądzie, a przy zapisie 200. Drugi odczyt trafił do kosztów. Przy netto 100, stawce 23% i VAT 0 kontrola spójności nie zgłosiła uwag. | Powiązać akceptację z plikiem i wynikiem podglądu. Po zmianie kwot wymagać nowego podglądu. Sprzeczne lub brakujące kwoty kierować do sprawdzenia bez samoczynnego dopisywania VAT. |
| B16 · [dashboard.py](../src/jdg_ksiegowy/status/dashboard.py#L62), [calendar/sync.py](../src/jdg_ksiegowy/calendar/sync.py#L100) | Zaległe przypomnienie za maj o wartości 23 zniknęło 1 lipca, choć nie było wpłaty. Atrapa kalendarza odnotowała usunięcie. Dashboard zwraca tylko poprzedni okres. | Prowadzić osobny stan zaległości. Usuwać zarządzane wydarzenie po potwierdzonym zamknięciu, a przy braku historii pokazać pozycję do rozstrzygnięcia. Sprawdzić granicę roku. |
| B18 · [docker-compose.yml](../docker-compose.yml#L17), [app/system.py](../src/jdg_ksiegowy/app/system.py#L190) | Przy pustym `BACKUP_DIR` i bez OneDrive domyślny katalog pod `~/Documents` leży poza wolumenem danych kontenera MCP. Jest to ryzyko warunkowe dla kopii wykonywanych wewnątrz tego kontenera. | Zamontować dedykowany trwały katalog docelowy i wskazać go jawnie. W środowisku testowym potwierdzić dostępność archiwum po odtworzeniu kontenera i po utracie wolumenu danych. Sprawdzić odrębną kopię poza hostem. |

## P2. Kontrakt narzędzi i wydajność

- **B12.** Narzędzia MCP `invoice_list` i `expense_list` dla samego `month=5` zwróciły również czerwiec. Suma wzrosła ze 100 do 200. [Oba zapytania](../src/jdg_ksiegowy/registry/repository.py#L227) stosują filtr miesiąca wewnątrz warunku roku. Wspólna walidacja CLI i MCP powinna odrzucać miesiąc bez roku lub jasno definiować i zwracać użyty rok.
- **B13.** [ToolDef](../src/jdg_ksiegowy/cli/mcp_server.py#L84) wyprowadza `destructive_hint` z wymogu potwierdzenia. W próbie `backup` usunął plik testowy w ramach retencji przy wskazówce `false`. [Specyfikacja MCP](https://modelcontextprotocol.io/specification/2025-11-25/schema#toolannotations) przypisuje tej wartości operacje wyłącznie dodające. Opisać możliwość usuwania niezależnie od potwierdzenia. Sprawdzić też synchronizację kalendarza i edycje rejestru. Wskazówki klienta nie stanowią mechanizmu autoryzacji.
- **B14.** [VatLedger](../src/jdg_ksiegowy/tax/vat_period.py#L54) przy 120 miesiącach i 10 000 elementów wykonał 2 410 000 odwiedzin elementów listy. Z zapisaną nadwyżką bezpośrednio poprzedniego miesiąca było ich 10 000. To pomiar iteracji w pamięci na powtórzonym modelu, bez pomiaru czasu SQL. Zgrupować dokumenty po okresach w jednym przebiegu, zapamiętać najwcześniejszy miesiąc i przejść po okresach iteracyjnie. Test odbioru powinien porównać wszystkie wyniki z dotychczasową metodą i ograniczyć liczbę pełnych przejść.

## B15. Kontrola parametrów i zmiany roku

[Tabela programu](../src/jdg_ksiegowy/tax/zus.py#L56) przeszła próby dla przychodów 60 000, 60 000,01, 300 000 i 300 000,01 zł. Wyniki wyniosły odpowiednio 498,35, 830,58, 830,58 i 1 495,04 zł. Są zgodne z [informacją ZUS o składce zdrowotnej w 2026 r.](https://www.zus.pl/-/informacja-w-sprawie-podstawy-wymiaru-sk%C5%82adki-oraz-kwoty-sk%C5%82adki-na-ubezpieczenie-zdrowotne-w-2026-r.?redirect=%2F).

Sprawdzono także dwa warianty z [tabel ZUS, str. 5–6](https://www.zus.pl/documents/10182/13364587/Sk%C5%82adki%2Bprzedsi%C4%99biorc%C3%B3w%2Bw%2B2026%2Broku_DFF.pdf#page=5) przy założeniu stopy wypadkowej 1,67% i składników ujętych w tych tabelach. Kwoty programu bez dobrowolnego chorobowego i z nim wyniosły 1 788,29 oraz 1 926,76 zł w trybie pełnym, a w preferencyjnym 420,86 oraz 456,18 zł. To kontrola przykładowych wariantów. Uprawnienie konkretnej osoby do ulg wymaga odrębnej oceny.

**Blokada gotowości na 2027 r.** Dla stycznia 2027 aplikacja zwróciła `ConfigMissingError`. W [tabelach ZUS](https://www.zus.pl/pl/firmy/rozliczenia-z-zus/skladki-na-ubezpieczenia) i [publikacjach GUS](https://stat.gov.pl/metainformacje/opis-wskaznikow-gus/wielkosci-i-wskazniki-oglaszane-gus/przecietne-miesieczne-wynagrodzenie-w-sektorze-przedsiebiorstw-wlacznie-z-wyplatami-z-zysku/) nie potwierdzono kompletu parametrów dla ryczałtu na 2027 r. Przed rozliczeniem nowego roku uzupełnić parametry, udokumentować źródło i datę obowiązywania i ponowić testy progowe. Zaktualizować testy blokady roku w `tests/test_tax_rules.py` i `tests/audit_jdg.py`.

## Zabezpieczenia i granice badania

Sprawdzono istniejące testy tokenu Bearer i walidacji parametrów MCP oraz izolację plików w konfiguracji obrazu. [Lista plików przekazywanych do budowania](../.dockerignore) ogranicza kontekst. Kontrola nazw śledzonych przez Git nie wykazała głównego `.env`, baz `.db` i `.sqlite`, archiwów `.fernet` ani plików pod `data/`. Nie badano historii Git, sekretów na hoście ani uprawnień działającego wdrożenia.

W [trybie OCR auto](../src/jdg_ksiegowy/expenses/ocr.py#L252) dowolny wyjątek lokalnego modelu może skierować dokument do skonfigurowanego dostawcy zewnętrznego. To przewidziana funkcja wymagająca świadomego wyboru. Dla pracy wyłącznie lokalnej wybrać `OCR_PROVIDER=ollama` i sprawdzić adres serwera. W próbach nie przekazano faktur do tych usług.

## Plan implementacji i odbioru

1. **Zabezpieczyć dane przed migracją (B17, B9, B10, B18).** Poprawić instrukcję kopii i wykonać próbne odtworzenie odłączone od oryginalnego katalogu. Zarejestrować listę brakujących plików. Zachować starszą kopię i klucz oddzielnie. Równolegle przygotować parametry nowego roku (B15).
2. **Odseparować dokumenty i środowiska (B1, B2, B3, B4, B20).** Najpierw blokada zapisu sprzedaży do kosztów, potem wybór deklaracji według środowiska i weryfikacja skrótu. Przy migracji wykonać raport dawnych konfliktów bez automatycznych zmian kwot. Wprowadzić niezmienne kopie złożonych XML i rozróżnić źródła kosztów.
3. **Uzgodnić zapłaty i przypomnienia (B5, B19, B6, B16).** Ustalić zasady wpłat częściowych i identyfikacji operacji bankowych. Przećwiczyć migrację na kopii z duplikatami. Sprawdzić powtórzony import, równoległy zapis i zmianę miesiąca.
4. **Powiązać podgląd z wykonaniem (B7, B8, B11, B12, B13).** Ujednolicić zachowanie CLI i MCP, w tym ponowienie po niepewnym wyniku. Odbiór obejmuje świeży PDF, częściową odmowę SMTP, zmianę wyniku OCR i poprawne adnotacje narzędzi.
5. **Zmierzyć i wdrażać etapami (B14).** Porównać czas, pamięć i liczby odczytów za 1, 12 i 120 miesięcy na odizolowanych danych. Przed włączeniem zapisów porównać na kopii kwoty okresów, liczbę dokumentów, statusy i skróty dowodów. Przy rozbieżności zatrzymać zapisy, zachować dziennik i uzgodnić operacje wykonane od czasu kopii. Samo odtworzenie starej bazy może ponownie otworzyć już zakończone operacje.
