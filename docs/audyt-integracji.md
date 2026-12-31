# Audyt integracji JDG z 31.12.2026

## A8 po sprawdzeniu współbieżności i wyboru kalendarza

Przed poprawką pięć prób wykazało brak blokady drugiego zapisu, wybór pierwszego
kalendarza o wspólnej nazwie w podglądzie i przy zapisie oraz automatyczne szukanie
zastępstwa po HTTP 403 i 404. Wszystkie próby wykonano na atrapach Google.

| Sytuacja | Zachowanie po poprawce |
|---|---|
| Dwa zapisy z tym samym plikiem stanu | Drugi proces otrzymuje `CONFLICT` przed kontaktem z Google. System operacyjny zwalnia blokadę po zamknięciu procesu. |
| Kilka kalendarzy o tej samej nazwie bez wcześniejszego powiązania | JDG przegląda wszystkie strony wyników i zatrzymuje synchronizację. Wybierz kalendarz przez `GCAL_CALENDAR_ID`. |
| Nieczytelny plik stanu lub utrata dostępu do zapisanego kalendarza | JDG zachowuje dotychczasowe powiązanie. Sprawdź konto, uprawnienia i identyfikator. |
| Pierwszy podgląd bez kalendarza | `calendar_missing=true` i lista planowanych wpisów. Podgląd nie tworzy kalendarza ani pliku powiązania. |

Blokada obejmuje procesy korzystające z tego samego pliku `GCAL_STATE_PATH.lock`
na systemie plików obsługującym blokady. Niezależne katalogi danych i odrębne hosty
wymagają koordynacji harmonogramów. Podgląd może być nieaktualny w trakcie zapisu.
Przy utracie odpowiedzi Google przed ponowieniem sprawdź stan w kalendarzu.

W tym etapie przeszło **90 wybranych testów offline**, w tym 39 testów kalendarza.
[Testy współbieżności i wyboru](../tests/test_calendar_guard.py) objęły także przerwanie
procesu na Windows, błąd zapisu powiązania i zgodność wyników CLI oraz MCP. Przeszły
Ruff i mypy (87 plików źródłowych). Nie sprawdzano blokady na Linuksie ani synchronizacji
z kontem Google na żywo. [Instrukcja konfiguracji](../INSTALL.md) opisuje wybór ID.

## Stan po sprawdzeniu kodu serwera gry

**A7 zweryfikowano dla lokalnej wersji Powiatówki `045ede6f`.** Zalecam pozostawienie
obu trybów w ustawieniu `json`. Sprawdzone trasy zwracają HTTP 200 z `{"ok":true}`.
Obsługa 202 i 204 pozostaje przygotowaniem do ewentualnej zmiany API. Nie ustalono,
czy środowisko docelowe używa tej samej wersji serwera.

