# Integracja z grą Powiatówka

Gra zatwierdza faktury do zamówień opłaconych już kartą (Stripe), a `jdg` je wystawia, wysyła
do KSeF i odsyła grze numer faktury, numer KSeF oraz kod QR weryfikacji. PDF i e-mail do
nabywcy przygotowuje gra. Konfiguracja w `.env`:

| Zmienna | Opis |
|---|---|
| `POWIATOWKA_URL` | adres gry, np. `https://powiatowka.com` — tylko `https://` (`http://` wyłącznie dla localhost) |
| `POWIATOWKA_TOKEN` | token API faktur gry (na serwerze gry `INVOICE_API_TOKEN`), wysyłany jako `Authorization: Bearer` |
| `POWIATOWKA_ISSUED_ACK` | potwierdzenie wystawienia, domyślnie `json`, opcjonalnie `json_or_204` |
| `POWIATOWKA_FAILED_ACK` | potwierdzenie zgłoszenia błędu, domyślnie `json`, opcjonalnie `json_or_204` |

`jdg doctor` sprawdza adres i token, `jdg config` pokazuje tylko, czy token jest ustawiony.

## Przebieg

1. `jdg game pending` pokazuje planowane numery jdg, kwoty i czynności dla pobranych faktur.
   Nie wystawia dokumentów. Gra odnotowuje czas pobrania kolejki i zwróconych pozycji.
2. `jdg game sync` ponownie pobiera kolejkę i zwraca podsumowanie partii oraz token.
   Na tym etapie JDG nie wysyła dokumentów do KSeF ani raportów do gry.
3. `jdg game sync --confirm <token>` — po akceptacji przez człowieka, dla każdej faktury: zapis
   w rejestrze (numer z serii `A` albo `KOR`, XML FA(3), DOCX), wysyłka do KSeF w środowisku
   z `KSEF_ENV`, kod QR (adres i SVG) i zgłoszenie `issued` w grze. Wynik jest podawany osobno
   dla każdej faktury.

W sprawdzonej wersji gry (`045ede6f`) serwer wybiera do 100 zatwierdzonych pozycji
w kolejności zatwierdzenia, a następnie pomija korekty oczekujące na wystawienie
oryginału. Nawet przy pustym wyniku dalsze pozycje mogą czekać poza tym zakresem.
Jeżeli liczby w panelu operatora i w JDG się różnią, sprawdź stan pierwszych pozycji
i powiązanych oryginałów. Ten interfejs nie udostępnia kursora kolejnej strony.

Token obejmuje całą partię i traci ważność, gdy zmieni się lista faktur w grze, planowany numer
albo kwota, środowisko KSeF, dzień lub tryb potwierdzania zgłoszeń. Zgodnie z
[CRON.md](../CRON.md) zadania cykliczne mogą wywoływać wyłącznie `pending` dla tej integracji.

| `action` w podglądzie | Co zrobi `sync` |
|---|---|
| `issue` | wystawi fakturę, wyśle ją do KSeF i zgłosi w grze |
| `send` | faktura jest już w rejestrze (przerwany przebieg) — wyśle ją do KSeF i zgłosi |
| `report` | faktura ma numer KSeF — tylko ponowi zgłoszenie w grze |
| `wait` | sprawdź przyczynę w `problem`. Sama referencja wysyłki nie potwierdza jeszcze nadania numeru KSeF |
| `conflict` | operacja zatrzymana, przyczyna w `problem` lub `message`. HTTP 409 wymaga osobnego wyjaśnienia z grą |
| `fail` | `jdg` nie wystawi faktury — przyczyna trafia do gry (`failed`) |

## Potwierdzenia API gry

Oba odczyty GET wymagają HTTP 200 z obiektem JSON zgodnym z danym endpointem.
Dla POST do `issued` i `failed` obowiązują poniższe reguły klienta.

