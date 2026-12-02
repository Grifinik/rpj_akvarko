# AquaControl

Aplikácia na evidenciu a sledovanie kvality vody v akváriu. Ročníkový projekt: IoT systém na monitorovanie kvality vody v akváriu.

Verzia **2.0** je desktopová aplikácia (Python, PyQt6, SQLite) so zabudovaným serverom, ktorý prijíma teplotu z dosky **ESP32** (sonda DS18B20) cez Wi-Fi.

## Čo aplikácia vie

- **viac akvárií** s názvom a objemom, každé s vlastnými meraniami, rybami a senzormi,
- zadať výsledky testu vody (NO₃, NO₂, GH, KH, pH, Cl₂) s dátumom a poznámkou, upraviť ich, vymazať a vymazanie vrátiť,
- **naskenovať testovací prúžok** kamerou alebo z fotky – hodnoty sa odhadnú z farieb a predvyplnia do formulára,
- **prijímať teplotu z ESP32** (`POST /ingest`, JSON s tokenom) a ukladať ju **po úsekoch** s toleranciou (napr. 866 hodnôt za 3 dni = 36 riadkov),
- Domov s kartou každého akvária: dlaždice so senzormi (aj „offline“), posledný test, upozornenia s radou,
- upozorniť na hodnotu mimo hraníc – štyri stupne pre každý parameter aj teplotu (zvýšené, odporúča sa zásah, príliš nízke / vysoké),
- históriu s farebným zvýraznením a **grafy** za zvolené obdobie (z testov aj zo senzora) so štatistikou,
- **ryby**: katalóg druhov, kontrola, či voda vyhovuje chovaným druhom, spoločné rozpätie a obsádka akvária,
- **sedem farebných tém** (Polnoc, Oceán, Akvascape, Západ slnka, Tmavá, Svetlá, Korál),
- **jednotky** podľa voľby: objem v litroch alebo galónoch, teplota v °C alebo °F (v databáze zostávajú litre a °C).

## Rýchly štart (Windows)

```
cd aquacontroll\04_Implementacia\src
py -m pip install -r requirements.txt
py aquacontroll.py
```

Pripojenie ESP32: Nastavenia → Senzory ESP32 → zapnúť server, potom nahrať `04_Implementacia/esp32/esp32_aquacontrol/esp32_aquacontrol.ino` (návod v inštalačnej príručke). Firmvér 2.0:

- nastavuje sa **cez mobil** – doska vytvorí Wi-Fi `AquaControl-XXXX` (heslo `akvarium123`), v kóde sa nič nemení,
- **nájde aplikáciu v sieti sama** (UDP „AQUACONTROL?“ na port 50505), IP adresu netreba zadávať,
- keď aplikácia nebeží, **odloží si merania** (až 12 h) a pošle ich neskôr po dávkach,
- voliteľne ukazuje teplotu na OLED displeji.

Bez dosky sa dá skúsiť tlačidlom „Poslať skúšobnú hodnotu“ alebo simulátorom (s `--outage 120` pošle aj 2 hodiny odložených meraní):

```
py aquacontroll\04_Implementacia\esp32\simulator_esp32.py TOKEN --outage 120
```

Podrobný postup je v `06_Dokumentacia/instalacna-prirucka.docx`.

## Testy

```
py aquacontroll\05_Testovanie\test_aquacontroll.py
```

41 automatických testov beží bez otvárania okna a pracuje s dočasnou databázou (všetky prechádzajú). Výsledky aj namerané časy sú v `05_Testovanie/testovacie-scenare.xlsx` a `test_results.json`.

## Štruktúra priečinka

| Priečinok | Obsah |
|---|---|
| `01_Poziadavky` | zadanie, funkčné a nefunkčné požiadavky, roly systému |
| `02_Analyza` | use cases (dokument a diagram) |
| `03_Navrh` | ER diagram, schéma databázy, návrh rozhraní (aj formát dát z ESP32), snímky obrazoviek v `obrazovky/` |
| `04_Implementacia/src` | zdrojový kód aplikácie a katalóg rýb |
| `04_Implementacia/esp32` | firmvér pre ESP32 a simulátor ESP32 |
| `05_Testovanie` | testovacie scenáre, zistené chyby, automatické testy |
| `06_Dokumentacia` | inštalačná a používateľská príručka |
| `07_Prezentacia` | prezentácia projektu (obrazovky, formát dát zo snímačov) |

## Stav a plány

Podiel splnených požiadaviek je v hárku „Prehľad“ v súboroch s požiadavkami (funkčné: 27 z 39 hotových, z povinných 80 %).

1. **Hotové (v2.0):** viac akvárií, skenovanie prúžku, príjem teploty z ESP32 po úsekoch, odložené merania a hľadanie aplikácie v sieti, grafy, ryby a obsádka, farebné témy, jednotky l/gal a °C/°F.
2. **Ďalej:** vyskúšať firmvér 2.0 na skutočnej doske, export do CSV, filter obdobia v Histórii, upozornenie mimo okna (notifikácia Windows).
3. **Neskôr:** ďalšie senzory na ESP32 (pH, TDS), zobrazenie na displeji pri akváriu, prístup mimo domácej siete (HTTPS).
