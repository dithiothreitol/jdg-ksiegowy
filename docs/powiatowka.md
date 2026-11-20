# Integracja z grą Powiatówka

Gra zatwierdza faktury do zamówień opłaconych już kartą (Stripe), a `jdg` je wystawia, wysyła
do KSeF i odsyła grze numer faktury, numer KSeF oraz kod QR weryfikacji. PDF i e-mail do
nabywcy przygotowuje gra. Konfiguracja w `.env`:

| Zmienna | Opis |
|---|---|
| `POWIATOWKA_URL` | adres gry, np. `https://powiatowka.com` — tylko `https://` (`http://` wyłącznie dla localhost) |
| `POWIATOWKA_TOKEN` | token API faktur gry (na serwerze gry `INVOICE_API_TOKEN`), wysyłany jako `Authorization: Bearer` |

`jdg doctor` sprawdza obie zmienne, `jdg config` pokazuje tylko, czy token jest ustawiony.

## Przebieg

1. `jdg game pending` — podgląd bez zmian w rejestrze i w grze: planowane numery jdg, kwoty
   i czynność dla każdej faktury z gry.
2. `jdg game sync` — faza pierwsza: podsumowanie całej partii i token, nic nie jest wysyłane.
3. `jdg game sync --confirm <token>` — po akceptacji przez człowieka, dla każdej faktury: zapis
   w rejestrze (numer z serii `A` albo `KOR`, XML FA(3), DOCX), wysyłka do KSeF w środowisku
   z `KSEF_ENV`, kod QR (adres i SVG) i zgłoszenie `issued` w grze. Wynik jest podawany osobno
   dla każdej faktury.

Token obejmuje całą partię i traci ważność, gdy zmieni się lista faktur w grze, planowany numer
albo kwota, środowisko KSeF lub dzień. Zgodnie z [CRON.md](../CRON.md) `sync` nie jest
uruchamiany z crona; cron i agent mogą najwyżej wywołać `pending`.

| `action` w podglądzie | Co zrobi `sync` |
|---|---|
| `issue` | wystawi fakturę, wyśle ją do KSeF i zgłosi w grze |
| `send` | faktura jest już w rejestrze (przerwany przebieg) — wyśle ją do KSeF i zgłosi |
| `report` | faktura ma numer KSeF — tylko ponowi zgłoszenie w grze |
| `wait` | KSeF przyjął fakturę bez numeru — czeka na `jdg ksef backfill --apply` |
| `conflict` | gra odrzuciła zgłoszenie (HTTP 409) — wymaga ręcznej korekty, `jdg` nie ponawia |
| `fail` | `jdg` nie wystawi faktury — przyczyna trafia do gry (`failed`) |

## Idempotencja

Identyfikator faktury z gry jest zapisany przy fakturze jdg (`external_id` =
`powiatowka:<uuid>`, unikalny indeks, migracja `0004`). Kolejny przebieg po awarii, przerwie
albo nieudanym zgłoszeniu w grze niczego nie wystawia drugi raz, tylko wykonuje brakujące kroki.

- Zgłoszenie `issued` zawsze zawiera numer KSeF. Gdy KSeF przyjął fakturę bez numeru, należy
  uruchomić `jdg ksef backfill --apply`, a następnie ponownie `jdg game sync`.
- Błąd po zapisie faktury w rejestrze (KSeF, sieć, gra) nie jest zgłaszany jako `failed`,
  ponieważ faktura już istnieje; kolejny `sync` dokończy brakujące kroki.
- Jeżeli przebieg przerwał się w trakcie wysyłki do KSeF, kolejny `sync` wyśle fakturę ponownie.
  Gdy KSeF uzna ją za duplikat (ma już fakturę o tym numerze), wynikiem jest `error`; wtedy
  `jdg ksef backfill --apply` dopisze numer KSeF, a następny `sync` zgłosi fakturę w grze.
- Odpowiedź HTTP 409 na zgłoszenie oznacza, że sprzedaż w grze zmieniono lub anulowano po
  pobraniu faktury. `jdg` zapisuje to w dzienniku (`game.conflict`) i nie ponawia zgłoszenia,
  a fakturę trzeba poprawić ręcznie w jdg i KSeF (np. korektą).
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