| Odpowiedź POST | Działanie klienta |
|---|---|
| 200 z `{"ok":true}` | Potwierdzenie w obu trybach. Pole `ok` musi mieć wartość logiczną `true`. Treść błędu w polu `error` wyklucza sukces. |
| 200 bez jednoznacznego potwierdzenia | `error`. Sprawdź wynik po stronie gry. |
| 202 | `waiting`. Przed kolejną zgodą sprawdź wynik w grze. Klient nie odpytuje kolejki. |
| 204 bez treści | Potwierdzenie wyłącznie w trybie `json_or_204` dla danego zgłoszenia. W trybie `json` wynik to `error`. |
| 409 przy `issued` | `conflict`. JDG blokuje ponowienie także po restarcie. |
| 409 przy `failed` | `conflict`. Sprawdź stan w grze. Poprawiona i zatwierdzona ponownie sprzedaż może otrzymać nowy plan. |
| Pozostałe odpowiedzi | `error`. Sprawdź komunikat danej pozycji. |

Wersja gry `045ede6f` zwraca HTTP 200 z `{"ok":true}` dla obu zgłoszeń. Pozostaw
oba tryby w ustawieniu `json`. W tej wersji 202 i 204 nie występują w ścieżkach sukcesu.
Przy zmianie API włącz `json_or_204` tylko dla endpointu, dla którego operator potwierdził,
że 204 oznacza zakończenie operacji. Po 202 potrzebny jest odrębny sposób ustalenia wyniku.

Przed każdym POST klient zapisuje próbę w lokalnym dzienniku. Ponowne użycie tego samego
tokenu dla tej próby jest blokowane również po utracie odpowiedzi. Jeśli pozycja nadal
widnieje w `pending`, odczytaj ostrzeżenia i sprawdź stan w grze. Dopiero po ustaleniu,
że trzeba powtórzyć zgłoszenie, zatwierdź nową partię. Przy zapisanym numerze KSeF
akcja `report` wysyła wyłącznie raport do gry. Ochrona zależy od wspólnej bazy i zachowania
dziennika. Nie gwarantuje jednokrotnego przetworzenia po stronie serwera.

## Sprawdzenie z lokalnym kodem serwera gry

Testy wymagają Node.js, lokalnej kopii Powiatówki z zainstalowanymi zależnościami gry
(w tym `tsx`) oraz środowiska testowego JDG. Domyślna ścieżka do gry to `../powiatowka`.
Inną zaufaną kopię wskaż w zmiennej środowiskowej `POWIATOWKA_REPO`. Uruchom z katalogu JDG

```sh
python -m pytest tests/contract_powiatowka.py -q
```

Testy są uruchamiane jawnie. [Klient testowy](../tests/contract_powiatowka.py)
przekazuje żądania przez standardowe wejście do [procesu Node](../tests/powiatowka_provider.mjs).
Wykonują się funkcje gry `invoiceSyncApi` i `InvoiceService`. Hono obsługuje żądania
w pamięci, z testowym tokenem. Wyniki zapytań bazy gry, zapis plików i KSeF są symulowane.
Testy nie sprawdzają SQL, konfiguracji wdrożenia, generowania PDF ani dostarczenia e-maila.

## Integralność dokumentów od migracji 0005

Przed aktualizacją zatrzymaj procesy zapisujące faktury i zabezpiecz kopię bazy oraz plików
z `data/`. Przy pierwszym otwarciu rejestru aplikacja dodaje pola `xml_sha256`,
`source_sha256` i `ksef_env`. Dotychczasowe pliki pozostają na miejscu. Dla nowych faktur
ścieżka zawiera identyfikator wpisu, np. `data/faktury/2026/12/<uuid>/faktura_A1_12_2026.xml`.
Integracje powinny korzystać z `xml_path` i `docx_path` zwracanych przez `jdg invoice show`.

- W trakcie zapisu aplikacja zajmuje numer i identyfikator z gry w transakcji przed utworzeniem
  plików. Jeżeli po zatwierdzeniu numer przestaje odpowiadać planowi, pozycja otrzymuje
  `conflict`. Sprawdź bieżący plan i ponownie zatwierdź partię.
