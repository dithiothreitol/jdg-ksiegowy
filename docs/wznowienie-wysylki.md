# Uzgodnienie wysyłki KSeF i JPK po przerwaniu procesu

## Przed aktualizacją

Zatrzymaj wszystkie procesy korzystające z rejestru i wykonaj kopię bazy oraz dokumentów.
Pierwsze otwarcie rejestru uruchomi migrację 0006. Wszystkie instancje CLI, MCP i zadania
automatyczne muszą używać aktualnej wersji oraz tej samej bazy SQLite. Blokada w jednej
bazie nie obejmuje kopii bazy na drugim komputerze.

Migracja zachowuje referencje MF. Starsze wpisy `submitting` oraz błędy `finish_failed`
otrzymują stan `uncertain`. Dla historycznych faktur KSeF bez śladu próby aplikacja nie
potrafi ustalić, czy wysyłka się rozpoczęła. Takie przypadki uzgodnij przed wznowieniem.

## KSeF

Po potwierdzeniu dokumentu aplikacja zapisuje identyfikator próby, środowisko i skrót
XML. Druga wysyłka tej faktury jest zablokowana również z innego procesu. Aplikacja
zapisuje referencję po otrzymaniu jej z SDK, a numer KSeF przed lokalnym zapisem UPO.
Po potwierdzonym odrzuceniu treści lub stwierdzonym błędzie przed nadaniem można ponowić
operację. Komunikat o duplikacie wymaga sprawdzenia oryginału.

1. Sprawdź, czy poprzedni proces nadal pracuje. Poczekaj na jego zakończenie.
2. W środowisku pierwotnej wysyłki wykonaj `jdg ksef backfill`. Zweryfikuj dopasowania
   oraz `conflicts`. Brak dopasowania nie rozstrzyga, czy KSeF przyjął dokument.
3. Przy zgodnych danych `jdg ksef backfill --apply` zapisze **wszystkie** dopasowane
   numery. Dla faktury z gry użyj `jdg game pending`. Akcja `report` oznacza, że pozostało
   przekazać wynik do gry. Sprawdź partię przed potwierdzeniem.

## JPK

Rejestr dopuszcza jedną nierozstrzygniętą wysyłkę na formularz, okres i środowisko.
Obejmuje to korekty i ponownie wygenerowany XML. `jdg jpk status` sprawdza aktualne
środowisko MF. Pole `id` w wyniku JSON to lokalny identyfikator wysyłki.

| Stan | Znaczenie i dalsza czynność |
|---|---|
| `submitting` | Trwa przygotowanie lub przesyłanie plików. Poczekaj na zakończenie procesu. |
| `uncertain` | Wynik finalizacji jest nieznany. Jeżeli istnieje referencja, ponawiaj sprawdzenie statusu. |
| `submitted` | Oczekiwanie na decyzję MF. Użyj `jdg jpk status`. |
| `accepted` | Dokument przyjęty. Sprawdź ścieżkę UPO. |
| `rejected` | Sprawdź przyczynę odrzucenia przed poprawką. |
| `error` | Aplikacja zakończyła próbę przed finalizacją lub operator potwierdził brak przyjęcia. |

## Gdy wynik pozostaje nieznany

Blokada nie wygasa automatycznie. **Nie odblokowuj dokumentu na podstawie upływu
czasu, samego błędu sieci, braku UPO, pustego wyniku ani odpowiedzi HTTP 404.**
Najpierw zatrzymaj wszystkie procesy wysyłające dokument i uzyskaj wiarygodne
potwierdzenie braku przyjęcia w odpowiednim środowisku. Jeżeli usługa potwierdziła
przyjęcie, zachowaj blokadę do uzgodnienia właściwego numeru lub referencji.

W środowisku Pythona z zainstalowaną aplikacją oraz właściwym `JDG_HOME` operator
może wyświetlić szczegóły próby. Poniżej przykładowe identyfikatory.

```text
python -m jdg_ksiegowy.recovery ksef A1/12/2026
python -m jdg_ksiegowy.recovery jpk 17
```

Sprawdź środowisko, identyfikator, skrót XML i referencję. Tylko po niezależnym
potwierdzeniu braku przyjęcia powtórz właściwe polecenie z opcją
`--confirmed-absent TOKEN` i tokenem z podglądu. Operator odpowiada za tę decyzję.
Polecenie działa lokalnie i nie pyta usług zewnętrznych. Zapisuje decyzję w dzienniku
w tej samej transakcji co odblokowanie. Nie wysyła dokumentów. Kolejna wysyłka
przechodzi przez zwykły proces potwierdzania.
