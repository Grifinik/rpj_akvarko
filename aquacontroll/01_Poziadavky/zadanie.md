# Zadanie projektu: AquaControl

**Názov:** IoT systém na monitorovanie kvality vody v akváriu (aplikácia AquaControl)

## Anotácia

Systém na monitorovanie kvality vody v akváriu, ktorý pomocou senzorov sleduje parametre vody, ako sú teplota, pH, TDS a zákal, a automaticky ukladá údaje na server. Aplikácia umožňuje zobrazovať aktuálne hodnoty, historické štatistiky a grafy, sledovať vývoj kvality vody a upozorniť používateľa na neštandardné hodnoty.

## Problém, ktorý projekt rieši

Kvalitu vody v akváriu (NO₂, NO₃, GH, KH, pH, Cl₂) sa dnes sleduje ručne testovacími prúžkami. Opakované testy stoja čas aj peniaze a z jednotlivých testov nie je vidieť, **kedy** hodnota stúpla alebo klesla. Cieľom je mať jedno miesto, kde sa merania ukladajú, zobrazujú v prehľadnej histórii a kde aplikácia sama upozorní na hodnotu mimo bezpečného rozsahu.

## Ciele

1. Ukladať merania (ručné aj automatické) do jednej databázy.
2. Zobrazovať aktuálny stav, históriu meraní a grafy.
3. Upozorniť používateľa, keď je hodnota príliš nízka alebo príliš vysoká.
4. Používať lacné komponenty a vlastný server, aby bolo riešenie cenovo dostupné.

## Hybridný prístup k meraniu

- **Automaticky:** teplota zo sondy DS18B20 pripojenej k ESP32 (hotové). pH, EC/TDS a zákal sú plánované – aplikácia už prijme ďalšie hodnoty, chýbajú senzory.
- **Ručne alebo skenovaním:** NO₂, NO₃, GH, KH, pH a Cl₂ sa merajú testovacím prúžkom a zadávajú sa do aplikácie, prípadne sa naskenujú kamerou. Ich lacné nepretržité meranie nie je jednoduché.
- Všetky hodnoty sú v tej istej databáze; hodnoty zo senzorov sa ukladajú po úsekoch, aby databáza zbytočne nerástla.

## Fázy projektu

| Fáza | Obsah | Stav |
|---|---|---|
| 1 | Desktopová aplikácia (Python, PyQt6, SQLite): ručné zadávanie, história, upozornenia, nastaviteľné hranice | **Hotové (v1.0)** |
| 2 | Skenovanie testovacieho prúžku kamerou alebo z fotky; používateľ hodnoty pred uložením skontroluje | **Hotové (v2.0)** |
| 3 | Server a príjem meraní z ESP32 so senzorom teploty, ukladanie po úsekoch | **Hotové (v2.0)** – server beží v aplikácii, len v miestnej sieti |
| 4 | Grafy, viac akvárií, databáza rýb a porovnanie vody s nárokmi rýb, obsádka, farebné témy | **Hotové (v2.0)** |
| ďalej | Export do CSV, ďalšie senzory (pH, TDS), notifikácie, prístup cez internet | Plánované |

## Rozsah verzie 2.0

Verzia 2.0 je lokálna desktopová aplikácia so zabudovaným HTTP serverom pre ESP32 (miestna sieť, token). Podrobný stav jednotlivých požiadaviek je v súboroch `funkcionalne-poziadavky.xlsx` a `nefunkcionalne-poziadavky.xlsx`.

## Technológie

- Aplikácia: Python, PyQt6 (rozhranie, grafy cez QPainter, kamera cez QtMultimedia), SQLite
- Server: `http.server` zo štandardnej knižnice Pythonu (POST /ingest, JSON)
- Zariadenie: ESP32, sonda DS18B20, Arduino (knižnice OneWire, DallasTemperature)
- Plánované: HTTPS, ďalšie senzory

## Výstupy projektu

Priečinok `aquacontroll` obsahuje požiadavky, analýzu (roly a use cases), návrh (ER diagram, schéma databázy, návrh rozhraní a formát dát zo snímačov), implementáciu (aplikácia a firmvér ESP32), testovanie, dokumentáciu (inštalačná a používateľská príručka) a prezentáciu.