- Zgoda na nową fakturę obejmuje treść FA(3) z pominięciem czasu wygenerowania. Po zapisie
  aplikacja sprawdza skrót całego pliku. Zmiana XML blokuje wysyłkę także przez `jdg ksef send`.
  Przy wznowieniu sprawdzana jest zgodność źródła i danych sprzedaży z zapisem w rejestrze.
- Nieprawidłowy format danych lub powtórzony UUID powodują lokalny konflikt. Pozostałe
  pozycje mogą przejść po potwierdzeniu. Wpis bez poprawnego UUID ma puste `id` i numer
  pozycji w opisie. Gra nie otrzymuje dla takich wpisów zgłoszenia `failed`.
- Raport po wysyłce wymaga zgodności środowiska KSeF. Starsze wpisy z numerem KSeF
  bez informacji o środowisku oraz stare korekty bez skrótu źródła wymagają ręcznej
  weryfikacji. Nie ponawiaj wysyłki do KSeF w celu uzupełnienia tych pól.
- `jdg ksef backfill` zwraca też `conflicts` z numerami faktur i przyczynami. Przy
  `--apply` zapisuje tylko jednoznaczne dopasowania z tym samym skrótem XML, zgodną datą,
  sprzedawcą i zgodnym znanym środowiskiem. Przy braku historycznego skrótu plik musi
  odpowiadać fakturze odtworzonej z rejestru.

## Idempotencja

Identyfikator faktury z gry jest zapisany przy fakturze jdg (`external_id` =
`powiatowka:<uuid>`, unikalny indeks, migracja `0004`). Kolejny przebieg po awarii, przerwie
albo nieudanym zgłoszeniu w grze niczego nie wystawia drugi raz, tylko wykonuje brakujące kroki.

- Zgłoszenie `issued` zawsze zawiera numer KSeF. Gdy KSeF przyjął fakturę bez numeru, należy
  uruchomić `jdg ksef backfill --apply`, a następnie ponownie `jdg game sync`.
- Błąd po zapisie faktury w rejestrze (KSeF, sieć, gra) nie jest zgłaszany jako `failed`,
  ponieważ faktura już istnieje; kolejny `sync` dokończy brakujące kroki.
- Od migracji 0006 rejestr zapisuje identyfikator próby przed wywołaniem KSeF. Jeżeli
  odpowiedź zaginęła, ponowny `sync` i bezpośrednie `jdg ksef send` blokują wysyłkę.
  Sprawdź `jdg ksef backfill` i stan dokumentu w tym samym środowisku. Przy zgodnym
  dopasowaniu użyj `jdg ksef backfill --apply`. Przed zatwierdzeniem `sync` sprawdź,
  czy akcja zmieniła się na `report`. Zobacz [procedurę uzgodnienia](wznowienie-wysylki.md).
- Przy `issued` gra obsługuje ponowienie dla dokumentu już wystawionego z tym samym
  identyfikatorem i numerem bez ponownego zapisu. Nie porównuje wtedy pozostałych pól.
  HTTP 409 z `invoice_number` oznacza, że numer należy do innej faktury w grze.
  `invoice_conflict` oznacza, że stan dokumentu uniemożliwia przyjęcie zgłoszenia.
  JDG zapisuje konflikt w dzienniku (`game.conflict`). Porównaj identyfikatory, numery
  faktur i numery KSeF przed podjęciem decyzji o dalszych działaniach.
- Faktura odrzucona (`failed`) może zostać poprawiona przez operatora w grze; po ponownym
  zatwierdzeniu wraca do kolejnego `pending`.

## Kwoty

Gra podaje kwoty brutto w groszach. `jdg` liczy VAT od netto osobno dla każdej pozycji, dlatego
dla pozycji wyszukiwana jest cena netto, przy której brutto `jdg` jest dokładnie równe brutto
z gry: `round(brutto / 1,23, 2)`, a następnie ±1 i ±2 grosze.

