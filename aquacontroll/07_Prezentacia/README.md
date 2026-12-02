# Prezentácia – AquaControl 2.0 (skupina sk-17)

Prezentácia je online: https://claude.ai/artifact/3Tpyp79vuTjqHToVdLxkg1

Na stiahnutie ako PowerPoint (.pptx) alebo PDF: v prezentácii **Share › Export**. Stiahnutý súbor ulož do tohto priečinka.
Odkaz je súkromný – spolužiakom a učiteľovi ho treba najprv zdieľať (Share).

Snímky obrazoviek použité v prezentácii sú v `03_Navrh/obrazovky/` (téma Polnoc a galéria tém).

## Obsah (20 snímok, približne 11 minút)

| Snímky | Časť | Hovorí |
|---|---|---|
| 1 – 3 | Úvod: čo projekt rieši, ako sú časti prepojené | Alexander |
| 4 – 11 | **Formát dát zo snímačov**: čo meria ESP32, správa JSON, odpoveď servera, ukladanie po úsekoch, kontrola dát, odložené merania a hľadanie aplikácie v sieti | Kristína |
| 12 – 17 | **Obrazovky**: Domov, zadanie a skenovanie, história a grafy, ryby a nastavenia, farebné témy | Alexander |
| 18 – 20 | Záver: čo sme overili, čo ďalej, otázky | Alexander, obaja |

Ku každej snímke sú poznámky pre rečníka (čo povedať).

## Ukážka naživo (voliteľne)

1. Spustiť aplikáciu: `py 04_Implementacia\src\aquacontroll.py`.
2. Nastavenia → Senzory ESP32 → zapnúť server → **Poslať skúšobnú hodnotu**.
3. Alebo spustiť simulátor ESP32: `py 04_Implementacia\esp32\simulator_esp32.py TOKEN --every 5` a ukázať, ako sa na Domov a v grafe objavuje teplota.