Porównano `apps/server/src/app.ts` (montowanie tras), `invoice-api.ts` (obsługa HTTP)
oraz `invoices.ts` (logika usług) z lokalnym commitem gry. Te trzy pliki były zgodne
z commitem. [Dwa testy między projektami](powiatowka.md#sprawdzenie-z-lokalnym-kodem-serwera-gry)
wykonały kod klienta, tras i serwisu z podstawionymi wynikami SQL. Sprawdzono cztery
operacje, w tym korektę do zera, zapis QR, odmowę, konflikty i zestawienie ze zwrotem.

**Wyniki weryfikacji.** Przeszło 505 testów offline. W standardowym zestawie wykonano
491 testów oraz osobno 12 wymagających lokalnych gniazd pętli zdarzeń Windows.
Kolejne dwa uruchomiono jawnie z lokalnym kodem gry. Cztery testy zewnętrzne pozostały
wyłączone. Przeszły też Ruff, mypy (86 plików) i `git diff --check`. Nie zmieniano
repozytorium gry, ustawień ani danych produkcyjnych.

| Obserwacja w kodzie gry | Skutek dla integracji |
|---|---|
| `pending()`, linie 365–382, zapisuje czas pobrania i wybiera maksymalnie 100 wierszy przed filtrowaniem korekt. | JDG uprzedza o zakresie podglądu. Jeśli pierwsze 100 pozycji czeka na oryginały z dalszej części kolejki, odczyt może zwracać pustą listę. To ryzyko wynikające z kolejności operacji. Nie ustalono, czy taki stan wystąpił w danych. |
| `issued()`, linie 384–402, rozróżnia zajęty numer i stan dokumentu. Przy tym samym ID i numerze wystawionej faktury kończy pracę bez porównania pozostałych pól. | Klient zachowuje przyczynę HTTP 409 także po ponownym odczycie rejestru. W teście utraty odpowiedzi i ponowienia przy starej kolejce drugi POST nie wywołał zapisu w grze, ponownego zapisu QR ani ponownej wysyłki do atrapy KSeF. HTTP 200 po powtórzeniu nie potwierdza zgodności wszystkich pól. |
| `failed()`, linie 403–409, aktualizuje tylko stany `approved` i `failed`. | Odmowa HTTP 409 daje `conflict`. Nowy plan po poprawieniu sprzedaży w grze nadal wymaga zgody. |

### Plan zmian po stronie operatora

1. Uzgodnić wersję serwera docelowego. Uruchomić testy kontraktu dla jej źródeł i porównać
   z bieżącym wynikiem. Przed przełączeniem sprawdzić SQL i rzeczywistą konfigurację
   w odizolowanym środowisku testowym.
2. W grze wybierać pozycje gotowe do pobrania przed zastosowaniem limitu. Dodać stabilne
   sortowanie po czasie zatwierdzenia i ID oraz informację o dalszych wynikach.
   Test odbioru powinien pokazać dostępną fakturę po 100 oczekujących korektach.
3. Dodać odczyt wyniku po ID, z numerami JDG i KSeF oraz statusem zgłoszenia. Przy
   ponowieniu porównać dane dokumentu, a rozbieżność zwrócić jako konflikt. W kliencie
   wyświetlić ustalony stan przed kolejną zgodą. Do tego czasu uzgadniać wynik w panelu
   operatora. Brak ID w odpowiedzi `pending` nie przesądza o przyjęciu zgłoszenia.

## Trzeci etap implementacji

- **A7.** [Reguły potwierdzania](powiatowka.md#potwierdzenia-api-gry) rozdzielają odczyty
  i oba rodzaje zgłoszeń. Klient wymaga przy HTTP 200 jawnego `ok: true` bez błędu,
  co zaostrza wcześniejsze kryterium. Pierwotną podstawą były przykłady w testach projektu. HTTP 202
  pozostawia wynik otwarty. Akceptacja pustego 204 jest domyślnie wyłączona. W obrębie
  jednej bazy rozpoczęcie POST zużywa zgodę na tę próbę. [Testy adaptera](../tests/test_game_contract.py)
  obejmują m.in. odpowiedzi niejednoznaczne, utratę odpowiedzi, zmianę konfiguracji i wyścig
  dwóch procesów roboczych symulowanych przez wątki.
- **A8.** Podgląd i zapis pomijają niejednoznaczne klucze i zwracają `conflicts`.
  [Testy kalendarza](../tests/test_calendar_sync.py) obejmują różną kolejność odpowiedzi,
  osierocone duplikaty, brak identyfikatora oraz powielone przypomnienia. Ochronę
  równoczesnych zapisów dodano w kolejnym etapie opisanym na początku dokumentu.

**Weryfikacja.** Przeszło 498 testów offline (486 i 12), Ruff, mypy dla 86 plików
źródłowych oraz `git diff --check`. Cztery testy zewnętrzne pozostały wyłączone.
Nie wykonywano operacji na danych produkcyjnych.

### Warunki przełączenia na przyszłą wersję API gry

1. Pozyskać przykłady odpowiedzi testowego serwera dla `issued` i `failed` oraz reguły
   obsługi ponowień i konfliktów. Dla 202 ustalić sposób odczytu końcowego wyniku.
   Dla 204 potwierdzić znaczenie odpowiedzi osobno dla obu operacji.
2. Dodać zanonimizowane przykłady do testów adaptera. Sprawdzić również korektę,
   odrzucenie i przerwanie po przyjęciu zgłoszenia. Przy rozbieżności odpowiedzi z regułami
   klienta wstrzymać przełączenie i dopasować adapter.
3. Na osobnej bazie i w środowisku testowym porównać plany `jdg game pending`,
   następnie wykonać kontrolowaną partię. Potwierdzić zgodność numerów i treści oraz
   brak drugiej wysyłki do KSeF po ponowieniu raportu. Przy rozbieżności zatrzymać
   synchronizację, zachować dziennik i uzgodnić otwarte zgłoszenia przed zmianą trybu.

## Stan po drugim etapie implementacji

**A4.** Migracja 0006 wprowadza trwałą blokadę wysyłki faktury i oznacza niepewne wyniki starszych prób MF. KSeF i JPK zapisują referencje przed oczekiwaniem na wynik. Ponowienie wymaga wcześniejszego rozstrzygnięcia niepewnej próby. [Procedura uzgodnienia](wznowienie-wysylki.md) opisuje obsługę błędów i ograniczenia.

Po drugim etapie przeszło **459 testów offline** w dwóch grupach (447 i 12). Cztery testy korzystające z zewnętrznych usług pozostają poza tym wynikiem. Przeszły też Ruff i mypy (85 plików źródłowych). [Regresje A4](../tests/test_integration_integrity.py) obejmują równoległe próby, utratę odpowiedzi, przerwanie podczas oczekiwania na wynik, duplikat, uzgodnienie bez ponowienia oraz odrzucenie nieaktualnego potwierdzenia. [Test klienta MF](../tests/test_mf_gateway_sandbox.py) sprawdza kolejność zapisów przed wysłaniem pliku i finalizacją. W testach użyto tymczasowych baz, atrap i kontrolowanego przerwania przez wyjątek. Nie symulowano fizycznego uszkodzenia dysku ani awarii zasilania.

Blokada działa w obrębie jednej bazy. Nie obejmuje odrębnych rejestrów ani utraty historii po odtworzeniu starej kopii. Nie da się wnioskować o braku przyjęcia przez usługę na podstawie samego upływu czasu.

## Pierwszy etap implementacji

Wprowadzono migrację 0005 i zabezpieczenia A9, A6, A5, A1, A2 oraz A3. Szczegóły działania i wskazówki do aktualizacji są w [instrukcji integracji](powiatowka.md#integralność-dokumentów-od-migracji-0005). Status JPK odczytuje wyłącznie wpisy z bieżącego środowiska MF, także przy wyszukiwaniu po referencji.

Po zmianach przeszło 447 testów offline (436 oraz 11 wymagających lokalnych gniazd pętli zdarzeń Windows), Ruff i mypy. [Testy regresji integracji](../tests/test_integration_integrity.py) obejmują m.in. kolizję zapisów, zmianę danych po zatwierdzeniu, wycofanie zapisu po błędzie DOCX oraz rozbieżności metadanych KSeF. Migrację sprawdzono na tymczasowych bazach, w tym z danymi z wersji 0004. Nie wykonano migracji produkcyjnej ani testów z usługami zewnętrznymi.

## Wyniki przed zmianami

**Werdykt po ponownej weryfikacji commitu `b0a960a`.** Najpoważniejszy odtworzony problem dotyczy zgodności dokumentu wysyłanego do KSeF z tym, który użytkownik zatwierdził. W dwóch próbach podsumowanie i XML wskazywały różnych nabywców (A9, A6). Przed włączeniem równoległych zapisów należy zamknąć A9. Przed włączeniem wznowień ze zmiennymi danymi źródłowymi należy zamknąć A6.

Koryguję wcześniejszą ocenę czterech bezwarunkowych P0. W A1 znaczenie ma jednoznaczność dopasowania, w A2 i A3 wspólny rejestr przy zmianie środowiska, a w A4 utrata wyniku po stronie klienta. Potwierdzono ponowienie żądania po potwierdzeniu przez użytkownika. Nie ma dowodu dwukrotnego przyjęcia dokumentu przez usługę. Brakuje podstaw do zatrzymania wszystkich zmian integracji.

## Zakres i granice pewności

Przegląd dotyczy przepływu Powiatówka → JDG → KSeF → Powiatówka, uzupełniania numerów, wysyłki i statusu JPK oraz synchronizacji kalendarza. Nie badano rzeczywistych danych, konfiguracji produkcyjnej ani usług na żywo. Nie ustalono częstości występowania opisanych warunków. Zgodność z przyszłym API wymaga specyfikacji docelowego interfejsu. Poza zakresem są poprawność rozliczeń, zgodność prawna, pełny przegląd OCR, poczty i infrastruktury.

Aplikacja ma wydzielonych klientów usług, unikalny identyfikator źródłowy faktury oraz dwufazową zgodę na partię. Zmiana środowiska unieważnia stary token. Przy zapisanej referencji KSeF aplikacja czeka na numer. Po nieudanym zgłoszeniu do gry i zapisaniu numeru KSeF ponawia tylko zgłoszenie. Te zabezpieczenia ograniczają ryzyko, ale nie obejmują wszystkich przypadków opisanych poniżej.

## Dowody z wersji b0a960a

- **428 testów projektu przeszło** w dwóch rozłącznych grupach. 417 uruchomiono w piaskownicy, 11 wymagających pętli zdarzeń Windows uruchomiono osobno poza nią na atrapach MF i lokalnym MCP. Wszystkie przebiegi wykluczały testy oznaczone `sandbox`. Czterech testów zewnętrznych nie uruchamiano. Poprzednie 80 testów mieści się w tych 428.
- **16 dodatkowych prób odtworzyło obserwacje** z tabeli. Próby dla naprawionych ścieżek przeniesiono do domyślnego zestawu testów i zmieniono ich oczekiwania na zgodne z nowym zachowaniem.
- **Środowisko testowe.** Lokalne .venv wskazuje inny profil Windows. Użyto CPython 3.15.2 i bibliotek z .venv, w tym win32, z osobnym katalogiem tymczasowym pytest. Przy wcześniejszym zatrzymaniu testu JPK diagnostyka stosu wykazała oczekiwanie w `socket.accept` przy tworzeniu lokalnej pary gniazd przez `asyncio`. Automatyczna kontrola odrzuciła pełny przebieg poza piaskownicą ze względu na dostęp do usług lub lokalnych danych. Zezwoliła na wąski zestaw 11 testów offline. Zatrzymanie nie dowodzi awarii bramki MF.
- W próbach A2 i A4 dla JPK zastąpiono wywołania bramki i wykonanie asynchroniczne gotowymi wynikami. Sprawdzono logikę aplikacji i stan tymczasowej bazy. W próbach gry użyto atrapy HTTP oraz atrapy wysyłki do KSeF. A9 wykorzystuje faktyczne zapisy XML i SQLite w katalogu testowym.

## Odtworzenie A9 przed poprawką

1. Dwa wątki planują różne faktury w tej samej serii. Oba wybrały numer A1 przed pierwszym zapisem. Bariera w teście wymusza tę kolejność.
2. Pierwszy zapisuje pliki i wpis firmy. Drugi zapisuje pliki osoby prywatnej pod tymi samymi nazwami. Ograniczenie unikalności numeru w SQLite odrzuca jego wpis.
3. W rejestrze pozostaje jedna faktura firmy. Plik wskazany przez ten wpis zawiera dane osoby prywatnej. Dane pierwszego zlecenia w grze pozostały bez zmian.
4. Przy wznowieniu użytkownik widzi firmę. Po zatwierdzeniu do atrapy KSeF trafia XML osoby prywatnej. Kontrola pola P_2 przechodzi, ponieważ oba dokumenty mają ten sam numer.

Przyczyną jest kolejność operacji w `store_new` w `app/invoices.py` w b0a960a. Nazwy plików wynikają z numeru, a zapis plików poprzedza zapis w bazie. Wybór numeru nie rezerwuje go. Kontrola przed wysyłką sprawdza numer faktury, lecz nie tożsamość nabywcy. Próba A9 dowodzi istnienia tej kolejności zdarzeń. Nie mierzy jej prawdopodobieństwa.

## Wnioski i warunki odbioru

P0 oznacza blokadę wdrożenia **w podanym scenariuszu**. P1 oznacza zalecaną poprawkę przed rozszerzeniem automatyzacji. P2 obejmuje porządkowanie danych. Ścieżki są względne wobec `src/jdg_ksiegowy/`.

| ID i priorytet | Obserwacja oraz warunek | Kryterium odbioru |
|---|---|---|
| A9 P0 przy współbieżności | Dwa zapisy z tym samym numerem mogą pozostawić w rejestrze ścieżkę do cudzego XML. Szczegóły powyżej. | Konflikt zapisu nie zmienia żadnego z plików zwycięskiej faktury. Błędne powiązanie XML blokuje wysyłkę. |
| A6 P0 przy zmiennym nabywcy | app/game.py:265–303, 514–527, 566–577. Przy wznowieniu dla tego samego UUID podsumowanie pokazało osobę z bieżącego API, a wysłany XML zawierał NIP firmy z rejestru. Nie ustalono, czy gra dopuszcza taką zmianę po zatwierdzeniu. | Porównywać istotne dane źródła z utrwalonym dokumentem. Przy rozbieżności pokazać konflikt i wstrzymać wysyłkę oraz raport. Budować podsumowanie z dokładnie tego dokumentu, który zostanie wysłany. |
| A1 P1, blokada niejednoznacznego `--apply` | ksef/backfill.py:38–56. Dwa różne numery KSeF dla tego samego numeru lokalnego w odwrotnej kolejności dały dwa różne zapisy w SQLite, także bez referencji wysyłki. Dane były syntetyczne. Sam brak referencji bywa zamierzony przy naprawie historii. | Grupować kandydatów. Sprawdzać środowisko, sprzedawcę i zgodność dokumentu. Przy wielu kandydatach lub braku wystarczających danych zgłaszać konflikt bez zapisu. |
| A2 P1 przy wspólnej bazie | app/jpk.py:446–473. Zarówno lista, jak i zapytanie po referencji przekazały wpis prod do klienta test. Symulowane HTTP 404 zmieniło kod statusu wpisu na 404, a stan pozostał submitted. Nie wykazano fałszywego odrzucenia. | Filtrować po środowisku przed zapytaniem, także przy wskazaniu referencji. Dla obcego środowiska brak wywołania i zmian w bazie. |
| A3 P1 przy zmianie środowiska | app/game.py:639–654, 691–692. Po awarii raportu i zmianie test → prod stary token został odrzucony. Po nowym zatwierdzeniu raport połączył numer z testu z produkcyjnym adresem QR. | Zachować kontekst wystawienia wraz ze skrótem XML. Wstrzymać raport przy zmianie środowiska, sprzedawcy lub dokumentu. Historię bez wiarygodnego kontekstu skierować do weryfikacji. |
| A4 P1, przed automatycznym ponawianiem | app/ksef.py:109–139, app/jpk.py:387–438. Po błędzie lokalnego zapisu wyniku KSeF ponowny zatwierdzony przebieg przesłał te same bajty drugi raz. Przy JPK symulacja niepewnego wyniku FinishUpload doprowadziła do dwóch prób z identycznym XML. [Instrukcja gry](powiatowka.md) opisuje ponowienie i ręczny backfill po duplikacie. | Zapisać zamiar i możliwie wcześnie referencję. Po niepewnym wyniku uzgodnić stan przed kolejną wysyłką. Gdy nie jest to możliwe, wymagać decyzji po ręcznej weryfikacji. |
| A5 P1 | app/game.py:251–256, 633–636. Po wymuszonej awarii pierwszego zapisu druga pozycja otrzymała A1 zamiast A2 z podsumowania. Podgląd nazywa numer planowanym, a zapis celowo eliminuje luki. To niespójność zakresu zgody. | Ustalić wiążący charakter numeru. Zalecam ponowne potwierdzenie zmienionej pozycji lub wcześniejszą rezerwację. |
| A6 P1, walidacja partii | app/game.py:259–292, 672–680. Rekord bez UUID zatrzymał planowanie również poprawnej pozycji. Brak pola gross przy poprawnym UUID po zatwierdzeniu spowodował zgłoszenie failed. | Oddzielić błędy schematu od odmów biznesowych. Pokazać wadliwe wpisy i nie odsyłać automatycznej odmowy przy nierozpoznanym formacie. |
| A7 zgodność przyszłego API | powiatowka/client.py:177–205. Atrapy odpowiedzi 202 z JSON i 204 bez treści dały błąd. Brak dowodu, że obecna gra dopuszcza te odpowiedzi. | Zweryfikować kontrakt każdego endpointu. Jeżeli przewiduje 202 lub 204, uwzględnić ich odrębne znaczenie w adapterze i testach. |
| A8 P2 | calendar/sync.py:87–120. Dla dwóch osieroconych wydarzeń o tym samym kluczu jeden przebieg usuwa tylko ostatnie. Kolejny przebieg może usunąć pozostałe. | Uzgadniać wszystkie zdarzenia klucza. W dry-run pokazywać konflikty i pomijać niejednoznaczne usunięcia. |

## Plan przyjęty po audycie

1. **Zabezpieczyć zapis i zgodę (A9, A6, A5).** Do czasu naprawy ograniczyć zapisy do jednego procesu na rejestr i katalog dokumentów. Rezerwować numer w bazie przed publikacją plików. Tworzyć je pod unikalną ścieżką związaną z ID faktury. Rozróżnić zapis w toku i gotowy dokument. Powiązać zgodę z treścią wysyłanego XML i sprawdzić te same bajty bezpośrednio przed wysyłką. Dla starszych dokumentów porównać dane z rejestrem przed oznaczeniem jako zweryfikowane. Testować kolizję, awarię po rezerwacji i zmianę danych.
2. **Ograniczyć błędne powiązania (A1–A3).** Zablokować zapis niejednoznacznych dopasowań. Rozdzielić konteksty test i prod w odczycie statusu, wysyłce i raportowaniu. Sprawdzić migrację na kopii bazy. Nie przypisywać starym wpisom bieżącego środowiska na podstawie samej konfiguracji.
3. **Uzgadniać niepewne wyniki (A4).** Rozszerzyć istniejące wpisy filings dla MF i dodać trwały stan operacji wysyłki oraz raportowania KSeF. Trzymać wywołania sieciowe poza transakcją. Osobno testować awarie przed żądaniem, po wysłaniu, po odebraniu referencji i przed raportem.
4. **Dopasować adaptery do potwierdzonego kontraktu (A6, A7).** Ustalić reguły zmian po zatwierdzeniu, odpowiedzi HTTP, statusy i możliwości bezpiecznego ponowienia. Porównać starą i nową wersję offline dla faktur, korekt, błędów oraz treści zgody. Zachować interfejsy CLI i MCP. A8 wdrożyć niezależnie.
5. **Przełączać etapami.** Po testach regresji przejść przez wydzielone środowiska testowe. Porównać plany bez podwójnego zapisu, następnie sprawdzić jedną kontrolowaną partię. Przy rozbieżności zatrzymać wysyłki, uzgodnić otwarte operacje i wrócić do poprzedniego adaptera dla nowych spraw, zachowując historię.