- Około co piątej kwoty brutto nie da się uzyskać w ten sposób (np. 899,00 zł albo 98,00 zł
  przy 23%). Taka faktura wraca do gry jako `failed` z wyjaśnieniem: wymaga metody od brutto
  (art. 106e ust. 7–8 ustawy o VAT) i trzeba ją wystawić ręcznie. Ceny w grze warto sprawdzić
  w `jdg game pending`.
- Brutto w XML FA(3) (pole `P_15`) musi się zgadzać z kwotą z gry. Rejestr `jdg` zaokrągla
  VAT połówkowy do parzystej, a FA(3) generowany przez ksef2 w górę (jak art. 106e ust. 11),
  więc kwoty, przy których netto kończy się na 0,50 zł (np. 1,84 zł brutto), także trafiają do
  ręcznego wystawienia.
- Faktura: brutto, netto i VAT muszą się zgadzać z grą co do grosza, bo PDF dla nabywcy
  przygotowuje gra ze swoich kwot. Przy fakturze jednopozycyjnej (takie wysyła gra) podział
  zgadza się zawsze, gdy brutto da się uzyskać; inny podział wraca do gry jako `failed`.
- Opis błędu wysyłany do gry (`failed`) jest w jednej linii, do 500 znaków, bez `<>{}`
  i znaków sterujących (gra odrzuciłaby go z HTTP 400); `<>` stają się `‹›`, a `{}` nawiasami.
- Korekta: pozycje różnicowe to stan po korekcie (z gry) minus stan przed nią (z rejestru `jdg`:
  faktura z dotychczasowymi korektami). Stan przed musi być równy `corrects.before.gross`,
  a netto, VAT i brutto korekty — dokładnie różnicom podanym przez grę, która dzieli każdy stan
  na netto i VAT od brutto całości. Przy częściowym zwrocie z faktury wielopozycyjnej podziały
  mogą się różnić o grosz; wtedy korekta wraca do gry jako `failed` i trzeba ją wystawić ręcznie.
- Okres VAT korekty ustalany jest jak w `jdg invoice correct`: zmniejszenie rozliczane jest
  w dacie korekty.

## Płatność na fakturze

Faktura z gry ma w FA(3) formę płatności „karta” (`FormaPlatnosci` 2), znacznik `Zaplacono`
i datę zapłaty z gry (czas polski), bez terminu płatności i numeru konta. Wizualizacja DOCX
pokazuje „Zapłacono kartą” i datę zapłaty. Korekta ma formę płatności „karta” i datę zwrotu,
jeżeli gra ją podała. Pozostałe faktury `jdg` (przelew z terminem) nie zmieniły się.

## Ograniczenia

- Obsługiwani są tylko nabywcy z Polski (firma z NIP albo osoba prywatna — w FA(3) `BrakID`)
  i waluta PLN. Faktury dla nabywców z UE i spoza UE trzeba wystawić ręcznie.
- Obsługiwane stawki VAT: 23, 8 i 5%.
- Sprzedaży bez faktur (B2C) ani zwrotów Stripe `jdg` nie księguje jeszcze w JPK_V7M.
  `jdg game summary --month RRRR-MM` pokazuje je z sumami do ręcznego ujęcia w ewidencji
  (zwrot Stripe to jedna narastająca kwota na płatność, od `first_at` do `last_at`).
- Faktura na żądanie po sprzedaży (`requestedAt`) dostaje ostrzeżenie, ponieważ sprzedaż mogła
  już trafić do zestawienia sprzedaży bez faktur za miesiąc sprzedaży.
- Korekt samych danych nabywcy (bez zmiany kwot) `jdg` nie wystawia.
- Przy `KSEF_ENV=test` podsumowanie ostrzega (`uwaga`), że numery KSeF i kody QR nie będą
  ważne dla nabywców, a gra wyśle je klientom.
