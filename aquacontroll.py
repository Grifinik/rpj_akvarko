"""AquaControl 2.0 - evidencia meraní kvality vody v akváriu (PyQt6 + SQLite, príjem dát z ESP32)."""
import json
import math
import os
import random
import shutil
import socket
import sqlite3
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

from PyQt6.QtCore import (
    QDateTime, QEvent, QLibraryInfo, QLocale, QObject, QPointF, QRect, QRectF, QSortFilterProxyModel, Qt, QTimer,
    QTranslator, pyqtSignal,
)
from PyQt6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QCompleter, QDateTimeEdit, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QTableWidget, QTableWidgetItem, QTextEdit, QToolTip, QVBoxLayout, QWidget,
)

try:  # kamera je voliteľná; bez QtMultimedia funguje zvyšok aplikácie
    from PyQt6.QtMultimedia import QCamera, QMediaCaptureSession, QMediaDevices, QVideoSink
    CAMERA_OK = True
except ImportError:
    CAMERA_OK = False


def data_dir():
    """Priečinok pre databázu a log: vedľa appky (z .exe vedľa .exe, nie do dočasného priečinka PyInstalleru).
    Ak sa tam nedá zapisovať (napr. Program Files), použije sa priečinok AquaControl v domovskom priečinku."""
    base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    if os.access(base, os.W_OK):
        return base
    fallback = os.path.join(os.path.expanduser("~"), "AquaControl")
    os.makedirs(fallback, exist_ok=True)
    return fallback


DATA_DIR = data_dir()


def resource_path(name):
    """Súbor dodaný spolu s appkou (pri .exe ho PyInstaller rozbalí do dočasného priečinka)."""
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), name)


APP_VERSION = "2.0"
CATALOG_PATH = resource_path("katalog_ryb.json")
PLANT_CATALOG_PATH = resource_path("katalog_rastlin.json")
DB_NAME = os.path.join(DATA_DIR, "aquarium.db")
DATE_FMT = "%Y-%m-%d %H:%M:%S"     # formát dátumu v databáze (Python)
QT_DATE_FMT = "yyyy-MM-dd HH:mm:ss"  # ten istý formát pre Qt


class Param(NamedTuple):
    key: str        # názov stĺpca v DB
    name: str
    unit: str
    lo: float       # pod touto hodnotou je výsledok príliš nízky
    note: float     # od tejto hodnoty je „zvýšené, ale ešte v norme“
    warn: float     # od tejto hodnoty sa odporúča zásah (napr. výmena vody)
    hi: float       # od tejto hodnoty je výsledok príliš vysoký (ako „výmena vody od ...“ na obale)
    top: float      # najvyššia hodnota, ktorú vieš zadať
    hint: str       # rada pri „príliš vysoké“
    warn_hint: str  # rada pri „odporúča sa zásah“
    fem: bool = False  # názov je ženského rodu (teplota) – kvôli tvaru „príliš vysoká“

    @property
    def title(self):
        return f"{self.name} ({self.unit})" if self.unit else self.name


class Limits(NamedTuple):
    lo: float
    note: float
    warn: float
    hi: float


class Aquarium(NamedTuple):
    id: int
    name: str
    liters: float | None  # None = objem nie je zadaný
    light: int | None = None  # 1 slabé, 2 stredné, 3 silné; None = neuvedené
    co2: int | None = None    # 0 bez CO₂, 1 s CO₂; None = neuvedené


LIGHT_WORDS = {1: "slabé", 2: "stredné", 3: "silné"}    # svetlo akvária
DEMAND_WORDS = {1: "nízke", 2: "stredné", 3: "vysoké"}  # nároky rastliny
GROWTH_WORDS = {1: "pomalý", 2: "stredný", 3: "rýchly"}  # rast rastliny


class StockConfig(NamedTuple):
    cm_ok: float          # cm rýb na liter vody: pohodlná obsádka
    cm_max: float         # cm rýb na liter vody: najviac
    cm_margin: float      # tolerancia navyše (cm rýb): ešte len „na hrane“
    liters_margin: float  # tolerancia objemu akvária (l) voči odporúčaniu obchodov


STOCK_DEFAULTS = {"cm_ok": 1.0, "cm_max": 2.0, "cm_margin": 10.0, "liters_margin": 10.0}

# Poradie ako na prúžku Tetra Test 6in1. Predvolené hranice vychádzajú z obalu testu (oblasti „O.K.“,
# „Water change“, „Use AquaSafe“) a dajú sa zmeniť v Nastaveniach. Stupeň, ktorý parameter nepotrebuje,
# má rovnakú hodnotu ako „hi“ (potom sa nikdy neuplatní).
PARAMS = [
    Param("no3", "NO₃", "mg/l", 0, 25, 50, 100, 250, "Vymeň časť vody.", "Odporúča sa výmena vody."),
    Param("no2", "NO₂", "mg/l", 0, 1, 1, 5, 250, "Vymeň časť vody a nepridávaj živočíchy.", "Odporúča sa výmena vody."),
    Param("gh", "GH", "°dGH", 4, 20, 20, 20, 250, "", ""),
    Param("kh", "KH", "°dKH", 3, 15, 15, 15, 250, "", ""),
    Param("ph", "pH", "", 6.8, 8.5, 8.5, 8.5, 14, "", ""),
    Param("cl2", "Cl₂", "mg/l", 0, 0.8, 0.8, 0.8, 250, "Použi AquaSafe.", ""),
]
KEYS = [p.key for p in PARAMS]
COLS = ", ".join(KEYS)
SET_COLS = ", ".join(f"{k} = ?" for k in KEYS)
NAMES = {p.key: p.name for p in PARAMS}
NAV = ["Domov", "Zadať merania", "Skenovať test", "História", "Grafy", "Ryby a rastliny", "Nastavenia"]
NAV_ICONS = ["🏠", "✍", "📷", "📋", "📈", "🐟", "⚙"]

# ----- Senzory ESP32 -----
# Teplotu meria len senzor (testový prúžok ju nemá). ESP32 môže posielať aj hodnoty z prúžku (napr. NO₂, GH, KH),
# ak na ne má senzor. Hodnoty sa neukladajú po jednej, ale po úsekoch: kým sa nová hodnota líši od začiatku úseku
# najviac o toleranciu, len sa predĺži posledný úsek (koniec, počet, priemer, minimum, maximum).
TEMP = Param("temp", "Teplota", "°C", 22, 27, 28, 30, 45, "Skontroluj ohrievač a teplotu v miestnosti.",
             "Teplota stúpa – skontroluj ohrievač a svetlo.", fem=True)
ALL_PARAMS = [TEMP] + PARAMS            # všetko, čo má hranice (teplota + prúžok)
SENSOR_PARAMS = {p.key: p for p in ALL_PARAMS}
TOLERANCE_DEFAULTS = {"temp": 0.2, "no2": 0.2, "no3": 5.0, "gh": 1.0, "kh": 1.0, "ph": 0.1, "cl2": 0.2}
SENSOR_DEFAULTS = {"server_on": "0", "server_port": "8080", "sensor_gap": "15", "sensor_offline": "10"}
MAX_BODY = 4096  # najväčšia povolená požiadavka (bajty), ESP32 posiela pár desiatok bajtov
MAX_READINGS = 150  # najviac odložených meraní v jednej správe (ESP32 ich posiela po 100, asi 3 KB)
MAX_AGO = 7 * 86400  # najstaršie odložené meranie, ktoré appka prijme (sekundy)
DISCOVERY_PORT = 50505  # UDP port, na ktorom appka odpovedá ESP32 na otázku „AQUACONTROL?“
DISCOVERY_ASK = b"AQUACONTROL?"

# ----- Jednotky zobrazenia -----
# V databáze je objem vždy v litroch a teplota v °C (aj ESP32 posiela °C). Podľa nastavenia sa len zobrazuje
# a zadáva v galónoch alebo °F. Galón = americký galón.
GALLON_L = 3.785411784
UNITS = {"volume": "l", "temp": "C"}  # načíta load_units() z nastavení


def load_units():
    UNITS["volume"] = "gal" if get_setting("unit_volume") == "gal" else "l"
    UNITS["temp"] = "F" if get_setting("unit_temp") == "F" else "C"


def gallons():
    return UNITS["volume"] == "gal"


def fahrenheit():
    return UNITS["temp"] == "F"


def vol(liters):
    """Litre -> zobrazená jednotka objemu."""
    return liters / GALLON_L if gallons() else liters


def vol_in(value):
    """Zadaný objem (v zobrazenej jednotke) -> litre."""
    return value * GALLON_L if gallons() else value


def vol_unit():
    return "gal" if gallons() else "l"


def vol_word():
    return "galón" if gallons() else "liter"


def vol_text(liters):
    return f"{round(vol(liters), 1):g} {vol_unit()}"


def temp_unit():
    return "°F" if fahrenheit() else "°C"


def shown(key, value):
    """Hodnota parametra v zobrazenej jednotke (mení sa len teplota)."""
    return value * 9 / 5 + 32 if key == "temp" and fahrenheit() else value


def stored(key, value):
    """Zadaná hodnota parametra -> jednotka v databáze."""
    return round((value - 32) * 5 / 9, 3) if key == "temp" and fahrenheit() else value


def shown_delta(key, value):
    """Rozdiel hodnôt (tolerancia) v zobrazenej jednotke: 0,2 °C = 0,36 °F."""
    return value * 9 / 5 if key == "temp" and fahrenheit() else value


def stored_delta(key, value):
    return round(value * 5 / 9, 3) if key == "temp" and fahrenheit() else value


def num(key, value):
    """Text hodnoty v zobrazenej jednotke: °F na 1 desatinné miesto, ostatné bez zmeny."""
    return f"{round(shown(key, value), 1):g}" if key == "temp" and fahrenheit() else f"{value:g}"


def unit_of(p):
    return temp_unit() if p.key == "temp" else p.unit


def title_of(p):
    return f"{p.name} ({unit_of(p)})" if unit_of(p) else p.name
PAGE_HOME, PAGE_MANUAL, PAGE_SCAN, PAGE_HISTORY, PAGE_CHARTS, PAGE_FISH, PAGE_SETTINGS = range(7)

# ----- Škála farieb testu Tetra Test 6in1 (hodnota, RGB políčka) -----
# Farby sú odmerané z fotky farebnej škály na obale (po vyrovnaní bielej). Svetlé políčka (NO₃ 0 a 10,
# NO₂ 0 a 1) sú takmer biele, preto sa od seba nedajú spoľahlivo rozlíšiť a appka ich označí ako nejasné.
# Ak chceš škálu doladiť, prepíš farby podľa vlastných skenov.
SCALES = {
    "no3": [(0, (227, 226, 226)), (10, (240, 240, 240)), (25, (210, 187, 191)), (50, (227, 192, 199)), (100, (240, 203, 214)), (250, (233, 145, 188))],
    "no2": [(0, (234, 237, 240)), (1, (240, 232, 230)), (5, (218, 167, 193)), (10, (229, 146, 184))],
    "gh": [(0, (49, 48, 30)), (4, (112, 68, 58)), (8, (154, 46, 36)), (16, (195, 73, 53))],
    "kh": [(0, (148, 124, 39)), (3, (138, 118, 38)), (6, (62, 67, 23)), (10, (49, 64, 24)), (15, (50, 62, 50)), (20, (19, 27, 44))],
    "ph": [(6.4, (207, 164, 51)), (6.8, (223, 132, 47)), (7.2, (198, 68, 33)), (7.6, (226, 58, 43)), (8, (218, 56, 66)), (8.4, (196, 45, 62))],
    "cl2": [(0, (198, 169, 60)), (0.8, (188, 164, 74)), (1.5, (147, 136, 56)), (3, (144, 139, 62))],
}
BRIGHTNESS_WEIGHT = 0.15  # jas farby sa počíta len málo, aby zmena expozície kamery nepokazila výsledok
UNSURE_DISTANCE = 45      # väčší rozdiel farby od škály = hodnota je nejasná
MIN_GAP = 8               # ak je druhý najbližší stupeň takmer rovnako blízko, hodnota je tiež nejasná
DARK_LEVEL, BRIGHT_LEVEL, UNEVEN_RATIO = 70, 230, 0.7  # kontrola osvetlenia

FISH_COLORS = {"ok": "#43a047", "note": "#1e88e5", "warn": "#e65100", "bad": "#c62828", "info": "#757575"}
LEVEL_ORDER = {"bad": 0, "warn": 1, "note": 2}
LEVEL_TEXT = {"bad": ("#c62828", "⚠"), "warn": ("#e65100", "⚠"), "note": ("#1e88e5", "ℹ")}   # farba a symbol v texte
LEVEL_CELL = {"bad": ((200, 60, 60), (255, 255, 255)), "warn": ((240, 150, 50), (0, 0, 0)),
              "note": ((255, 236, 160), (0, 0, 0))}                                             # pozadie a písmo v tabuľke

# ----- Farebné témy -----
# bg = pozadie okna, panel = bočné menu, card = karty a tabuľky, field = vstupné polia, hover = zvýraznenie,
# accent → accent2 = prechod farieb na aktívnych tlačidlách, on_accent = písmo na prechode.
# ok / note / warn / bad = farby stavu hodnôt (na svetlých témach tmavšie, aby boli čitateľné).
THEMES = {
    "polnoc": ("Polnoc (neón)", dict(
        bg="#0b0d17", panel="#10131f", card="#161a2b", field="#1d2238", hover="#232945", border="#2a3150",
        text="#eef0ff", muted="#8b91b3", accent="#ff3d7f", accent2="#7b5cff", on_accent="#ffffff",
        ok="#2fe39a", note="#ffd166", warn="#ff9f43", bad="#ff5470", dark=True)),
    "ocean": ("Oceán", dict(
        bg="#06161f", panel="#0a202c", card="#0d2a3a", field="#113447", hover="#164257", border="#1d4a61",
        text="#e3f4fb", muted="#86a9ba", accent="#00d1c1", accent2="#1e88e5", on_accent="#ffffff",
        ok="#3ddc97", note="#ffd166", warn="#ffa94d", bad="#ff6b6b", dark=True)),
    "akvascape": ("Akvascape", dict(
        bg="#0e1712", panel="#121f18", card="#17291f", field="#1c3226", hover="#223d2e", border="#2a4a38",
        text="#e5f2e9", muted="#8fae9a", accent="#3ddc84", accent2="#00b8a9", on_accent="#06210f",
        ok="#7ee787", note="#f2cc60", warn="#ffa657", bad="#ff7b72", dark=True)),
    "zapad": ("Západ slnka", dict(
        bg="#170f1a", panel="#1e1422", card="#26192b", field="#2e1f34", hover="#3a2741", border="#45304d",
        text="#fbeef5", muted="#b596a8", accent="#ff8a3d", accent2="#ff3d9a", on_accent="#ffffff",
        ok="#4ade80", note="#facc15", warn="#fb923c", bad="#f43f5e", dark=True)),
    "tmava": ("Tmavá", dict(
        bg="#121212", panel="#181818", card="#1e1e1e", field="#252525", hover="#2c2c2c", border="#383838",
        text="#e6e6e6", muted="#9a9a9a", accent="#4f8cff", accent2="#6c5ce7", on_accent="#ffffff",
        ok="#4caf50", note="#fdd835", warn="#ff9800", bad="#ef5350", dark=True)),
    "svetla": ("Svetlá", dict(
        bg="#f3f5fa", panel="#ffffff", card="#ffffff", field="#f7f9fc", hover="#e9eef8", border="#dbe1ec",
        text="#1b2130", muted="#687086", accent="#2f6bff", accent2="#7c4dff", on_accent="#ffffff",
        ok="#2e7d32", note="#b58900", warn="#e65100", bad="#c62828", dark=False)),
    "koral": ("Korál (svetlá)", dict(
        bg="#fff6f2", panel="#ffffff", card="#ffffff", field="#fffaf8", hover="#ffece5", border="#f2d8ce",
        text="#2d1f1c", muted="#8a6f68", accent="#ff6b4a", accent2="#ff3d7f", on_accent="#ffffff",
        ok="#2e7d32", note="#a77b00", warn="#d84315", bad="#c62828", dark=False)),
}
DEFAULT_THEME = "polnoc"


def build_style(t):
    """Qt stylesheet pre tému t (slovník farieb z THEMES)."""
    gradient = f"qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {t['accent']}, stop:1 {t['accent2']})"
    return f"""
    QMainWindow, QDialog, QMessageBox, QInputDialog {{ background: {t['bg']}; }}
    QWidget {{ color: {t['text']}; font-family: "Segoe UI", sans-serif; font-size: 10pt; }}
    QWidget#central, QStackedWidget, QScrollArea, QScrollArea > QWidget > QWidget {{ background: {t['bg']}; border: none; }}
    QFrame#sidebar {{ background: {t['panel']}; border-right: 1px solid {t['border']}; }}
    QLabel#logo {{ font-size: 17pt; font-weight: 800; color: {t['accent']}; padding: 6px 6px 14px 6px; }}
    QLabel#title {{ font-size: 20pt; font-weight: 800; padding-bottom: 4px; }}
    QLabel#muted {{ color: {t['muted']}; }}
    QPushButton {{ background: {t['card']}; border: 1px solid {t['border']}; border-radius: 10px; padding: 8px 14px; }}
    QPushButton:hover {{ border: 1px solid {t['accent']}; background: {t['hover']}; }}
    QPushButton:pressed {{ background: {t['field']}; }}
    QPushButton:disabled {{ color: {t['muted']}; border: 1px solid {t['border']}; background: {t['card']}; }}
    QPushButton#primary {{ background: {gradient}; color: {t['on_accent']}; border: none; font-weight: 700; }}
    QPushButton#primary:hover {{ background: {t['accent']}; }}
    QPushButton#nav {{ text-align: left; padding: 10px 14px; border: none; border-radius: 12px;
                       background: transparent; color: {t['muted']}; font-size: 11pt; font-weight: 600; }}
    QPushButton#nav:hover {{ background: {t['hover']}; color: {t['text']}; }}
    QPushButton#nav:checked {{ background: {gradient}; color: {t['on_accent']}; }}
    QLineEdit, QTextEdit, QDoubleSpinBox, QSpinBox, QDateTimeEdit, QComboBox {{
        background: {t['field']}; border: 1px solid {t['border']}; border-radius: 8px; padding: 5px 8px;
        selection-background-color: {t['accent']}; selection-color: {t['on_accent']}; }}
    QLineEdit:focus, QTextEdit:focus, QDoubleSpinBox:focus, QSpinBox:focus, QDateTimeEdit:focus, QComboBox:focus {{
        border: 1px solid {t['accent']}; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView, QListView#species_list {{ background: {t['card']}; border: 1px solid {t['border']};
        selection-background-color: {t['accent']}; selection-color: {t['on_accent']}; outline: none; }}
    QGroupBox {{ background: {t['card']}; border: 1px solid {t['border']}; border-radius: 14px;
                 margin-top: 20px; padding: 16px 12px 12px 12px; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 14px; padding: 2px 6px; color: {t['accent']};
                        font-weight: 700; }}
    QGroupBox QLabel, QGroupBox QCheckBox {{ background: transparent; }}
    QTableWidget {{ background: {t['card']}; alternate-background-color: {t['field']}; border: 1px solid {t['border']};
                    border-radius: 10px; gridline-color: {t['border']}; outline: none;
                    selection-background-color: {t['accent']}; selection-color: {t['on_accent']}; }}
    QHeaderView::section {{ background: {t['panel']}; color: {t['muted']}; border: none;
                            border-bottom: 1px solid {t['border']}; padding: 6px; font-weight: 700; }}
    QTableCornerButton::section {{ background: {t['panel']}; border: none; }}
    QCheckBox {{ spacing: 8px; }}
    QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 5px; border: 1px solid {t['border']};
                            background: {t['field']}; }}
    QCheckBox::indicator:checked {{ background: {gradient}; border: 1px solid {t['accent']}; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
    QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
    QScrollBar::handle {{ background: {t['border']}; border-radius: 4px; min-height: 30px; min-width: 30px; }}
    QScrollBar::handle:hover {{ background: {t['accent']}; }}
    QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
        background: none; width: 0; height: 0; }}
    QToolTip {{ background: {t['card']}; color: {t['text']}; border: 1px solid {t['accent']}; padding: 4px; }}
    """


# ================= DATABÁZA =================
def db(sql, args=(), fetch=False):
    with closing(sqlite3.connect(DB_NAME)) as conn:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.fetchall() if fetch else None


def db_many(sql, rows):
    """Viac zápisov naraz v jednom pripojení."""
    with closing(sqlite3.connect(DB_NAME)) as conn:
        conn.executemany(sql, rows)
        conn.commit()


def table_columns(table):
    return [r[1] for r in db(f"PRAGMA table_info({table})", fetch=True)]


def backup_database(reason):
    """Jednorazová záloha súboru databázy pred zmenou jeho štruktúry."""
    target = os.path.join(DATA_DIR, f"aquarium-zaloha-{reason}.db")
    if os.path.exists(DB_NAME) and not os.path.exists(target):
        try:
            shutil.copy2(DB_NAME, target)
        except OSError as exc:
            write_log(f"Zálohu databázy sa nepodarilo vytvoriť: {exc!r}")


def get_aquariums():
    return [Aquarium(*row) for row in db("SELECT id, name, liters, light, co2 FROM aquariums ORDER BY id", fetch=True)]


def first_aquarium_id():
    return db("SELECT MIN(id) FROM aquariums", fetch=True)[0][0]


def get_stock_config():
    return StockConfig(**{key: float(get_setting(f"cfg_{key}", str(default))) for key, default in STOCK_DEFAULTS.items()})


def has_measurements(aquarium_id=None):
    return bool(db("SELECT 1 FROM measurements WHERE aquarium_id = ? LIMIT 1",
                   (aquarium_id or first_aquarium_id(),), fetch=True))


def init_db():
    db("CREATE TABLE IF NOT EXISTS aquariums (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, liters REAL, light INTEGER, co2 INTEGER)")
    for col in ("light", "co2"):  # stará databáza: akvárium bez svetla a CO₂
        if col not in table_columns("aquariums"):
            db(f"ALTER TABLE aquariums ADD COLUMN {col} INTEGER")
    db("""CREATE TABLE IF NOT EXISTS measurements (
        id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT,
        ph REAL, kh REAL, gh REAL, no2 REAL, no3 REAL, cl2 REAL, note TEXT, aquarium_id INTEGER DEFAULT 1)""")
    db("""CREATE TABLE IF NOT EXISTS limits (
        key TEXT PRIMARY KEY, min_value REAL, max_value REAL, note_value REAL, warn_value REAL)""")
    db("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    db("""CREATE TABLE IF NOT EXISTS species (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, latin TEXT, grp TEXT,
        temp_min REAL, temp_max REAL, ph_min REAL, ph_max REAL, gh_min REAL, gh_max REAL, kh_min REAL, kh_max REAL,
        no3_max REAL, difficulty INTEGER, size_cm REAL, min_liters REAL, note TEXT, source TEXT, custom INTEGER DEFAULT 0,
        light INTEGER, co2 INTEGER, growth INTEGER, placement TEXT, height TEXT)""")
    db("""CREATE TABLE IF NOT EXISTS stock (
        id INTEGER PRIMARY KEY AUTOINCREMENT, species_id TEXT NOT NULL, count INTEGER NOT NULL, aquarium_id INTEGER DEFAULT 1)""")
    for table in ("measurements", "stock"):  # databáza zo staršej verzie (jedno akvárium): doplní sa stĺpec akvária
        if "aquarium_id" not in table_columns(table):
            if db(f"SELECT 1 FROM {table} LIMIT 1", fetch=True):
                backup_database("pred-viac-akvariami")
            db(f"ALTER TABLE {table} ADD COLUMN aquarium_id INTEGER DEFAULT 1")
    if not db("SELECT 1 FROM aquariums LIMIT 1", fetch=True):
        db("INSERT INTO aquariums (name, liters) VALUES ('Moje akvárium', NULL)")
    for col in ("size_cm", "min_liters"):
        if col not in table_columns("species"):
            db(f"ALTER TABLE species ADD COLUMN {col} REAL")
    for col, kind in (("light", "INTEGER"), ("co2", "INTEGER"), ("growth", "INTEGER"),
                      ("placement", "TEXT"), ("height", "TEXT")):  # rastliny: doplnené stĺpce v starej databáze
        if col not in table_columns("species"):
            db(f"ALTER TABLE species ADD COLUMN {col} {kind}")
    import_catalog()
    for col in ("note_value", "warn_value"):  # databáza zo staršej verzie nemá stupne „zvýšené“
        if col not in table_columns("limits"):
            db(f"ALTER TABLE limits ADD COLUMN {col} REAL")
    db_many("INSERT OR IGNORE INTO limits (key, min_value, max_value, note_value, warn_value) VALUES (?, ?, ?, ?, ?)",
            [(p.key, p.lo, p.hi, p.note, p.warn) for p in ALL_PARAMS])
    limits = get_limits()
    if get_setting("limits_v") != "2":
        # hranice zo starej verzie: horná hranica bola „najviac povolené“, teraz je „od tejto hodnoty je zle“;
        # nezmyselné dvojice (horná nie je nad dolnou, napr. Cl₂ 0 - 0) sa vrátia na predvolené
        db_many("UPDATE limits SET min_value = ?, max_value = ?, note_value = ?, warn_value = ? WHERE key = ?",
                [(p.lo, p.hi, p.note, p.warn, p.key) for p in PARAMS if limits[p.key].hi <= limits[p.key].lo])
        set_setting("limits_v", "2")
        limits = get_limits()
    # stupne pre riadky, ktoré ich ešte nemajú: predvolené, nie však nad vlastnou hornou hranicou
    db_many("UPDATE limits SET note_value = ?, warn_value = ? WHERE key = ?",
            [(min(p.note, min(p.warn, limits[p.key].hi)), min(p.warn, limits[p.key].hi), p.key)
             for p in PARAMS if limits[p.key].note is None or limits[p.key].warn is None])
    # senzory ESP32: hodnoty po úsekoch (ref = hodnota na začiatku úseku, od nej sa meria tolerancia)
    db("""CREATE TABLE IF NOT EXISTS sensor_segments (
        id INTEGER PRIMARY KEY AUTOINCREMENT, aquarium_id INTEGER NOT NULL, key TEXT NOT NULL, ref REAL NOT NULL,
        start TEXT NOT NULL, end TEXT NOT NULL, count INTEGER NOT NULL, total REAL NOT NULL, vmin REAL, vmax REAL)""")
    db("CREATE INDEX IF NOT EXISTS sensor_segments_last ON sensor_segments (aquarium_id, key, end)")
    if not get_setting("server_token"):  # kľúč, ktorý musí ESP32 poslať (aby do appky nezapisoval hocikto v sieti)
        set_setting("server_token", uuid.uuid4().hex[:12])
    if not get_setting("theme"):  # staršia verzia mala len prepínač tmavý / svetlý režim
        set_setting("theme", "tmava" if get_setting("dark_mode") == "1" else DEFAULT_THEME)


def get_limits():
    rows = db("SELECT key, min_value, note_value, warn_value, max_value FROM limits", fetch=True)
    return {key: Limits(lo, note, warn, hi) for key, lo, note, warn, hi in rows}


def get_setting(key, default=""):
    rows = db("SELECT value FROM settings WHERE key = ?", (key,), fetch=True)
    return rows[0][0] if rows else default


def set_setting(key, value):
    db("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))


class Finding(NamedTuple):
    level: str  # "bad" = príliš nízke / vysoké, "warn" = odporúča sa zásah, "note" = zvýšené, ale ešte v norme
    text: str
    hint: str


def level(value, lim):
    """Stupeň hodnoty: "ok", "note", "warn" alebo "bad". Hranice „od“ platia vrátane, dolná hranica „pod“."""
    if value < lim.lo or value >= lim.hi:
        return "bad"
    if value >= lim.warn:
        return "warn"
    return "note" if value >= lim.note else "ok"


def check(values, limits, params=PARAMS):
    """Vráti zoznam Finding pre všetky hodnoty, ktoré nie sú úplne v poriadku (najzávažnejšie prvé)."""
    found = []
    for p in params:
        lim, v = limits[p.key], values.get(p.key)
        if v is None:  # chýbajúca hodnota (napr. staršie alebo ručne upravené dáta) sa nevyhodnocuje
            continue
        lv = level(v, lim)
        shown_v = f"{num(p.key, v)} {unit_of(p)}".strip()
        e = "á" if p.fem else "é"  # „teplota je príliš vysoká“, ale „pH je príliš vysoké“
        low = "nízka" if p.fem else "nízke"
        if lv == "bad" and v < lim.lo:
            found.append(Finding(lv, f"{p.name} je príliš {low}: {shown_v} (pod {num(p.key, lim.lo)} je to už nízke)", ""))
        elif lv == "bad":
            found.append(Finding(lv, f"{p.name} je príliš vysok{e}: {shown_v} (od {num(p.key, lim.hi)} je to už vysoké)",
                                 p.hint))
        elif lv == "warn":
            found.append(Finding(lv, f"{p.name} je zvýšen{e}: {shown_v} (od {num(p.key, lim.warn)} sa odporúča zásah)",
                                 p.warn_hint))
        elif lv == "note":
            found.append(Finding(lv, f"{p.name} je zvýšen{e}, ale ešte v norme: {shown_v}", ""))
    return sorted(found, key=lambda f: LEVEL_ORDER[f.level])


def fmt(value):
    return "-" if value is None else f"{value:g}"


def write_log(text):
    """Zapíše správu do aquacontroll.log (chyba pri zápise sa ignoruje)."""
    try:
        with open(os.path.join(DATA_DIR, "aquacontroll.log"), "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():{DATE_FMT}}\n{text}\n\n")
    except OSError:
        pass


class SlovakTranslator(QTranslator):
    """Slovenský preklad Qt. Texty tlačidiel (Áno, Nie, Zrušiť) má preklad len pod starším menom QDialogButtonBox,
    preto sa pri QPlatformTheme hľadajú aj tam."""

    def translate(self, context, source, disambiguation=None, n=-1):
        text = super().translate(context, source, disambiguation, n)
        if not text and context == "QPlatformTheme":
            text = super().translate("QDialogButtonBox", source, disambiguation, n)
        return text


def handle_exception(exc_type, exc, tb):
    """Neočakávaná chyba: zapíše sa do aquacontroll.log a zobrazí sa okno namiesto pádu aplikácie."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    write_log("".join(traceback.format_exception(exc_type, exc, tb)))
    log = os.path.join(DATA_DIR, "aquacontroll.log")
    QMessageBox.critical(None, "Chyba", f"Nastala neočakávaná chyba:\n{exc}\n\nPodrobnosti sú v súbore {log}.")


def days_ago(date_text):
    try:
        days = (datetime.now().date() - datetime.strptime(date_text, DATE_FMT).date()).days
    except ValueError:
        return ""
    return "dnes" if days == 0 else "včera" if days == 1 else f"pred {days} dňami" if days > 1 else ""


# ================= RYBY =================
class Species(NamedTuple):
    id: str
    name: str
    latin: str
    grp: str            # ryba / krevetka ...
    temp: tuple | None  # (od, do) alebo None, ak zdroj hodnotu neuvádza (nekontroluje sa)
    ph: tuple | None
    gh: tuple | None
    kh: tuple | None
    no3_max: float | None
    difficulty: int | None
    size_cm: float | None     # dospelá veľkosť (cm), do výpočtu obsádky
    min_liters: float | None  # minimálny objem akvária podľa obchodov (l)
    note: str
    source: str
    custom: bool
    light: int | None = None   # rastliny: svetlo 1-3 (nízke/stredné/vysoké)
    co2: int | None = None     # rastliny: nároky na CO2 1-3
    growth: int | None = None  # rastliny: rast 1-3 (pomalý/stredný/rýchly)
    placement: str = ""        # rastliny: umiestnenie (popredie, plávajúca ...)
    height: str = ""           # rastliny: výška (text zo zdroja)


GROUP_ORDER = {"krevetka": 1, "rastlina": 2}  # iná skupina = 0 (ryby)


def is_plant(sp):
    return sp.grp == "rastlina"


def species_icon(sp):
    return "🌿" if is_plant(sp) else "🦐" if sp.grp == "krevetka" else "🐟"


SPECIES_COLS = ("id, name, latin, grp, temp_min, temp_max, ph_min, ph_max, gh_min, gh_max, kh_min, kh_max, "
                "no3_max, difficulty, size_cm, min_liters, note, source, custom, light, co2, growth, placement, height")
SPECIES_INSERT = f"INSERT OR IGNORE INTO species ({SPECIES_COLS}) VALUES ({', '.join('?' * 24)})"
RANGE_CHECKS = (("temp", "teplota"), ("ph", "pH"), ("gh", "GH"), ("kh", "KH"))  # kľúč v Species, názov
RANGE_UNITS = {"temp": " °C", "ph": "", "gh": " °dGH", "kh": " °dKH"}


def species_values(d):
    """Riadok pre tabuľku species zo záznamu v katalógu (JSON)."""
    def pair(key):
        value = d.get(key)
        return (value[0], value[1]) if value else (None, None)
    return (d["id"], d["name"], d.get("latin", ""), d.get("grp", ""), *pair("temp"), *pair("ph"), *pair("gh"),
            *pair("kh"), d.get("no3_max"), d.get("difficulty"), d.get("size_cm"), d.get("min_liters"),
            d.get("note", ""), d.get("source", ""), 0,
            d.get("light"), d.get("co2"), d.get("growth"), d.get("placement") or "", d.get("height") or "")


def import_catalog(path=None):
    """Doplní do databázy druhy z katalógu (bez cesty z katalógu rýb aj rastlín); druhy, ktoré v databáze už sú
    (aj upravené), sa nemenia. Chyba v jednom súbore nezastaví druhý."""
    if path is None:
        for catalog in (CATALOG_PATH, PLANT_CATALOG_PATH):
            import_catalog(catalog)
        return
    try:
        with open(path, encoding="utf-8") as f:
            items = json.load(f)["druhy"]
        rows = [species_values(d) for d in items]
    except (OSError, ValueError, KeyError, TypeError) as exc:  # appka funguje aj bez katalógu
        write_log(f"Katalóg druhov sa nenačítal ({os.path.basename(path)}): {exc!r}")
        return
    db_many(SPECIES_INSERT, rows)
    # databáza zo staršej verzie: druhom z katalógu sa doplní veľkosť a objem akvária (len ak ich ešte nemajú)
    db_many("UPDATE species SET size_cm = ?, min_liters = ?, source = ? "
            "WHERE id = ? AND custom = 0 AND size_cm IS NULL AND min_liters IS NULL",
            [(d.get("size_cm"), d.get("min_liters"), d.get("source", ""), d["id"])
             for d in items if d.get("size_cm") or d.get("min_liters")])


def get_species():
    def rng(lo, hi):
        return None if lo is None or hi is None else (lo, hi)
    return {r[0]: Species(r[0], r[1], r[2] or "", r[3] or "", rng(r[4], r[5]), rng(r[6], r[7]), rng(r[8], r[9]),
                          rng(r[10], r[11]), r[12], r[13], r[14], r[15], r[16] or "", r[17] or "", bool(r[18]),
                          r[19], r[20], r[21], r[22] or "", r[23] or "")
            for r in db(f"SELECT {SPECIES_COLS} FROM species", fetch=True)}


def get_stock(aquarium_id=None):
    """[(id záznamu, Species, počet)] pre druhy v akváriu; druh, ktorý z katalógu zmizol, sa preskočí.
    Poradie: ryby, krevety, rastliny (GROUP_ORDER), v rámci skupiny podľa poradia pridania."""
    species = get_species()
    stock = [(sid, species[spid], count)
             for sid, spid, count in db("SELECT id, species_id, count FROM stock WHERE aquarium_id = ? ORDER BY id",
                                        (aquarium_id or first_aquarium_id(),), fetch=True)
             if spid in species]
    return sorted(stock, key=lambda entry: GROUP_ORDER.get(entry[1].grp, 0))  # sorted je stabilné


def latest_water(aquarium_id=None):
    """(dátum, hodnoty) posledného merania v akváriu alebo None."""
    rows = db(f"SELECT date, {COLS} FROM measurements WHERE aquarium_id = ? ORDER BY date DESC, id DESC LIMIT 1",
              (aquarium_id or first_aquarium_id(),), fetch=True)
    return (rows[0][0], dict(zip(KEYS, rows[0][1:]))) if rows else None


def species_issues(sp, water):
    """Čo v nameranej vode druhu nevyhovuje (prázdny zoznam = v poriadku; chýbajúce hodnoty sa preskočia)."""
    issues = []
    for key, label in RANGE_CHECKS:
        rng, value = getattr(sp, key), water.get(key)
        if rng is None or value is None:
            continue
        if value < rng[0]:
            issues.append(f"{label} {num(key, value)} je pod {num(key, rng[0])}")
        elif value > rng[1]:
            issues.append(f"{label} {num(key, value)} je nad {num(key, rng[1])}")
    nitrate = water.get("no3")
    if sp.no3_max is not None and nitrate is not None and nitrate > sp.no3_max:
        issues.append(f"NO₃ {nitrate:g} je nad {sp.no3_max:g}")
    return issues


def common_ranges(species_list):
    """Pre každý parameter spoločné rozpätie všetkých druhov: {kľúč: (názov, od, do, kto má najvyššie "od", kto najnižšie "do")}.
    Ak je "od" väčšie ako "do", druhy sa v jednom akváriu nezlučujú."""
    out = {}
    for key, label in RANGE_CHECKS:
        items = [(sp, getattr(sp, key)) for sp in species_list if getattr(sp, key) is not None]
        if items:
            lo_sp, lo_rng = max(items, key=lambda i: i[1][0])
            hi_sp, hi_rng = min(items, key=lambda i: i[1][1])
            out[key] = (label, lo_rng[0], hi_rng[1], lo_sp.name, hi_sp.name, key)
    return out


def fish_lines(species_list, water):
    """Vyhodnotenie vody pre druhy v akváriu: zoznam (stupeň, text, ikona), stupeň je "ok", "warn" alebo "bad"."""
    lines = []
    for sp in species_list:
        lines += [("warn", f"{sp.name}: {issue}", species_icon(sp)) for issue in species_issues(sp, water)]
    for label, lo, hi, lo_name, hi_name, key in common_ranges(species_list).values():
        if lo > hi:
            lines.append(("bad", f"{label}: {lo_name} potrebuje aspoň {num(key, lo)}, ale {hi_name} znesie najviac "
                                 f"{num(key, hi)} – tieto druhy sa v jednom akváriu nezlučujú", "🐟"))
    if not lines and species_list and water:
        lines.append(("ok", "Hodnoty vody vyhovujú všetkým druhom.", "🐟"))
    return lines


def stocking_lines(entries, liters, cfg):
    """Obsádka akvária: entries = [(Species, počet)], liters = objem alebo None.
    Zoznam (stupeň, text), stupeň je "ok", "note", "warn", "bad" alebo "info". Rastliny sa nerátajú."""
    entries = [(sp, n) for sp, n in entries if not is_plant(sp)]
    if not entries:
        return []
    if not liters:
        return [("info", "Objem akvária nie je zadaný (Nastavenia → Akváriá), obsádku nie je s čím porovnať.")]
    lines = []
    sized = [(sp, n) for sp, n in entries if sp.size_cm]
    if sized:
        total = sum(sp.size_cm * n for sp, n in sized)
        base = f"Obsádka: {total:g} cm rýb v {vol_text(liters)} ({total / vol(liters):.1f} cm na {vol_word()})"
        if total <= cfg.cm_ok * liters:
            lines.append(("ok", base + " – v poriadku."))
        elif total <= cfg.cm_max * liters:
            lines.append(("note", base + " – plné, ale ešte v norme."))
        elif total <= cfg.cm_max * liters + cfg.cm_margin:
            lines.append(("warn", base + " – už je to na hrane."))
        else:
            lines.append(("bad", base + " – príliš veľa rýb."))
    unknown = [sp.name for sp, _ in entries if not sp.size_cm and sp.grp != "krevetka"]
    if unknown:
        lines.append(("info", "Veľkosť nie je známa pri: " + ", ".join(unknown) + " (do obsádky sa nezapočítali)."))
    for sp, _ in entries:
        if sp.min_liters and liters + cfg.liters_margin < sp.min_liters:
            lines.append(("warn", f"{sp.name}: obchody odporúčajú akvárium aspoň {vol_text(sp.min_liters)} "
                                  f"(máš {vol_text(liters)})"))
    return lines


def plant_issues(sp, aquarium):
    """Čo akváriu rastline nevyhovuje (svetlo, CO₂); neznáme hodnoty sa preskočia."""
    issues = []
    if sp.light is not None and aquarium.light is not None and sp.light > aquarium.light:
        issues.append(f"potrebuje viac svetla (nároky: {DEMAND_WORDS[sp.light]}, akvárium: {LIGHT_WORDS[aquarium.light]})")
    if sp.co2 == 3 and aquarium.co2 == 0:
        issues.append("potrebuje pridávať CO₂")
    return issues


def plant_effect(sp):
    """Ako rastlina pôsobí na dusičnany a riasy (prázdny text, ak rast nie je známy)."""
    text = {3: "odoberá veľa dusičnanov (NO₃) a fosfátov, súperí s riasami o živiny",
            2: "odoberá dusičnany (NO₃) stredne",
            1: "na dusičnany má malý vplyv; listy žijú dlho a môžu na nich rásť riasy"}.get(sp.growth, "")
    if text and "plávajúca" in sp.placement:
        text += "; tieni akvárium"
    return text


def no3_high(water, limits):
    """True, ak je nameraný NO₃ na hornej výstražnej hranici alebo nad ňou (nízky NO₃ pod dolnou hranicou sa nepočíta)."""
    value = water.get("no3")
    return value is not None and value >= limits["no3"].warn


def plant_lines(plants, aquarium):
    """Vyhodnotenie rastlín v akváriu: zoznam (stupeň, text), stupeň je "warn", "ok" alebo "info"."""
    lines = []
    for sp in plants:
        lines += [("warn", f"{sp.name}: {issue}") for issue in plant_issues(sp, aquarium)]
    fast = sum(1 for sp in plants if sp.growth == 3)
    if fast:
        lines.append(("ok", f"Rýchlo rastúce rastliny v akváriu: {fast} – odoberajú dusičnany (NO₃) a súperia s riasami o živiny."))
    missing = []  # čo sa nekontroluje, lebo to akvárium nemá zadané
    if aquarium.light is None and any(sp.light is not None for sp in plants):
        missing.append("Svetlo")
    if aquarium.co2 is None and any(sp.co2 == 3 for sp in plants):
        missing.append("CO₂")
    if missing:
        what = " a ".join(missing)
        verb = "nie sú" if len(missing) > 1 else "nie je"
        lines.append(("info", f"{what} akvária {verb} zadané (Nastavenia → Akváriá), "
                              f"nároky rastlín na {what.lower().replace('co₂', 'CO₂')} sa nekontrolujú."))
    return lines


def no3_plant_hint(plants, water, limits):
    """Tip na rýchlo rastúce rastliny, ak je NO₃ vysoké a žiadna taká rastlina v akváriu nie je."""
    if no3_high(water, limits) and not any(sp.growth == 3 for sp in plants):
        return "Rýchlo rastúce rastliny pomáhajú znižovať NO₃ – zváž ich pridanie."
    return None


def requirement_lines(sp, water):
    """Nároky druhu s aktuálnou hodnotou vody: ["pH: 6 – 8 · teraz 6.4 ⚠", ...]."""
    lines = []
    for key, label in RANGE_CHECKS:
        title = label.capitalize() if label.islower() else label  # „teplota“ -> „Teplota“, „pH“ ostane „pH“
        rng, value = getattr(sp, key), water.get(key)
        if rng is None:
            lines.append(f"{title}: neuvedené")
            continue
        now = "" if value is None else f" · teraz {num(key, value)} {'✔' if rng[0] <= value <= rng[1] else '⚠'}"
        unit = f" {temp_unit()}" if key == "temp" else RANGE_UNITS[key]
        lines.append(f"{title}: {num(key, rng[0])} – {num(key, rng[1])}{unit}{now}")
    if sp.no3_max is not None:
        value = water.get("no3")
        now = "" if value is None else f" · teraz {value:g} {'✔' if value <= sp.no3_max else '⚠'}"
        lines.append(f"NO₃: najviac {sp.no3_max:g} mg/l{now}")
    if sp.size_cm:
        lines.append(f"Dospelá veľkosť: {sp.size_cm:g} cm")
    if sp.min_liters:
        lines.append(f"Akvárium aspoň: {vol_text(sp.min_liters)}")
    return lines


def plant_detail_lines(sp, aquarium):
    """Nároky rastliny s porovnaním s akváriom: ["Svetlo: stredné · akvárium: slabé ⚠", ...]; neznáme sa vynechá."""
    lines = []
    if sp.light is not None:
        now = "" if aquarium.light is None else \
            f" · akvárium: {LIGHT_WORDS[aquarium.light]} {'⚠' if sp.light > aquarium.light else '✔'}"
        lines.append(f"Svetlo: {DEMAND_WORDS[sp.light]}{now}")
    if sp.co2 is not None:
        now = "" if aquarium.co2 is None else \
            f" · akvárium: {'s CO₂' if aquarium.co2 else 'bez CO₂'} {'⚠' if sp.co2 == 3 and aquarium.co2 == 0 else '✔'}"
        lines.append(f"CO₂: {DEMAND_WORDS[sp.co2]}{now}")
    if sp.growth is not None:
        lines.append(f"Rast: {GROWTH_WORDS[sp.growth]}")
    if sp.placement:
        lines.append(f"Miesto: {sp.placement}")
    if sp.height:
        lines.append(f"Výška: {sp.height}")
    if plant_effect(sp):
        lines.append(f"<b>Vplyv na vodu:</b> {plant_effect(sp)}")
    return lines


def image_path(species_id):
    for ext in ("jpg", "jpeg", "png"):
        path = os.path.join(DATA_DIR, "obrazky", f"{species_id}.{ext}")
        if os.path.exists(path):
            return path
    return None


def save_species_image(species_id, source_path):
    """Uloží fotku druhu zmenšenú na šírku najviac 400 px (JPEG), aby nezaberala veľa miesta. True = uložené."""
    image = QImage(source_path)
    if image.isNull():
        return False
    if image.width() > 400:
        image = image.scaledToWidth(400, Qt.TransformationMode.SmoothTransformation)
    os.makedirs(os.path.join(DATA_DIR, "obrazky"), exist_ok=True)
    return image.save(os.path.join(DATA_DIR, "obrazky", f"{species_id}.jpg"), "JPG", 85)


# ================= SENZORY ESP32 =================
def sensor_setting(key):
    return get_setting(key, SENSOR_DEFAULTS[key])


def get_tolerances():
    return {key: float(get_setting(f"tol_{key}", str(default))) for key, default in TOLERANCE_DEFAULTS.items()}


def parse_date(text):
    try:
        return datetime.strptime(text, DATE_FMT)
    except (TypeError, ValueError):
        return None


def store_reading(aquarium_id, key, value, when, tolerance, gap_minutes, conn=None):
    """Uloží jednu hodnotu zo senzora. Ak sa od začiatku posledného úseku líši najviac o toleranciu a senzor medzitým
    nevypadol (medzera najviac gap_minutes), predĺži sa posledný úsek; inak začne nový. Vráti "extended" / "new".
    conn = otvorené spojenie (pri dávke hodnôt sa uloží všetko naraz, commit urobí volajúci)."""
    if conn is None:
        with closing(sqlite3.connect(DB_NAME, timeout=10)) as conn:
            result = store_reading(aquarium_id, key, value, when, tolerance, gap_minutes, conn)
            conn.commit()
        return result
    now = when.strftime(DATE_FMT)
    # úsek, ktorý je v čase tesne pred meraním (pri živých dátach je to posledný úsek, pri odložených starší)
    last = conn.execute("SELECT id, ref, end FROM sensor_segments WHERE aquarium_id = ? AND key = ? AND end <= ? "
                        "ORDER BY end DESC, id DESC LIMIT 1", (aquarium_id, key, now)).fetchone()
    end = parse_date(last[2]) if last else None
    if (last and end and abs(value - last[1]) <= tolerance + 1e-9
            and timedelta(0) <= when - end <= timedelta(minutes=gap_minutes)):
        conn.execute("UPDATE sensor_segments SET end = ?, count = count + 1, total = total + ?, "
                     "vmin = min(vmin, ?), vmax = max(vmax, ?) WHERE id = ?", (now, value, value, value, last[0]))
        return "extended"
    conn.execute("INSERT INTO sensor_segments (aquarium_id, key, ref, start, end, count, total, vmin, vmax) "
                 "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)", (aquarium_id, key, value, now, now, value, value, value))
    return "new"


INGEST_LOCK = threading.Lock()  # server vybavuje požiadavky vo vláknach; úseky sa musia skladať jeden po druhom


def sensor_values(values, skipped, prefix=""):
    """{kľúč: hodnota} pre známe parametre v jednom meraní; neplatné hodnoty zapíše do skipped."""
    out = {}
    for key, param in SENSOR_PARAMS.items():
        if key not in values:
            continue
        try:
            value = float(values[key])
        except (TypeError, ValueError):
            skipped[prefix + key] = "nie je číslo"
            continue
        if not math.isfinite(value) or not 0 <= value <= param.top:  # napr. odpojený senzor DS18B20 hlási -127
            skipped[prefix + key] = f"mimo rozsahu 0 – {param.top:g}"
            continue
        out[key] = value
    return out


def ingest(data, token):
    """Spracuje JSON z ESP32, napr. {"token": "...", "aquarium": 1, "temp": 24.6}. Hodnoty môžu byť aj v "values".
    Odložené merania (keď appka nebežala) prídu v "readings": [{"temp": 25.1, "ago": 300}, ...], kde ago = pred koľkými
    sekundami sa namerali. Vráti odpoveď pre ESP32 (slovník). PermissionError = zlý kľúč, ValueError = zlé dáta."""
    if not isinstance(data, dict):
        raise ValueError("Očakávam JSON objekt.")
    if token and str(data.get("token", "")) != token:
        raise PermissionError("Nesprávny token.")
    ids = [a.id for a in get_aquariums()]
    try:
        aquarium_id = int(data.get("aquarium", ids[0]))
    except (TypeError, ValueError):
        raise ValueError("Pole aquarium musí byť číslo akvária.") from None
    if aquarium_id not in ids:
        raise ValueError(f"Akvárium {aquarium_id} neexistuje (sú: {', '.join(map(str, ids))}).")
    now, skipped, batch = datetime.now(), {}, []  # batch = [(čas merania, {kľúč: hodnota})]
    readings = data.get("readings")
    if readings is not None:
        if not isinstance(readings, list) or len(readings) > MAX_READINGS:
            raise ValueError(f"Pole readings musí byť zoznam s najviac {MAX_READINGS} meraniami.")
        for i, item in enumerate(readings):
            if not isinstance(item, dict):
                skipped[f"readings[{i}]"] = "nie je objekt"
                continue
            try:
                ago = float(item.get("ago", 0))
            except (TypeError, ValueError):
                ago = -1
            if not math.isfinite(ago) or not 0 <= ago <= MAX_AGO:
                skipped[f"readings[{i}].ago"] = f"musí byť 0 – {MAX_AGO} s"
                continue
            values = sensor_values(item, skipped, f"readings[{i}].")
            if values:
                batch.append((now - timedelta(seconds=ago), values))
    values = sensor_values(data["values"] if isinstance(data.get("values"), dict) else data, skipped)
    if values:
        batch.append((now, values))
    if not batch and not skipped:
        raise ValueError("Žiadna známa hodnota. Posielaj napr. temp, no2, no3, gh, kh, ph, cl2.")
    batch.sort(key=lambda item: item[0])  # najstaršie prvé, aby sa úseky skladali v poradí, v akom sa meralo
    tolerances, gap, stored = get_tolerances(), float(sensor_setting("sensor_gap")), {}
    with INGEST_LOCK, closing(sqlite3.connect(DB_NAME, timeout=10)) as conn:
        for when, values in batch:
            for key, value in values.items():
                segment = store_reading(aquarium_id, key, value, when, tolerances[key], gap, conn)
                stored[key] = {"value": value, "segment": segment, "count": stored.get(key, {}).get("count", 0) + 1}
        conn.commit()
    return {"ok": bool(stored), "aquarium": aquarium_id, "skipped": skipped, "stored": stored,
            "readings": len(batch)}


def latest_sensors(aquarium_id):
    """{kľúč: (priemer posledného úseku, čas poslednej hodnoty)} pre senzory akvária. Posledný úsek = najneskorší
    koniec (pri rovnakom čase novší záznam); odložené staršie merania tak neprebijú aktuálnu hodnotu."""
    rows = db("SELECT s.key, s.total / s.count, s.end FROM sensor_segments s WHERE s.aquarium_id = ? AND s.id = "
              "(SELECT t.id FROM sensor_segments t WHERE t.aquarium_id = s.aquarium_id AND t.key = s.key "
              "ORDER BY t.end DESC, t.id DESC LIMIT 1)", (aquarium_id,), fetch=True)
    return {key: (avg, parse_date(end)) for key, avg, end in rows if parse_date(end)}


def is_online(when):
    return when is not None and datetime.now() - when <= timedelta(minutes=float(sensor_setting("sensor_offline")))


def current_water(aquarium_id):
    """Aktuálna voda: hodnoty z posledného testu, ktoré prepíšu novšie hodnoty zo senzorov (ak je senzor online)."""
    latest = latest_water(aquarium_id)
    water = dict(latest[1]) if latest else {}
    test_time = parse_date(latest[0]) if latest else None
    for key, (value, when) in latest_sensors(aquarium_id).items():
        if is_online(when) and (key not in water or water[key] is None or test_time is None or when > test_time):
            water[key] = round(value, 2)
    return water


def has_sensor_data(aquarium_id):
    return bool(db("SELECT 1 FROM sensor_segments WHERE aquarium_id = ? LIMIT 1", (aquarium_id,), fetch=True))


def ago_text(when):
    seconds = (datetime.now() - when).total_seconds()
    if seconds < 90:
        return "práve teraz"
    if seconds < 3600:
        return f"pred {seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"pred {seconds / 3600:.0f} h"
    return f"pred {seconds / 86400:.0f} dňami"


def local_ip():
    """IP adresa počítača v miestnej sieti (tú treba zadať do ESP32). UDP „spojenie“ nič neposiela."""
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


class ServerBridge(QObject):
    """Signál zo serverového vlákna do okna (Qt ho doručí bezpečne v hlavnom vlákne)."""
    received = pyqtSignal(str)


class IngestHandler(BaseHTTPRequestHandler):
    """POST /ingest = hodnoty z ESP32, GET /status = test, či server beží."""
    server_version = f"AquaControl/{APP_VERSION}"

    def reply(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] == "/status":
            self.reply(200, {"ok": True, "app": "AquaControl", "version": APP_VERSION,
                             "time": datetime.now().strftime(DATE_FMT)})
        else:
            self.reply(404, {"ok": False, "error": "Použi POST /ingest alebo GET /status."})

    def do_POST(self):
        if self.path.split("?")[0] != "/ingest":
            return self.reply(404, {"ok": False, "error": "Neznáma adresa, použi /ingest."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            return self.reply(413 if length > MAX_BODY else 400, {"ok": False, "error": "Chýba telo alebo je príliš veľké."})
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            result = ingest(data, self.server.token)
        except PermissionError as exc:
            return self.reply(403, {"ok": False, "error": str(exc)})
        except (ValueError, UnicodeDecodeError) as exc:
            return self.reply(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # chyba databázy a pod.: zapíše sa do logu, appka nespadne
            write_log("Chyba pri príjme dát z ESP32:\n" + "".join(traceback.format_exception(exc)))
            return self.reply(500, {"ok": False, "error": "Chyba na strane appky, pozri aquacontroll.log."})
        self.reply(200, result)
        self.server.bridge.received.emit(f"{self.client_address[0]}: " + ", ".join(
            f"{SENSOR_PARAMS[k].name} {s['value']:g}" + (f" (+{s['count'] - 1} odložených)" if s["count"] > 1 else "")
            for k, s in result["stored"].items()))

    def log_message(self, *args):  # bez výpisov do konzoly
        pass


class DiscoveryResponder:
    """Odpovedá na UDP otázku „AQUACONTROL?“, ktorú ESP32 pošle do celej siete. Doska tak zistí adresu a port appky
    a IP adresu počítača netreba zadávať. Odpoveď prezradí len port; zapisovať sa dá aj tak iba s tokenom."""

    def __init__(self):
        self.sock = self.thread = None
        self.running = False

    def start(self, http_port):
        self.stop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("0.0.0.0", DISCOVERY_PORT))  # OSError, ak port používa iný program (napr. druhá appka)
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.5)  # aby vlákno vedelo skončiť
        self.sock, self.running = sock, True
        reply = json.dumps({"app": "AquaControl", "version": APP_VERSION, "port": http_port, "path": "/ingest"}).encode()
        self.thread = threading.Thread(target=self.loop, args=(reply,), daemon=True)
        self.thread.start()

    def loop(self, reply):
        while self.running:
            try:
                data, address = self.sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:  # Windows hlási aj „spojenie zrušené“ po neúspešnom odoslaní; čakáme ďalej
                if not self.running:
                    break
                continue
            if data.strip() == DISCOVERY_ASK:
                try:
                    self.sock.sendto(reply, address)
                except OSError:
                    pass

    def stop(self):
        if self.sock:
            self.running = False
            self.thread.join(2)
            self.sock.close()
            self.sock = self.thread = None


class SensorServer:
    """HTTP server v samostatnom vlákne, aby nebrzdil okno, a k nemu odpoveď na hľadanie appky v sieti."""

    def __init__(self, bridge):
        self.bridge, self.httpd, self.thread = bridge, None, None
        self.discovery, self.discovery_error = DiscoveryResponder(), ""

    @property
    def running(self):
        return self.httpd is not None

    def start(self, port, token):
        self.stop()
        self.httpd = ThreadingHTTPServer(("0.0.0.0", port), IngestHandler)  # OSError, ak je port obsadený
        self.httpd.daemon_threads = True
        self.httpd.token, self.httpd.bridge = token, self.bridge
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.discovery_error = ""
        try:  # bez hľadania server funguje ďalej, adresu treba zadať do ESP32 ručne
            self.discovery.start(port)
        except OSError as exc:
            self.discovery_error = f"UDP port {DISCOVERY_PORT} je obsadený ({exc.strerror or exc})"
            write_log("Hľadanie appky pre ESP32 sa nespustilo: " + self.discovery_error)

    def stop(self):
        self.discovery.stop()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = self.thread = None


# ================= SKENOVANIE TESTU (farby) =================
class Reading(NamedTuple):
    key: str
    rgb: tuple      # farba políčka na fotke
    value: float    # odhadnutá hodnota
    ref: tuple      # najbližšia farba zo škály
    sure: bool      # False = farba sa nepodobá stupňu škály alebo sedí na dva stupne naraz


def guide_cells(width, height):
    """Rámik s 6 políčkami vedľa seba (v poradí na prúžku), vycentrovaný v obraze."""
    cell = max(6, int(min(width * 0.84 / 6, height * 0.5)))
    x0, y0 = (width - 6 * cell) // 2, (height - cell) // 2
    return QRect(x0, y0, 6 * cell, cell), [QRect(x0 + i * cell, y0, cell, cell) for i in range(6)]


def center_of(rect):
    return rect.adjusted(rect.width() // 4, rect.height() // 4, -rect.width() // 4, -rect.height() // 4)


def average_color(image, rect):
    small = image.copy(center_of(rect)).scaled(8, 8, Qt.AspectRatioMode.IgnoreAspectRatio,
                                               Qt.TransformationMode.SmoothTransformation)
    colors = [small.pixelColor(x, y) for x in range(8) for y in range(8)]
    return tuple(round(sum(getattr(c, ch)() for c in colors) / 64) for ch in ("red", "green", "blue"))


def color_distance(a, b):
    """Rozdiel dvoch farieb: hlavne odtieň, jas len s malou váhou."""
    sa, sb = sum(a) or 1, sum(b) or 1
    hue = math.dist([255 * x / sa for x in a], [255 * x / sb for x in b])
    return hue + BRIGHTNESS_WEIGHT * abs(sum(a) - sum(b)) / 3


def match_scale(key, rgb):
    """Najbližší stupeň škály: (hodnota, farba stupňa, vzdialenosť, vzdialenosť druhého najbližšieho)."""
    (value, ref), (_, other) = sorted(SCALES[key], key=lambda step: color_distance(step[1], rgb))[:2]
    return value, ref, color_distance(ref, rgb), color_distance(other, rgb)


def analyze_strip(image, keys):
    """Pre každé políčko rámika nájde najbližší stupeň škály. keys = poradie parametrov v rámiku."""
    _, cells = guide_cells(image.width(), image.height())
    readings = {}
    for key, cell in zip(keys, cells):
        rgb = average_color(image, cell)
        value, ref, dist, other = match_scale(key, rgb)
        readings[key] = Reading(key, rgb, value, ref, dist <= UNSURE_DISTANCE and other - dist >= MIN_GAP)
    return readings


def lighting_status(image):
    """(ok, správa): kontrola, či je pri rámiku dosť svetla, nie je odlesk a ani tieň."""
    frame, _ = guide_cells(image.width(), image.height())
    band = frame.adjusted(0, -frame.height(), 0, frame.height()).intersected(image.rect())
    small = image.copy(band).scaled(16, 6, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)

    def lum(x, y):
        c = small.pixelColor(x, y)
        return 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()

    left = sum(lum(x, y) for x in range(8) for y in range(6)) / 48
    right = sum(lum(x, y) for x in range(8, 16) for y in range(6)) / 48
    if (left + right) / 2 < DARK_LEVEL:
        return False, "Je tmavo – daj test na viac svetla."
    if (left + right) / 2 > BRIGHT_LEVEL:
        return False, "Je príliš jasno alebo sa v teste odráža svetlo – natoč test inak."
    if min(left, right) < UNEVEN_RATIO * max(left, right):
        return False, "Svetlo je nerovnomerné (tieň) – posuň test alebo svetlo."
    return True, "Osvetlenie je v poriadku."


def draw_guide(image, ok, keys, texts=None):
    """Nakreslí rámik s políčkami a názvami parametrov (zelený = svetlo v poriadku, oranžový = problém)."""
    out = image.copy()
    frame, cells = guide_cells(out.width(), out.height())
    color = QColor("#43a047" if ok else "#ff9800")
    painter = QPainter(out)
    font = QFont()
    font.setPixelSize(max(10, cells[0].height() // 4))
    font.setBold(True)
    painter.setFont(font)
    fh = font.pixelSize() + 6

    def label(rect, text):
        painter.fillRect(rect, QColor(0, 0, 0, 160))
        painter.setPen(QColor("white"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    painter.setPen(QPen(color, 3))
    painter.drawRect(frame)
    for i, (key, cell) in enumerate(zip(keys, cells)):
        painter.setPen(QPen(color, 2))
        painter.drawRect(center_of(cell))
        label(QRect(cell.x(), cell.y() - fh - 2, cell.width(), fh), NAMES[key])
        if texts:
            label(QRect(cell.x(), cell.bottom() + 3, cell.width(), fh), texts[i])
    painter.end()
    return out


# ================= UI =================
def spin(maximum):
    sb = QDoubleSpinBox()
    sb.setRange(0.0, maximum)
    sb.setDecimals(2)
    sb.setSingleStep(0.1)
    sb.setFixedWidth(120)
    return sb


def swatch(rgb):
    label = QLabel()
    label.setFixedSize(50, 24)
    label.setStyleSheet(f"background-color: rgb{rgb}; border: 1px solid #888;")
    return label


def make_page(title):
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 18, 24, 18)
    layout.setSpacing(10)
    label = QLabel(title)
    label.setObjectName("title")
    layout.addWidget(label)
    return page, layout


def primary(button):
    """Hlavné tlačidlo stránky (farebný prechod podľa témy)."""
    button.setObjectName("primary")
    button.setMinimumHeight(40)
    return button


class ScanResultDialog(QDialog):
    """Ukáže, ako appka vyhodnotila test, a nechá používateľa hodnoty opraviť."""

    def __init__(self, parent, image, readings, keys, light, note):
        super().__init__(parent)
        self.setWindowTitle("Výsledok skenovania")
        layout = QVBoxLayout(self)

        shown = draw_guide(image.scaledToWidth(560, Qt.TransformationMode.SmoothTransformation), light[0], keys,
                           [f"{readings[k].value:g}" for k in keys])
        pic = QLabel()
        pic.setPixmap(QPixmap.fromImage(shown))
        pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(pic)

        for text, color in ((light[1], "#43a047" if light[0] else "#ff9800"), (note, None),
                            ("Hodnoty sú odhad z farieb. Skontroluj ich podľa farebnej škály na obale "
                             "a podľa potreby uprav.", None)):
            if text:
                info = QLabel(text)
                info.setWordWrap(True)
                info.setStyleSheet(f"color: {color};" if color else "")
                layout.addWidget(info)

        grid = QGridLayout()
        for col, head in enumerate(("Parameter", "Farba z fotky", "Najbližšia v škále", "Hodnota")):
            grid.addWidget(QLabel(f"<b>{head}</b>"), 0, col)
        self.spins = {}
        for row, p in enumerate(PARAMS, start=1):
            r = readings[p.key]
            self.spins[p.key] = spin(p.top)
            self.spins[p.key].setValue(r.value)
            grid.addWidget(QLabel(p.title), row, 0)
            grid.addWidget(swatch(r.rgb), row, 1)
            grid.addWidget(swatch(r.ref), row, 2)
            grid.addWidget(self.spins[p.key], row, 3)
            if not r.sure:
                grid.addWidget(QLabel("⚠ nejasné – skontroluj"), row, 4)
        layout.addLayout(grid)

        buttons = QDialogButtonBox()
        buttons.addButton("Použiť hodnoty", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Zrušiť", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return {key: sb.value() for key, sb in self.spins.items()}


def nice_ticks(low, high, count=6):
    """Okrúhle hodnoty na osi (1, 2, 5 alebo 10 × mocnina desiatky) v rozsahu low až high."""
    raw = (high - low) / count
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 5, 10) if m * magnitude >= raw)
    first = math.ceil(low / step) * step
    return [round(first + i * step, 10) for i in range(int((high - first) / step + 1e-9) + 1)]


def confirm_out_of_range(parent, findings):
    """Ak je niektorá hodnota „príliš nízka / vysoká“, opýta sa, či ju uložiť aj tak. True = pokračovať."""
    bad = [f for f in findings if f.level == "bad"]
    if not bad:
        return True
    text = "\n".join(f"• {f.text}" for f in bad)
    answer = QMessageBox.warning(
        parent, "Hodnota mimo rozsahu", f"{text}\n\nUložiť meranie aj tak?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
    return answer == QMessageBox.StandardButton.Yes


class MeasurementForm(QWidget):
    """Formulár merania (dátum a čas, hodnoty, poznámka) pre nové meranie aj pre úpravu."""

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        self.date = QDateTimeEdit(QDateTime.currentDateTime())
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("dd.MM.yyyy HH:mm")
        form.addRow("Dátum a čas:", self.date)
        self.inputs = {p.key: spin(p.top) for p in PARAMS}
        for p in PARAMS:
            form.addRow(f"{p.title}:", self.inputs[p.key])
        layout.addLayout(form)
        self.note = QTextEdit()
        self.note.setPlaceholderText("Poznámka (voliteľné)")
        layout.addWidget(self.note)

    def values(self):
        return {key: sb.value() for key, sb in self.inputs.items()}

    def date_text(self):
        return self.date.dateTime().toString(QT_DATE_FMT)

    def set_measurement(self, date_text, values, note):
        when = QDateTime.fromString(date_text, QT_DATE_FMT)
        self.date.setDateTime(when if when.isValid() else QDateTime.currentDateTime())
        for key, sb in self.inputs.items():
            sb.setValue(values.get(key) or 0)
        self.note.setPlainText(note or "")

    def reset(self):
        self.set_measurement("", {}, "")


class EditDialog(QDialog):
    """Úprava uloženého merania. Pri hodnote mimo hraníc sa pred uložením opýta rovnako ako pri novom meraní."""

    def __init__(self, parent, record):
        super().__init__(parent)
        self.setWindowTitle("Upraviť meranie")
        self.setMinimumWidth(420)
        _, date, *values, note = record
        layout = QVBoxLayout(self)
        self.form = MeasurementForm()
        self.form.set_measurement(date, dict(zip(KEYS, values)), note)
        layout.addWidget(self.form)
        buttons = QDialogButtonBox()
        buttons.addButton("Uložiť zmeny", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Zrušiť", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        if confirm_out_of_range(self, check(self.form.values(), get_limits())):
            super().accept()


class LineChart(QWidget):
    """Čiarový graf vykreslený cez QPainter (bez ďalších knižníc). Pozadie tvoria pásma podľa hraníc."""
    ZONE_ALPHA = {"ok": 30, "note": 40, "warn": 40, "bad": 38}
    MAX_DOTS = 150  # pri viac bodoch (senzory) sa kreslí len čiara, bubliny s hodnotou fungujú ďalej

    def __init__(self):
        super().__init__()
        self.setMinimumSize(480, 260)
        self.setMouseTracking(True)
        self.points, self.limits, self.unit, self.dots = [], None, "", True
        self.theme = THEMES[DEFAULT_THEME][1]
        self.hits = []  # (poloha bodu, text do bubliny)

    def set_data(self, points, limits, unit="", dots=True):
        self.points, self.limits, self.unit, self.dots = points, limits, unit, dots
        self.update()

    def zone_color(self, kind):
        color = QColor(self.theme[kind])
        color.setAlpha(self.ZONE_ALPHA[kind])
        return color

    def y_range(self):
        values = [v for _, v in self.points]
        low, high = min(values), max(values)
        pad = (high - low) * 0.15 or max(abs(high) * 0.1, 1)
        return (0 if low >= 0 and low - pad < 0 else low - pad), high + pad  # hodnoty nikdy nie sú záporné

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        painter.setPen(QPen(QColor(t["border"]), 1))
        painter.setBrush(QColor(t["card"]))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        text, grid = QColor(t["muted"]), QColor(t["border"])
        self.hits = []
        painter.setPen(text)
        if not self.points:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Pre toto obdobie nie sú žiadne merania.")
            return
        area = QRectF(64, 20, self.width() - 88, self.height() - 60)
        y0, y1 = self.y_range()
        t0, t1 = self.points[0][0], self.points[-1][0]
        span = (t1 - t0).total_seconds()

        def px(t):
            return area.center().x() if span == 0 else area.left() + (t - t0).total_seconds() / span * area.width()

        def py(v):
            return area.bottom() - (v - y0) / (y1 - y0) * area.height()

        lim = self.limits
        for a, b, kind in ((-math.inf, lim.lo, "bad"), (lim.lo, lim.note, "ok"), (lim.note, lim.warn, "note"),
                           (lim.warn, lim.hi, "warn"), (lim.hi, math.inf, "bad")):
            a, b = max(a, y0), min(b, y1)
            if a < b:
                painter.fillRect(QRectF(area.left(), py(b), area.width(), py(a) - py(b)), self.zone_color(kind))

        align = Qt.AlignmentFlag
        for v in nice_ticks(y0, y1):  # vodorovné čiary s okrúhlymi hodnotami
            painter.setPen(grid)
            painter.drawLine(QPointF(area.left(), py(v)), QPointF(area.right(), py(v)))
            painter.setPen(text)
            painter.drawText(QRectF(0, py(v) - 10, area.left() - 6, 20), align.AlignRight | align.AlignVCenter, f"{v:.3g}")
        day_format = "%d.%m." if span >= 5 * 86400 else "%d.%m. %H:%M"
        for i in range(1 if span == 0 else 6):  # popisky času
            tick = t0 + (t1 - t0) * i / 5
            painter.drawText(QRectF(px(tick) - 45, area.bottom() + 6, 90, 20), align.AlignCenter, tick.strftime(day_format))

        points = [QPointF(px(when), py(v)) for when, v in self.points]
        if len(points) > 1:  # plocha pod čiarou s prechodom farby témy do priehľadna
            fill = QPainterPath(QPointF(points[0].x(), area.bottom()))
            for pt in points:
                fill.lineTo(pt)
            fill.lineTo(QPointF(points[-1].x(), area.bottom()))
            shade = QLinearGradient(0, area.top(), 0, area.bottom())
            top_color, bottom_color = QColor(t["accent"]), QColor(t["accent"])
            top_color.setAlpha(90)
            bottom_color.setAlpha(0)
            shade.setColorAt(0, top_color)
            shade.setColorAt(1, bottom_color)
            painter.fillPath(fill, shade)
            line = QLinearGradient(area.left(), 0, area.right(), 0)
            line.setColorAt(0, QColor(t["accent2"]))
            line.setColorAt(1, QColor(t["accent"]))
            pen = QPen(line, 2.5)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            for a, b in zip(points, points[1:]):
                painter.drawLine(a, b)
        dots = self.dots and len(points) <= self.MAX_DOTS
        painter.setPen(QPen(QColor(t["card"]), 2))
        for pt, (when, v) in zip(points, self.points):
            if dots:
                painter.setBrush(QColor(t[level(v, lim)]))
                painter.drawEllipse(pt, 5, 5)
            self.hits.append((pt, f"{when:%d.%m.%Y %H:%M} – {v:g} {self.unit}".strip()))

    def mouseMoveEvent(self, event):
        pos = event.position()
        near = min(self.hits, key=lambda hit: (hit[0] - pos).manhattanLength(), default=None)
        if near and (near[0] - pos).manhattanLength() < 16:
            QToolTip.showText(event.globalPosition().toPoint(), near[1], self)
        else:
            QToolTip.hideText()


def plain(text):
    """Text na hľadanie: malé písmená bez diakritiky („Neónka“ -> „neonka“)."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c)).lower()


class SpeciesFilter(QSortFilterProxyModel):
    """Druhy zo zoznamu, ktorých názov (slovenský alebo latinský) obsahuje hľadaný text."""

    def __init__(self, source):
        super().__init__()
        self.setSourceModel(source)
        self.text = ""

    def set_text(self, text):
        self.text = plain(text.strip())
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        return self.text in plain(self.sourceModel().index(row, 0, parent).data() or "")


class AddSpeciesDialog(QDialog):
    """Výber druhu z katalógu a počet kusov. Klik do poľa ukáže celý zoznam, písanie ho zúži na druhy, ktorých
    názov obsahuje napísaný text (aj bez diakritiky, aj latinský názov, napr. „hygrophila“).
    plants=True ponúka len rastliny, inak všetko okrem rastlín."""

    def __init__(self, parent, species, aquariums=(), current_id=None, plants=False):
        super().__init__(parent)
        self.setWindowTitle("Pridať rastlinu" if plants else "Pridať druh")
        self.setMinimumWidth(520)
        form = QFormLayout(self)
        self.combo = QComboBox()
        self.combo.setEditable(True)
        self.combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo.setMaxVisibleItems(12)
        for sp in sorted((s for s in species.values() if is_plant(s) == plants), key=lambda s: s.name.lower()):
            self.combo.addItem(f"{sp.name} ({sp.latin})" if sp.latin else sp.name, sp.id)
        self.combo.setCurrentIndex(-1)
        self.combo.lineEdit().setPlaceholderText("Klikni pre zoznam alebo píš časť názvu")
        self.found = SpeciesFilter(self.combo.model())  # zoznam pod poľom pri písaní
        completer = QCompleter(self.found, self)
        completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setMaxVisibleItems(12)
        completer.popup().setObjectName("species_list")  # zoznam je samostatné okno: tému mu treba dať zvlášť
        if parent is not None:
            completer.popup().setStyleSheet(parent.window().styleSheet())
        self.combo.setCompleter(completer)
        self.combo.lineEdit().textEdited.connect(self.search)
        self.combo.lineEdit().installEventFilter(self)  # klik do poľa ukáže zoznam
        self.count = QSpinBox()
        self.count.setRange(1, 9999)
        form.addRow("Druh:", self.combo)
        form.addRow("Počet (kusy/trsy):" if plants else "Počet kusov:", self.count)
        self.aq_label, self.aq_combo = aquarium_picker(aquariums, current_id)
        form.addRow(self.aq_label, self.aq_combo)
        form.setRowVisible(self.aq_combo, len(aquariums) > 1)  # pri jednom akváriu sa výber neukáže
        buttons = QDialogButtonBox()
        buttons.addButton("Pridať", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Zrušiť", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def aquarium_id(self):
        return self.aq_combo.currentData()

    def search(self, text):
        """Zúži zoznam pod poľom na druhy s napísaným textom; bez textu ukáže všetky."""
        self.found.set_text(text)
        if self.found.rowCount():
            self.combo.completer().complete()
        else:
            self.combo.completer().popup().hide()

    def eventFilter(self, obj, event):
        if obj is self.combo.lineEdit() and event.type() == QEvent.Type.MouseButtonPress:
            text = self.combo.currentText()
            self.search("" if self.combo.findText(text) >= 0 else text)  # vybraný druh -> celý zoznam
        return super().eventFilter(obj, event)

    def matches(self):
        """Riadky zoznamu, ktoré sedia na text v poli (celý názov alebo jeho časť)."""
        text = self.combo.currentText()
        index = self.combo.findText(text)
        if index >= 0:
            return [index]
        text = plain(text.strip())
        return [r for r in range(self.combo.count()) if text and text in plain(self.combo.itemText(r))]

    def chosen(self):
        """(id druhu, počet) alebo None, ak text v poli nesedí práve na jeden druh zo zoznamu."""
        rows = self.matches()
        return (self.combo.itemData(rows[0]), self.count.value()) if len(rows) == 1 else None

    def accept(self):
        if self.chosen() is None:
            text, n = self.combo.currentText().strip(), len(self.matches())
            QMessageBox.warning(self, "Druh", f"Na „{text}“ sedí viac druhov ({n}), vyber jeden zo zoznamu." if n > 1
                                else f"Druh „{text}“ v zozname nie je." if text
                                else "Vyber druh zo zoznamu: klikni do poľa alebo napíš časť názvu.")
            return
        super().accept()


def aquarium_title(aquarium):
    return f"{aquarium.name} ({vol_text(aquarium.liters)})" if aquarium.liters else aquarium.name


def aquarium_picker(aquariums, current_id):
    """Výber akvária pre dialóg: (popisok, zoznam). Pri jednom akváriu (alebo bez zoznamu) sa nezobrazuje."""
    label, combo = QLabel("Akvárium:"), QComboBox()
    for a in aquariums:
        combo.addItem(aquarium_title(a), a.id)
    combo.setCurrentIndex(max(0, combo.findData(current_id)))
    return label, combo


def optional_spin(top, decimals=2, step=0.1):
    """Číselné pole, v ktorom minimum znamená „neuvedené“ (hodnota sa potom nekontroluje)."""
    sb = spin(top)
    sb.setDecimals(decimals)
    sb.setSingleStep(step)
    sb.setRange(-1.0, top)
    sb.setSpecialValueText("neuvedené")
    sb.setValue(-1.0)
    return sb


def optional_combo(words):
    """Výber z {hodnota: slovo}; prvá položka „neuvedené“ má hodnotu None."""
    combo = QComboBox()
    combo.addItem("neuvedené", None)
    for value, word in words.items():
        combo.addItem(word, value)
    return combo


class CustomSpeciesDialog(QDialog):
    """Vlastný druh, ktorý nie je v katalógu: skupina, názov a rozpätia parametrov (teplota a objem v zvolených
    jednotkách). Rastlina má namiesto veľkosti a objemu akvária nároky na svetlo a CO₂ a rýchlosť rastu."""

    def __init__(self, parent, aquariums=(), current_id=None):
        super().__init__(parent)
        self.FIELDS = (("temp", f"Teplota ({temp_unit()})", shown("temp", 45)), ("ph", "pH", 14),
                       ("gh", "GH (°dGH)", 60), ("kh", "KH (°dKH)", 60))
        self.setWindowTitle("Vlastný druh")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        self.form = form = QFormLayout()
        self.group = QComboBox()
        for text, grp in (("🐟 ryba", "ryba"), ("🦐 krevetka", "krevetka"), ("🌿 rastlina", "rastlina")):
            self.group.addItem(text, grp)
        self.name, self.latin = QLineEdit(), QLineEdit()
        self.count = QSpinBox()
        self.count.setRange(1, 9999)
        self.count_label = QLabel("Počet kusov:")
        form.addRow("Skupina:", self.group)
        form.addRow("Názov druhu:", self.name)
        form.addRow("Latinský názov:", self.latin)
        form.addRow(self.count_label, self.count)
        self.aq_label, self.aq_combo = aquarium_picker(aquariums, current_id)
        form.addRow(self.aq_label, self.aq_combo)
        form.setRowVisible(self.aq_combo, len(aquariums) > 1)
        self.ranges = {}
        for key, label, top in self.FIELDS:
            row = QHBoxLayout()
            self.ranges[key] = (optional_spin(top), optional_spin(top))
            for text, box in zip(("od", "do"), self.ranges[key]):
                row.addWidget(QLabel(text))
                row.addWidget(box)
            row.addStretch()
            form.addRow(f"{label}:", row)
        self.size = optional_spin(100, 1, 1)
        self.min_liters = optional_spin(1500, 1, 1) if gallons() else optional_spin(5000, 0, 10)
        form.addRow("Dospelá veľkosť (cm):", self.size)
        form.addRow(f"Akvárium aspoň ({vol_unit()}):", self.min_liters)
        self.plant_light, self.plant_co2, self.growth = (optional_combo(DEMAND_WORDS), optional_combo(DEMAND_WORDS),
                                                         optional_combo(GROWTH_WORDS))
        form.addRow("Nároky na svetlo:", self.plant_light)
        form.addRow("Nároky na CO₂:", self.plant_co2)
        form.addRow("Rast:", self.growth)
        self.group.currentIndexChanged.connect(self.update_group)
        self.update_group()
        layout.addLayout(form)
        layout.addWidget(QLabel("Parameter, ktorý nepoznáš, nechaj „neuvedené“ – nebude sa kontrolovať."))
        buttons = QDialogButtonBox()
        buttons.addButton("Pridať druh", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Zrušiť", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        problem = "" if self.name.text().strip() else "Zadaj názov druhu."
        for key, label, _ in self.FIELDS:
            lo, hi = (box.value() for box in self.ranges[key])
            if (lo < 0) != (hi < 0):
                problem = f"{label}: zadaj „od“ aj „do“, alebo nechaj obe neuvedené."
            elif lo > hi:
                problem = f"{label}: „od“ musí byť menšie alebo rovnaké ako „do“."
        if problem:
            QMessageBox.warning(self, "Vlastný druh", problem)
            return
        super().accept()

    def plant_chosen(self):
        return self.group.currentData() == "rastlina"

    def update_group(self):
        """Rastline sa ukážu nároky na svetlo, CO₂ a rast, ostatným druhom veľkosť a objem akvária."""
        plant = self.plant_chosen()
        for box in (self.plant_light, self.plant_co2, self.growth):
            self.form.setRowVisible(box, plant)
        for box in (self.size, self.min_liters):
            self.form.setRowVisible(box, not plant)
        self.count_label.setText("Počet (kusy/trsy):" if plant else "Počet kusov:")
        self.adjustSize()

    def aquarium_id(self):
        return self.aq_combo.currentData()

    def species_row(self):
        """Riadok pre tabuľku species (skryté polia sa neukladajú)."""
        def pair(key):
            lo, hi = (box.value() for box in self.ranges[key])
            return (stored(key, lo), stored(key, hi)) if lo >= 0 else (None, None)
        plant = self.plant_chosen()
        size = self.size.value() if self.size.value() >= 0 and not plant else None
        liters = round(vol_in(self.min_liters.value()), 1) if self.min_liters.value() >= 0 and not plant else None
        needs = (tuple(box.currentData() for box in (self.plant_light, self.plant_co2, self.growth))
                 if plant else (None, None, None))
        return (f"vlastny-{uuid.uuid4().hex[:8]}", self.name.text().strip(), self.latin.text().strip(),
                self.group.currentData(), *pair("temp"), *pair("ph"), *pair("gh"), *pair("kh"), None, None,
                size, liters, "Vlastný druh.", "vlastné údaje", 1, *needs, "", "")


class AquariumDialog(QDialog):
    """Názov a objem akvária (objem sa používa pri vyhodnotení obsádky)."""

    def __init__(self, parent, aquarium=None):
        super().__init__(parent)
        self.setWindowTitle("Akvárium")
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        self.name = QLineEdit(aquarium.name if aquarium else "")
        self.liters = optional_spin(1500, 1, 1) if gallons() else optional_spin(5000, 0, 10)
        self.original = aquarium.liters if aquarium else None
        if self.original:
            self.liters.setValue(vol(self.original))
        self.shown_original = self.liters.value()  # ak sa objem nezmení, uloží sa presne pôvodný (bez zaokrúhlenia)
        form.addRow("Názov:", self.name)
        form.addRow("Objem (galóny):" if gallons() else "Objem (litre):", self.liters)
        self.light = optional_combo(LIGHT_WORDS)
        self.co2 = optional_combo({0: "bez CO₂", 1: "s CO₂"})
        if aquarium:
            self.light.setCurrentIndex(max(0, self.light.findData(aquarium.light)))
            self.co2.setCurrentIndex(max(0, self.co2.findData(aquarium.co2)))
        form.addRow("Svetlo:", self.light)
        form.addRow("CO₂:", self.co2)
        buttons = QDialogButtonBox()
        buttons.addButton("Uložiť", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Zrušiť", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def accept(self):
        if not self.name.text().strip():
            QMessageBox.warning(self, "Akvárium", "Zadaj názov akvária.")
            return
        super().accept()

    def values(self):
        """(názov, objem v litroch alebo None, svetlo alebo None, CO₂ alebo None)"""
        name, extra = self.name.text().strip(), (self.light.currentData(), self.co2.currentData())
        value = self.liters.value()
        if value <= 0:
            return (name, None, *extra)
        if self.original and value == self.shown_original:
            return (name, self.original, *extra)
        return (name, round(vol_in(value), 1), *extra)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"AquaControl {APP_VERSION}")
        self.setMinimumSize(1000, 660)
        self.camera = self.last_frame = None
        self.last_frame_time = 0.0
        self.aquarium_id = None  # vybrané akvárium; pri jednom akváriu sa výbery vôbec nezobrazujú
        self.aq_selectors = []   # všetky výbery akvária v aplikácii (menu, zadanie merania, grafy); držia sa spolu
        self.deleted = []  # vymazané merania, ktoré sa dajú vrátiť (posledné je na konci)
        init_db()
        load_units()
        self.theme_key = get_setting("theme", DEFAULT_THEME)
        if self.theme_key not in THEMES:
            self.theme_key = DEFAULT_THEME
        self.theme = THEMES[self.theme_key][1]
        self.bridge = ServerBridge()
        self.bridge.received.connect(self.on_sensor_data)
        self.server = SensorServer(self.bridge)
        self.server_error, self.last_received = "", ""

        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(220)
        menu = QVBoxLayout(sidebar)
        menu.setContentsMargins(12, 16, 12, 16)
        menu.setSpacing(4)
        logo = QLabel("🐠 AquaControl")
        logo.setObjectName("logo")
        menu.addWidget(logo)
        self.aq_label, self.aq_combo = self.aquarium_selector()
        self.aq_label.setObjectName("muted")
        menu.addWidget(self.aq_label)
        menu.addWidget(self.aq_combo)
        menu.addSpacing(8)
        self.pages = QStackedWidget()

        builders = (self.home_page, self.manual_page, self.scan_page, self.history_page, self.charts_page,
                    self.fish_page, self.settings_page)
        self.nav_buttons = []
        for i, (text, icon, build) in enumerate(zip(NAV, NAV_ICONS, builders)):
            btn = QPushButton(f"{icon}   {text}")
            btn.setObjectName("nav")
            btn.setCheckable(True)
            btn.setMinimumHeight(42)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, i=i: self.go(i))
            menu.addWidget(btn)
            self.nav_buttons.append(btn)
            self.pages.addWidget(build())

        menu.addStretch()
        self.sensor_badge = QLabel()  # stav ESP32 servera dole v menu
        self.sensor_badge.setObjectName("muted")
        self.sensor_badge.setWordWrap(True)
        menu.addWidget(self.sensor_badge)
        main_layout.addWidget(sidebar)
        main_layout.addWidget(self.pages, 1)
        self.refresh_aquariums()
        self.apply_theme()
        self.apply_units()
        self.restart_server(quiet=True)
        self.clock = QTimer(self)  # každú minútu obnoví „pred x min“ a stav online / offline
        self.clock.timeout.connect(self.tick)
        self.clock.start(60_000)
        self.go(PAGE_HOME)

    def aquarium_selector(self):
        """Výber akvária (popisok + zoznam). Všetky výbery sú prepojené: zmena v jednom sa prejaví vo všetkých."""
        label, combo = QLabel("Akvárium:"), QComboBox()
        combo.currentIndexChanged.connect(lambda i, c=combo: self.set_aquarium(c.itemData(i)))
        self.aq_selectors.append((label, combo))
        return label, combo

    def picker_row(self):
        """Riadok s výberom akvária pre stránku (zobrazí sa až od druhého akvária)."""
        row = QHBoxLayout()
        label, combo = self.aquarium_selector()
        row.addWidget(label)
        row.addWidget(combo)
        row.addStretch()
        return row

    def refresh_aquariums(self):
        """Načíta zoznam akvárií do všetkých výberov; zobrazia sa, až keď je akvárií viac ako jedno."""
        aquariums = get_aquariums()
        ids = [a.id for a in aquariums]
        if self.aquarium_id not in ids:
            saved = get_setting("last_aquarium")
            self.aquarium_id = int(saved) if saved.isdigit() and int(saved) in ids else ids[0]
        for label, combo in self.aq_selectors:
            combo.blockSignals(True)
            combo.clear()
            for a in aquariums:
                combo.addItem(aquarium_title(a), a.id)
            combo.setCurrentIndex(ids.index(self.aquarium_id))
            combo.blockSignals(False)
            label.setVisible(len(aquariums) > 1)
            combo.setVisible(len(aquariums) > 1)

    def set_aquarium(self, aquarium_id):
        """Prepne vybrané akvárium vo všetkých výberoch a obnoví aktuálnu stránku."""
        if aquarium_id is None or aquarium_id == self.aquarium_id:
            return
        self.aquarium_id = aquarium_id
        set_setting("last_aquarium", str(aquarium_id))
        for _, combo in self.aq_selectors:
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(aquarium_id))
            combo.blockSignals(False)
        self.refresh_page(self.pages.currentIndex())

    def refresh_page(self, index):
        """Obnoví údaje stránky po zmene akvária. Akvárium bez údajov ukáže prázdnu stránku (bez okna s upozornením),
        aby na obrazovke nezostali údaje z predošlého akvária."""
        if index == PAGE_HOME:
            self.refresh_home()
        elif index == PAGE_HISTORY:
            self.load_history()
            self.btn_undo.setEnabled(self.has_deleted())
        elif index == PAGE_CHARTS:
            self.refresh_chart()
        elif index == PAGE_FISH:
            self.load_fish()

    def current_aquarium(self):
        return next(a for a in get_aquariums() if a.id == self.aquarium_id)

    def has_deleted(self):
        """Je v tomto akváriu vymazané meranie, ktoré sa dá vrátiť?"""
        return any(aquarium_id == self.aquarium_id for _, aquarium_id in self.deleted)

    def go(self, index):
        if index != PAGE_SCAN:
            self.stop_camera()
        if index == PAGE_HOME:
            self.refresh_home()
        elif index in (PAGE_HISTORY, PAGE_CHARTS):
            has_data = has_measurements(self.aquarium_id) or (index == PAGE_CHARTS and has_sensor_data(self.aquarium_id))
            if not has_data and not (index == PAGE_HISTORY and self.has_deleted()):
                QMessageBox.information(self, NAV[index], "Zatiaľ nie sú žiadne merania.")  # po vymazaní ide vrátiť späť
                self.mark_nav(self.pages.currentIndex())
                return
            if index == PAGE_HISTORY:
                self.load_history()
                self.btn_undo.setEnabled(self.has_deleted())
            else:
                self.refresh_chart()
        elif index == PAGE_FISH:
            self.load_fish()
        elif index == PAGE_SETTINGS:
            self.load_settings_form()
        self.pages.setCurrentIndex(index)
        self.mark_nav(index)

    def mark_nav(self, index):
        for i, btn in enumerate(self.nav_buttons):
            btn.setChecked(i == index)

    def closeEvent(self, event):
        self.stop_camera()
        self.server.stop()
        super().closeEvent(event)

    # ----- Senzory ESP32 (server) -----
    def restart_server(self, quiet=False):
        """Zapne alebo vypne server podľa nastavení. quiet = pri spustení appky bez okna s chybou."""
        self.server.stop()
        self.server_error = ""
        if sensor_setting("server_on") == "1":
            port = int(sensor_setting("server_port"))
            try:
                self.server.start(port, get_setting("server_token"))
            except OSError as exc:
                self.server_error = f"Server sa nepodarilo spustiť na porte {port}: {exc.strerror or exc}"
                write_log(self.server_error)
                if not quiet:
                    QMessageBox.warning(self, "ESP32 server", self.server_error + "\nSkús iný port.")
        self.update_server_status()

    def server_url(self):
        return f"http://{local_ip()}:{sensor_setting('server_port')}/ingest"

    def update_server_status(self):
        if self.server.running:
            badge = f"<span style='color:{self.theme['ok']}'>●</span> ESP32 server beží<br><small>{self.server_url()}</small>"
            status = f"<span style='color:{self.theme['ok']}'>● Beží</span> – adresa pre ESP32: <b>{self.server_url()}</b>"
            if self.server.discovery.running:
                status += "<br>ESP32 s firmvérom 2.0 nájde appku v sieti sám – adresu stačí nechať prázdnu."
            elif self.server.discovery_error:
                status += (f"<br><span style='color:{self.theme['warn']}'>Hľadanie v sieti nebeží: "
                           f"{self.server.discovery_error} – zadaj adresu do ESP32 ručne.</span>")
        elif self.server_error:
            badge = f"<span style='color:{self.theme['bad']}'>●</span> ESP32 server: chyba"
            status = f"<span style='color:{self.theme['bad']}'>● {self.server_error}</span>"
        else:
            badge = "○ ESP32 server vypnutý"
            status = "○ Vypnutý – zaškrtni „Prijímať dáta z ESP32“ a ulož."
        if self.last_received:
            status += f"<br>Posledné dáta: {self.last_received}"
        self.sensor_badge.setText(badge)
        if hasattr(self, "server_status"):
            self.server_status.setText(status)

    def on_sensor_data(self, text):
        """Prišli dáta z ESP32 (volá sa v hlavnom vlákne cez signál)."""
        self.last_received = f"{datetime.now():%H:%M:%S} ({text})"
        self.update_server_status()
        self.tick()

    def tick(self):
        """Obnoví stránky so živými údajmi zo senzorov."""
        index = self.pages.currentIndex()
        if index == PAGE_HOME:
            self.refresh_home()
        elif index == PAGE_CHARTS and (self.chart_param.currentData() or ("",))[0] == "sensor":
            self.refresh_chart()

    # ----- Domov -----
    def home_page(self):
        page, layout = make_page("Stav akvária")
        self.home_label = QLabel()
        self.home_label.setWordWrap(True)
        self.home_label.setTextFormat(Qt.TextFormat.RichText)
        self.home_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.home_label.setStyleSheet("font-size: 15px;")
        scroll = QScrollArea()  # pri viacerých akváriách sa dá posúvať
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.home_label)
        layout.addWidget(scroll, 1)
        return page

    def refresh_home(self):
        aquariums, cfg = get_aquariums(), get_stock_config()
        aquariums.sort(key=lambda a: a.id != self.aquarium_id)  # vybrané akvárium hore, ostatné pod ním v pôvodnom poradí
        spacer = "<p style='font-size:6px'>&nbsp;</p>"
        self.home_label.setText(spacer.join(self.home_section(a, cfg) for a in aquariums))

    def tile(self, name, value, unit, color, sub=""):
        """Jedna dlaždica s hodnotou na domovskej stránke (HTML bunka tabuľky)."""
        t = self.theme
        return (f"<td bgcolor='{t['field']}' align='center' width='118'>"
                f"<span style='color:{t['muted']}; font-size:12px; font-weight:600'>{name}</span><br>"
                f"<span style='color:{color}; font-size:26px; font-weight:800'>{value}</span>"
                f"<span style='color:{t['muted']}; font-size:12px'> {unit}</span>"
                f"<br><span style='color:{t['muted']}; font-size:11px'>{sub or '&nbsp;'}</span></td>")

    def tiles_row(self, cells):
        rows = [cells[i:i + 6] for i in range(0, len(cells), 6)]
        return ("<table align='center' cellspacing='8' cellpadding='10'>"
                + "".join(f"<tr>{''.join(r)}</tr>" for r in rows) + "</table>")

    def icon_lines(self, items):
        """Riadky (ikona, farba, text): ikona má vlastný stĺpec rovnakej šírky, takže text je vždy zarovnaný,
        aj keď sú znaky ✔ ⚠ ℹ 🐟 📏 v písme rôzne široké."""
        rows = "".join(f"<tr><td width='28' align='center' style='color:{color}'>{icon}</td>"
                       f"<td style='color:{color}'>{text}</td></tr>" for icon, color, text in items)
        return f"<table cellspacing='0' cellpadding='2' style='margin-top:10px'>{rows}</table>"

    def home_section(self, aquarium, cfg):
        """Karta jedného akvária: dlaždice so senzormi a posledným testom, upozornenia, ryby, rastliny a obsádka."""
        t, limits = self.theme, get_limits()
        size = f" · {vol_text(aquarium.liters)}" if aquarium.liters else ""
        html = [f"<table width='100%' bgcolor='{t['card']}' cellpadding='16'><tr><td>",
                f"<span style='font-size:20px; font-weight:800'>{aquarium.name}</span>"
                f"<span style='color:{t['muted']}'>{size}</span>"]

        sensors = latest_sensors(aquarium.id)
        if sensors:  # živé hodnoty z ESP32
            cells = []
            for p in ALL_PARAMS:
                if p.key in sensors:
                    value, when = sensors[p.key]
                    online = is_online(when)
                    color = t[level(value, limits[p.key])] if online else t["muted"]
                    sub = f"📡 {ago_text(when)}" if online else f"⚠ offline · {ago_text(when)}"
                    text = f"{shown(p.key, value):.1f}" if p.key == "temp" else f"{value:g}"
                    cells.append(self.tile(p.name, text, unit_of(p), color, sub))
            html.append(f"<p style='color:{t['muted']}; margin-top:12px'>📡 Senzory ESP32</p>" + self.tiles_row(cells))

        latest = latest_water(aquarium.id)
        if latest:
            date, test = latest
            ago = days_ago(date)
            cells = [self.tile(p.name, fmt(test[p.key]), p.unit,
                               t["muted"] if test[p.key] is None else t[level(test[p.key], limits[p.key])])
                     for p in PARAMS]
            html.append(f"<p style='color:{t['muted']}; margin-top:12px'>🧪 Posledný test: {date}"
                        + (f" ({ago})" if ago else "") + "</p>" + self.tiles_row(cells))
        elif not sensors:
            html.append(f"<p style='color:{t['muted']}'>Zatiaľ nie sú žiadne merania.</p>")

        water = current_water(aquarium.id)
        stock = get_stock(aquarium.id)
        plants = [sp for _, sp, _ in stock if is_plant(sp)]
        lines = []  # (ikona, farba, text)
        if water:
            findings = check(water, limits, ALL_PARAMS)
            if all(f.level == "note" for f in findings):
                lines.append(("✔", t["ok"], "Všetky hodnoty sú v norme"))
            for f in findings:
                lines.append((LEVEL_TEXT[f.level][1], t[f.level], f.text + (f" → {f.hint}" if f.hint else "")))
            hint = no3_plant_hint(plants, water, limits)  # patrí k hodnotám vody, nezapočítava sa do limitu 4 riadkov
            if hint:
                lines.append(("🌿", t["note"], hint))
        if stock:  # druhy a obsádka: najviac 4 riadky, zvyšok je na záložke Ryby a rastliny
            extra = [(icon, lv, text) for lv, text, icon in fish_lines([sp for _, sp, _ in stock], water)]
            extra += [("🌿", lv, text) for lv, text in plant_lines(plants, aquarium) if lv == "warn"]  # súhrn je len na záložke
            extra += [("📏", lv, text) for lv, text in stocking_lines([(sp, n) for _, sp, n in stock], aquarium.liters, cfg)]
            lines += [(icon, t.get(lv, t["muted"]), text) for icon, lv, text in extra[:4]]
            if len(extra) > 4:
                lines.append(("🐟", t["warn"], f"…a ďalšie ({len(extra) - 4}), pozri záložku Ryby a rastliny"))
        if lines:
            html.append(self.icon_lines(lines))
        html.append("</td></tr></table>")
        return "".join(html)

    # ----- Zadať merania -----
    def manual_page(self):
        page, layout = make_page("Manuálne zadanie meraní (Tetra Test 6in1)")
        layout.addLayout(self.picker_row())  # meranie sa uloží do vybraného akvária (predvolene posledné vybrané)
        self.form = MeasurementForm()
        self.input_date, self.inputs, self.input_note = self.form.date, self.form.inputs, self.form.note
        layout.addWidget(self.form)
        btn = primary(QPushButton("💾 Uložiť meranie"))
        btn.clicked.connect(self.save_measurement)
        layout.addWidget(btn)
        return page

    def save_measurement(self):
        values = self.form.values()
        findings = check(values, get_limits())
        if not confirm_out_of_range(self, findings):
            return
        placeholders = ", ".join("?" * (len(PARAMS) + 3))
        db(f"INSERT INTO measurements (aquarium_id, date, {COLS}, note) VALUES ({placeholders})",
           (self.aquarium_id, self.form.date_text(), *(values[k] for k in KEYS), self.form.note.toPlainText()))
        self.form.reset()
        soft = [f"• {f.text}" + (f" → {f.hint}" if f.hint else "") for f in findings if f.level != "bad"]
        where = f" (akvárium {self.current_aquarium().name})" if self.aq_combo.count() > 1 else ""
        QMessageBox.information(self, "Uložené", f"Meranie bolo uložené do databázy{where}."
                                + ("\n\nPozor:\n" + "\n".join(soft) if soft else ""))

    # ----- Skenovať test (kamera alebo fotka) -----
    def scan_page(self):
        page, layout = make_page("Skenovanie testového prúžku")
        hint = QLabel("Polož prúžok na biely podklad do rámika tak, aby každé políčko prúžku sedelo na jednom "
                      "poli (NO₃, NO₂, GH, KH, pH, Cl₂). Pred skenovaním počkaj čas uvedený na obale testu.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.preview = QLabel("Kamera je vypnutá")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setStyleSheet("font-size: 18px; color: gray; border: 1px dashed #888; border-radius: 14px;")
        self.preview.setMinimumSize(480, 300)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        layout.addWidget(self.preview, 1)

        self.light_label = QLabel()
        self.light_label.setStyleSheet("font-size: 15px;")
        layout.addWidget(self.light_label)

        row = QHBoxLayout()
        self.btn_camera = QPushButton("📷 Zapnúť kameru")
        self.btn_camera.clicked.connect(self.toggle_camera)
        self.btn_snap = primary(QPushButton("Nasnímať a vyhodnotiť"))
        self.btn_snap.setEnabled(False)
        self.btn_snap.clicked.connect(self.scan_snapshot)
        btn_import = QPushButton("🖼 Importovať fotku")
        btn_import.clicked.connect(self.import_photo)
        for b in (self.btn_camera, self.btn_snap, btn_import):
            b.setMinimumHeight(40)
            row.addWidget(b)
        layout.addLayout(row)

        self.chk_reverse = QCheckBox("Obrátiť poradie políčok (prúžok je položený opačne)")
        layout.addWidget(self.chk_reverse)
        if not CAMERA_OK:
            self.btn_camera.setEnabled(False)
            self.light_label.setText("Kamera nie je v tejto inštalácii dostupná – použi import fotky.")
        return page

    def strip_keys(self):
        return KEYS[::-1] if self.chk_reverse.isChecked() else list(KEYS)

    def toggle_camera(self):
        if self.camera:
            self.stop_camera()
        else:
            self.start_camera()

    def start_camera(self):
        device = QMediaDevices.defaultVideoInput()
        if device.isNull():
            QMessageBox.warning(self, "Kamera", "Nenašla sa žiadna kamera. Pripoj kameru alebo použi „Importovať fotku“.")
            return
        self.camera = QCamera(device)
        self.session = QMediaCaptureSession()
        self.sink = QVideoSink()
        self.session.setCamera(self.camera)
        self.session.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self.on_frame)
        self.camera.errorOccurred.connect(self.on_camera_error)
        self.camera.start()
        self.btn_camera.setText("⏹ Vypnúť kameru")
        self.preview.setText("Čakám na obraz z kamery…")

    def stop_camera(self):
        if self.camera:
            self.camera.stop()
            self.camera = None
        self.last_frame = None
        if hasattr(self, "btn_camera"):
            self.btn_camera.setText("📷 Zapnúť kameru")
            self.btn_snap.setEnabled(False)
            self.preview.clear()
            self.preview.setText("Kamera je vypnutá")
            self.light_label.clear()

    def on_camera_error(self, error, text):
        self.stop_camera()
        QMessageBox.warning(self, "Kamera", f"Kameru sa nepodarilo použiť: {text}\n"
                            "Skontroluj, či ju nepoužíva iná aplikácia a či je povolená v nastaveniach Windows.")

    def on_frame(self, frame):
        if time.monotonic() - self.last_frame_time < 0.07:  # približne 14 snímok za sekundu stačí
            return
        self.last_frame_time = time.monotonic()
        image = frame.toImage()
        if not image.isNull():
            self.show_frame(image.convertToFormat(QImage.Format.Format_RGB32))

    def show_frame(self, image):
        """Zobrazí snímku s rámikom a skontroluje osvetlenie."""
        self.last_frame = image
        ok, message = lighting_status(image)
        self.light_label.setText(message)
        self.light_label.setStyleSheet(f"font-size: 15px; color: {'#43a047' if ok else '#ff9800'};")
        guide = draw_guide(image.scaledToWidth(640), ok, self.strip_keys())
        self.preview.setPixmap(QPixmap.fromImage(guide).scaled(
            self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation))
        self.btn_snap.setEnabled(True)

    def scan_snapshot(self):
        if self.last_frame is None:
            return
        ok, message = lighting_status(self.last_frame)
        if not ok:
            answer = QMessageBox.question(
                self, "Osvetlenie", f"{message}\n\nVýsledok bude nepresný. Vyhodnotiť aj tak?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.show_scan_result(self.last_frame, "Vyhodnotila sa farba v strede každého políčka rámika.")

    def import_photo(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Vyberte fotku testovacieho prúžku", "", "Obrázky (*.png *.jpg *.jpeg)")
        if not path:
            return
        image = QImage(path)
        if image.isNull():
            QMessageBox.warning(self, "Chyba", "Obrázok sa nepodarilo načítať.")
            return
        self.show_scan_result(image.convertToFormat(QImage.Format.Format_RGB32),
                              "Pri fotke sa vyhodnotil rámik v strede obrázka. Ak políčka nesedia na prúžok, "
                              "hodnoty uprav ručne alebo vyfoť prúžok znova tak, aby bol v strede.")

    def show_scan_result(self, image, note):
        keys = self.strip_keys()
        dialog = ScanResultDialog(self, image, analyze_strip(image, keys), keys, lighting_status(image), note)
        if dialog.exec() == QDialog.DialogCode.Accepted:  # nič sa neukladá, hodnoty sa len predvyplnia
            for key, value in dialog.values().items():
                self.inputs[key].setValue(value)
            self.go(PAGE_MANUAL)
            QMessageBox.information(self, "Hodnoty predvyplnené",
                                    "Hodnoty sú predvyplnené vo formulári. Skontroluj ich a stlač „Uložiť meranie“.")

    # ----- História -----
    def history_page(self):
        page, layout = make_page("História meraní")
        layout.addLayout(self.picker_row())
        headers = ["ID", "Dátum"] + [p.title for p in PARAMS] + ["Poznámka"]
        self.table = QTableWidget(0, len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setColumnHidden(0, True)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.cellDoubleClicked.connect(lambda *_: self.edit_selected_measurement())
        layout.addWidget(self.table)

        row = QHBoxLayout()
        btn_edit = QPushButton("✏ Upraviť vybrané meranie")
        btn = QPushButton("🗑 Vymazať vybrané meranie")
        self.btn_undo = QPushButton("↩ Vrátiť posledné vymazanie")
        btn_edit.clicked.connect(self.edit_selected_measurement)
        btn.clicked.connect(self.delete_selected_measurement)
        self.btn_undo.clicked.connect(self.undo_delete)
        self.btn_undo.setEnabled(False)
        for b in (btn_edit, btn, self.btn_undo):
            b.setMinimumHeight(35)
            row.addWidget(b)
        layout.addLayout(row)
        return page

    def load_history(self):
        rows = db(f"SELECT id, date, {COLS}, note FROM measurements WHERE aquarium_id = ? ORDER BY date DESC, id DESC",
                  (self.aquarium_id,), fetch=True)
        limits = get_limits()
        self.table.setUpdatesEnabled(False)  # bez prekresľovania po každej bunke je plnenie rýchlejšie
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, val in enumerate(row):
                item = QTableWidgetItem("" if val is None else f"{val:g}" if isinstance(val, float) else str(val))
                if 2 <= c < 2 + len(PARAMS) and val is not None:
                    lv = level(val, limits[PARAMS[c - 2].key])
                    if lv != "ok":  # farba bunky podľa stupňa: červená, oranžová, žltá
                        background, foreground = LEVEL_CELL[lv]
                        item.setBackground(QColor(*background))
                        item.setForeground(QColor(*foreground))
                self.table.setItem(r, c, item)
        self.table.setUpdatesEnabled(True)

    def selected_measurement_id(self):
        """ID vybraného merania; ak nie je nič vybrané, upozorní a vráti None."""
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "Chyba", "Najprv vyber meranie v tabuľke.")
            return None
        return int(self.table.item(row, 0).text())

    def select_measurement(self, measurement_id):
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).text() == str(measurement_id):
                self.table.selectRow(row)
                return

    def edit_selected_measurement(self):
        measurement_id = self.selected_measurement_id()
        if measurement_id is None:
            return
        record = db(f"SELECT id, date, {COLS}, note FROM measurements WHERE id = ?", (measurement_id,), fetch=True)[0]
        dialog = EditDialog(self, record)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.form.values()
        db(f"UPDATE measurements SET date = ?, {SET_COLS}, note = ? WHERE id = ?",
           (dialog.form.date_text(), *(values[k] for k in KEYS), dialog.form.note.toPlainText(), measurement_id))
        self.load_history()
        self.select_measurement(measurement_id)

    def delete_selected_measurement(self):
        measurement_id = self.selected_measurement_id()
        if measurement_id is None:
            return
        record = db(f"SELECT id, date, {COLS}, note FROM measurements WHERE id = ?", (measurement_id,), fetch=True)[0]
        answer = QMessageBox.question(
            self, "Potvrdenie vymazania", f"Naozaj chceš vymazať meranie z {record[1]}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self.deleted.append((record, self.aquarium_id))
            db("DELETE FROM measurements WHERE id = ?", (measurement_id,))
            self.load_history()
            self.btn_undo.setEnabled(True)

    def undo_delete(self):
        index = next((i for i in range(len(self.deleted) - 1, -1, -1) if self.deleted[i][1] == self.aquarium_id), None)
        if index is None:
            return
        record, aquarium_id = self.deleted.pop(index)
        placeholders = ", ".join("?" * (len(PARAMS) + 4))
        db(f"INSERT INTO measurements (id, date, {COLS}, note, aquarium_id) VALUES ({placeholders})", (*record, aquarium_id))
        self.load_history()
        self.btn_undo.setEnabled(self.has_deleted())

    # ----- Grafy -----
    def charts_page(self):
        page, layout = make_page("Grafy")
        row = QHBoxLayout()
        label, combo = self.aquarium_selector()
        row.addWidget(label)
        row.addWidget(combo)
        self.chart_param, self.chart_period = QComboBox(), QComboBox()
        for p in PARAMS:
            self.chart_param.addItem(f"🧪 {p.title}", ("test", p.key))
        self.chart_param.insertSeparator(len(PARAMS))
        for p in ALL_PARAMS:  # hodnoty zo senzorov ESP32 (uložené po úsekoch)
            self.chart_param.addItem(f"📡 {p.title} – senzor", ("sensor", p.key))
        for text, days in (("Posledných 24 hodín", 1), ("Posledných 7 dní", 7), ("Posledných 30 dní", 30),
                           ("Posledných 90 dní", 90), ("Celá história", None)):
            self.chart_period.addItem(text, days)
        self.chart_period.setCurrentIndex(4)
        for label, box in (("Parameter:", self.chart_param), ("Obdobie:", self.chart_period)):
            row.addWidget(QLabel(label))
            row.addWidget(box)
            box.currentIndexChanged.connect(self.refresh_chart)
        row.addStretch()
        layout.addLayout(row)
        self.chart = LineChart()
        layout.addWidget(self.chart, 1)
        self.chart_stats = QLabel()
        self.chart_stats.setWordWrap(True)
        layout.addWidget(self.chart_stats)
        legend = QLabel("Pozadie: zelená = v norme, žltá = zvýšené, oranžová = odporúča sa zásah, červená = príliš "
                        "nízke alebo vysoké (podľa hraníc v Nastaveniach). Pohni myšou nad bodom pre jeho hodnotu.")
        legend.setWordWrap(True)
        legend.setObjectName("muted")
        layout.addWidget(legend)
        return page

    def refresh_chart(self):
        if not self.chart_param.currentData():  # oddeľovač v zozname nemá údaje
            return
        (source, key), days = self.chart_param.currentData(), self.chart_period.currentData()
        param = SENSOR_PARAMS[key]
        since = (datetime.now() - timedelta(days=days)).strftime(DATE_FMT) if days else ""
        if source == "sensor":
            self.refresh_sensor_chart(param, since)
            return
        sql, args = f"SELECT date, {key} FROM measurements WHERE {key} IS NOT NULL AND aquarium_id = ?", (self.aquarium_id,)
        if since:
            sql += " AND date >= ?"
            args += (since,)
        points = []
        for date, value in db(sql + " ORDER BY date", args, fetch=True):
            when = parse_date(date)
            if when:  # zlý formát dátumu sa preskočí
                points.append((when, value))
        self.chart.set_data(points, get_limits()[key], param.unit)
        if not points:
            self.chart_stats.clear()
            return
        values, unit = [v for _, v in points], f" {param.unit}" if param.unit else ""
        self.chart_stats.setText(
            f"Meraní: {len(values)}   minimum: {min(values):g}{unit}   maximum: {max(values):g}{unit}   "
            f"priemer: {sum(values) / len(values):.2f}{unit}   posledné: {values[-1]:g}{unit} ({points[-1][0]:%d.%m.%Y})")

    def refresh_sensor_chart(self, param, since):
        """Graf zo senzora: každý úsek je vodorovná čiara (priemer) od začiatku po koniec úseku."""
        rows = db("SELECT start, end, total / count, count, vmin, vmax FROM sensor_segments "
                  "WHERE aquarium_id = ? AND key = ? AND end >= ? ORDER BY start, id",
                  (self.aquarium_id, param.key, since), fetch=True)
        key = param.key
        points, segments = [], []
        for start, end, avg, count, vmin, vmax in rows:
            a, b = parse_date(start), parse_date(end)
            if a and b:
                avg = round(avg, 2)
                value = round(shown(key, avg), 2)  # graf v zvolenej jednotke (°C / °F)
                points += [(a, value)] if a == b else [(a, value), (b, value)]
                segments.append((count, vmin, vmax, b, avg))
        limits = Limits(*(shown(key, x) for x in get_limits()[key]))
        self.chart.set_data(points, limits, unit_of(param), dots=False)
        if not segments:
            self.chart_stats.setText("Zo senzora zatiaľ neprišli žiadne hodnoty pre toto obdobie.")
            return
        unit = f" {unit_of(param)}" if unit_of(param) else ""
        last = segments[-1]
        self.chart_stats.setText(
            f"Úsekov: {len(segments)}   hodnôt zo senzora: {sum(s[0] for s in segments)}   "
            f"minimum: {num(key, min(s[1] for s in segments))}{unit}   "
            f"maximum: {num(key, max(s[2] for s in segments))}{unit}   "
            f"posledné: {num(key, last[4])}{unit} ({ago_text(last[3])})")

    # ----- Ryby a rastliny -----
    def fish_page(self):
        page, layout = make_page("Ryby a rastliny v akváriu")
        layout.addLayout(self.picker_row())
        body = QHBoxLayout()
        left = QVBoxLayout()
        self.fish_table = QTableWidget(0, 4)
        self.fish_table.setHorizontalHeaderLabels(["ID", "Druh", "Počet", "Stav"])
        self.fish_table.setColumnHidden(0, True)
        self.fish_table.verticalHeader().setVisible(False)
        self.fish_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.fish_table.horizontalHeader().setStretchLastSection(True)
        self.fish_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.fish_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.fish_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.fish_table.itemSelectionChanged.connect(self.show_fish_detail)
        self.fish_table.cellDoubleClicked.connect(lambda *_: self.change_fish_count())
        left.addWidget(self.fish_table, 1)
        # dva riadky tlačidiel (pridávanie, úprava vybraného druhu), aby sa zmestili aj do okna širokého 1000 px
        for buttons in ((("➕ Pridať druh", lambda: self.add_fish()),
                         ("🌿 Pridať rastlinu", lambda: self.add_fish(plants=True)),
                         ("🆕 Vlastný druh", self.add_custom_fish)),
                        (("🔢 Zmeniť počet", self.change_fish_count), ("🗑 Odstrániť", self.remove_fish))):
            row = QHBoxLayout()
            for text, handler in buttons:
                btn = QPushButton(text)
                btn.setMinimumHeight(35)
                btn.clicked.connect(handler)
                row.addWidget(btn)
            left.addLayout(row)
        self.fish_summary = QLabel()
        self.fish_summary.setWordWrap(True)
        self.fish_summary.setTextFormat(Qt.TextFormat.RichText)
        left.addWidget(self.fish_summary)

        right = QVBoxLayout()
        self.fish_image = QLabel("Bez fotky")
        self.fish_image.setFixedSize(260, 190)
        self.fish_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.fish_image.setStyleSheet("color: gray; border: 1px dashed #888; border-radius: 14px;")
        self.fish_info = QLabel()
        self.fish_info.setWordWrap(True)
        self.fish_info.setTextFormat(Qt.TextFormat.RichText)
        self.fish_info.setAlignment(Qt.AlignmentFlag.AlignTop)
        info_scroll = QScrollArea()  # popis rastliny je dlhý, v malom okne sa dá posúvať
        info_scroll.setWidgetResizable(True)
        info_scroll.setFrameShape(QFrame.Shape.NoFrame)
        info_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        info_scroll.setWidget(self.fish_info)
        btn_photo = QPushButton("📷 Nastaviť fotku")
        btn_photo.clicked.connect(self.set_fish_photo)
        right.addWidget(self.fish_image)
        right.addWidget(btn_photo)
        right.addWidget(info_scroll, 1)
        body.addLayout(left, 3)
        body.addLayout(right, 2)
        layout.addLayout(body)
        return page

    def load_fish(self, select_id=None):
        """Načíta tabuľku; vybraný ostane záznam select_id, inak ten, ktorý bol vybraný, inak prvý riadok."""
        if select_id is None:
            row = self.fish_table.currentRow()
            item = self.fish_table.item(row, 0) if row >= 0 else None
            select_id = int(item.text()) if item else None
        aquarium, cfg = self.current_aquarium(), get_stock_config()
        stock, latest = get_stock(self.aquarium_id), latest_water(self.aquarium_id)  # ryby, krevety, rastliny
        water = current_water(self.aquarium_id)  # test + živé hodnoty zo senzorov (napr. teplota)
        plants = [sp for _, sp, _ in stock if is_plant(sp)]
        self.fish_table.setRowCount(len(stock))
        for r, (stock_id, sp, count) in enumerate(stock):
            issues = species_issues(sp, water) + (plant_issues(sp, aquarium) if is_plant(sp) else [])
            status, color = (("; ".join(issues), FISH_COLORS["warn"]) if issues else
                             ("bez merania", None) if not water else ("✔ v poriadku", FISH_COLORS["ok"]))
            for c, text in enumerate((str(stock_id), f"{species_icon(sp)} {sp.name}", str(count), status)):
                item = QTableWidgetItem(text)
                if c == 3:
                    item.setToolTip(text)  # dlhý stav sa v stĺpci skráti „…“
                    if color:
                        item.setForeground(QColor(color))
                self.fish_table.setItem(r, c, item)
        ids = [stock_id for stock_id, _, _ in stock]
        if ids:
            self.fish_table.selectRow(ids.index(select_id) if select_id in ids else 0)

        def colored(lv, text):
            return f"<span style='color:{FISH_COLORS[lv]}'>{text}</span>"
        lines = [colored(lv, text) for lv, text, _icon in fish_lines([sp for _, sp, _ in stock], water)]
        hint = no3_plant_hint(plants, water, get_limits())
        if hint:
            lines.append(colored("note", hint))
        lines += [colored(lv, text) for lv, text in plant_lines(plants, aquarium)]
        lines += [colored(lv, text) for lv, text in stocking_lines([(sp, n) for _, sp, n in stock], aquarium.liters, cfg)]
        if len(stock) > 1:
            common = [f"{label} {num(key, lo)} – {num(key, hi)}"
                      for label, lo, hi, _, _, key in common_ranges([sp for _, sp, _ in stock]).values() if lo <= hi]
            if common:
                lines.insert(0, "Spoločné rozpätie všetkých druhov: " + ", ".join(common))
        if stock and not water:
            lines.append("Zatiaľ nie je žiadne meranie – vodu nie je s čím porovnať.")
        elif water:
            live = [SENSOR_PARAMS[k].name for k, (_, when) in latest_sensors(self.aquarium_id).items() if is_online(when)]
            lines.append("<small>" + (f"Podľa merania z {latest[0]}" if latest else "Podľa senzorov")
                         + (f" + senzory ESP32 ({', '.join(live)})" if latest and live else "") + "</small>")
        self.fish_summary.setText("<br>".join(lines) if stock else
                                  "Zatiaľ si nepridal žiadny druh. Použi „Pridať druh“ alebo „Pridať rastlinu“.")
        self.show_fish_detail()

    def selected_fish(self):
        """(id záznamu, Species) vybraného riadku alebo None."""
        row = self.fish_table.currentRow()
        if row < 0:
            return None
        stock_id = int(self.fish_table.item(row, 0).text())
        return next(((sid, sp) for sid, sp, _ in get_stock(self.aquarium_id) if sid == stock_id), None)

    def show_fish_detail(self):
        chosen = self.selected_fish()
        if not chosen:
            self.fish_image.clear()
            self.fish_image.setText("Bez fotky")
            self.fish_info.setText("Vyber druh v tabuľke.")
            return
        sp = chosen[1]
        water = current_water(self.aquarium_id)
        path = image_path(sp.id)
        pixmap = QPixmap(path) if path else QPixmap()
        if pixmap.isNull():
            self.fish_image.clear()
            self.fish_image.setText("Bez fotky")
        else:
            self.fish_image.setPixmap(pixmap.scaled(self.fish_image.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                    Qt.TransformationMode.SmoothTransformation))
        hard = f"<br>Náročnosť chovu: {sp.difficulty} z 5" if sp.difficulty else ""
        needs = requirement_lines(sp, water) + (plant_detail_lines(sp, self.current_aquarium()) if is_plant(sp) else [])
        self.fish_info.setText(
            f"<b>{sp.name}</b><br><i>{sp.latin}</i>{hard}<br><br>"
            + "<br>".join(needs)
            + f"<br><br><small>{sp.note}<br>Zdroj: {sp.source}</small>")

    def add_fish(self, plants=False):
        """Pridá druh z katalógu; plants=True ponúkne len rastliny (tlačidlo „Pridať rastlinu“)."""
        species = get_species()
        if not any(is_plant(sp) == plants for sp in species.values()):
            QMessageBox.information(self, "Ryby a rastliny", "Katalóg druhov je prázdny. Pridaj vlastný druh.")
            return
        dialog = AddSpeciesDialog(self, species, get_aquariums(), self.aquarium_id, plants)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        species_id, count = dialog.chosen()
        aquarium_id = dialog.aquarium_id() or self.aquarium_id
        have = db("SELECT count FROM stock WHERE species_id = ? AND aquarium_id = ?", (species_id, aquarium_id), fetch=True)
        if have:
            QMessageBox.information(self, "Ryby a rastliny", f"Tento druh už máš v zozname ({have[0][0]} ks). "
                                    "Počet zmeníš tlačidlom „Zmeniť počet“.")
            return
        db("INSERT INTO stock (species_id, count, aquarium_id) VALUES (?, ?, ?)", (species_id, count, aquarium_id))
        new_id = db("SELECT MAX(id) FROM stock", fetch=True)[0][0]
        self.set_aquarium(aquarium_id)  # zobrazí sa akvárium, do ktorého sa druh pridal
        self.load_fish(new_id)

    def change_fish_count(self):
        chosen = self.selected_fish()
        if not chosen:
            QMessageBox.warning(self, "Chyba", "Najprv vyber druh v tabuľke.")
            return
        stock_id, sp = chosen
        current = db("SELECT count FROM stock WHERE id = ?", (stock_id,), fetch=True)[0][0]
        what = "Počet kusov/trsov" if is_plant(sp) else "Počet kusov"
        count, ok = QInputDialog.getInt(self, "Zmeniť počet", f"{what} ({sp.name}):", current, 1, 9999)
        if ok:
            db("UPDATE stock SET count = ? WHERE id = ?", (count, stock_id))
            self.load_fish()

    def remove_fish(self):
        chosen = self.selected_fish()
        if not chosen:
            QMessageBox.warning(self, "Chyba", "Najprv vyber druh v tabuľke.")
            return
        answer = QMessageBox.question(self, "Odstrániť druh", f"Odstrániť {chosen[1].name} zo zoznamu v akváriu?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            db("DELETE FROM stock WHERE id = ?", (chosen[0],))
            self.load_fish()

    def add_custom_fish(self):
        dialog = CustomSpeciesDialog(self, get_aquariums(), self.aquarium_id)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        row = dialog.species_row()
        aquarium_id = dialog.aquarium_id() or self.aquarium_id
        db(SPECIES_INSERT, row)
        db("INSERT INTO stock (species_id, count, aquarium_id) VALUES (?, ?, ?)", (row[0], dialog.count.value(), aquarium_id))
        new_id = db("SELECT MAX(id) FROM stock", fetch=True)[0][0]
        self.set_aquarium(aquarium_id)
        self.load_fish(new_id)

    def set_fish_photo(self):
        chosen = self.selected_fish()
        if not chosen:
            QMessageBox.warning(self, "Chyba", "Najprv vyber druh v tabuľke.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Vyberte fotku druhu", "", "Obrázky (*.png *.jpg *.jpeg)")
        if not path:
            return
        if not save_species_image(chosen[1].id, path):
            QMessageBox.warning(self, "Chyba", "Obrázok sa nepodarilo načítať.")
            return
        self.show_fish_detail()

    # ----- Nastavenia -----
    def settings_page(self):
        page, layout = make_page("Nastavenia")

        aq_group = QGroupBox("Akváriá")
        aq_layout = QVBoxLayout(aq_group)
        self.aq_table = QTableWidget(0, 3)
        self.aq_table.setHorizontalHeaderLabels(["ID", "Názov", "Objem"])
        self.aq_table.setColumnHidden(0, True)
        self.aq_table.verticalHeader().setVisible(False)
        self.aq_table.horizontalHeader().setStretchLastSection(True)
        self.aq_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.aq_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.aq_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.aq_table.setMaximumHeight(130)
        self.aq_table.setColumnWidth(1, 280)
        self.aq_table.cellDoubleClicked.connect(lambda *_: self.edit_aquarium())
        aq_layout.addWidget(self.aq_table)
        row = QHBoxLayout()
        for text, handler in (("➕ Pridať akvárium", self.add_aquarium), ("✏ Upraviť", self.edit_aquarium),
                              ("🗑 Odstrániť", self.remove_aquarium)):
            btn = QPushButton(text)
            btn.clicked.connect(handler)
            row.addWidget(btn)
        aq_layout.addLayout(row)
        layout.addWidget(aq_group)

        look = QGroupBox("Vzhľad")
        look_layout = QHBoxLayout(look)
        self.theme_combo = QComboBox()
        for key, (name, _) in THEMES.items():
            self.theme_combo.addItem(name, key)
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(self.theme_key))
        self.theme_combo.currentIndexChanged.connect(lambda _: self.set_theme(self.theme_combo.currentData()))
        self.volume_combo, self.temp_combo = QComboBox(), QComboBox()
        self.volume_combo.addItem("litre (l)", "l")
        self.volume_combo.addItem("galóny (US gal)", "gal")
        self.temp_combo.addItem("stupne Celzia (°C)", "C")
        self.temp_combo.addItem("stupne Fahrenheita (°F)", "F")
        for combo, key in ((self.volume_combo, "unit_volume"), (self.temp_combo, "unit_temp")):
            combo.currentIndexChanged.connect(lambda _, c=combo, k=key: self.set_unit(k, c.currentData()))
        hint = QLabel("Téma aj jednotky sa prepnú a zapamätajú hneď. ESP32 posiela teplotu vždy v °C, appka ju prepočíta.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        for text, widget in (("Farebná téma:", self.theme_combo), ("Objem:", self.volume_combo),
                             ("Teplota:", self.temp_combo)):
            look_layout.addWidget(QLabel(text))
            look_layout.addWidget(widget)
            look_layout.addSpacing(12)
        look_layout.addWidget(hint, 1)
        layout.addWidget(look)

        esp = QGroupBox("Senzory ESP32")
        esp_layout = QVBoxLayout(esp)
        explain_esp = QLabel(
            "Appka môže prijímať hodnoty z ESP32 cez Wi-Fi (POST /ingest, JSON). Počítač a ESP32 musia byť v rovnakej "
            "sieti. Hodnoty sa ukladajú po úsekoch: kým sa nová hodnota líši od začiatku úseku najviac o toleranciu, "
            "len sa predĺži posledný úsek. Pri prvom spustení sa Windows môže opýtať na povolenie vo firewalle – "
            "povoľ súkromnú sieť.")
        explain_esp.setWordWrap(True)
        esp_layout.addWidget(explain_esp)
        self.chk_server = QCheckBox("Prijímať dáta z ESP32 (zapnúť server)")
        esp_layout.addWidget(self.chk_server)
        esp_form = QFormLayout()
        self.server_port = QSpinBox()
        self.server_port.setRange(1024, 65535)
        self.server_port.setFixedWidth(120)
        self.server_token = QLineEdit()
        self.server_token.setMaximumWidth(260)
        self.sensor_gap, self.sensor_offline = QSpinBox(), QSpinBox()
        for box in (self.sensor_gap, self.sensor_offline):
            box.setRange(1, 1440)
            box.setSuffix(" min")
            box.setFixedWidth(120)
        esp_form.addRow("Port:", self.server_port)
        esp_form.addRow("Token (rovnaký ako v ESP32):", self.server_token)
        esp_form.addRow("Nový úsek po výpadku dlhšom ako:", self.sensor_gap)
        esp_form.addRow("Senzor je offline, ak neposlal nič:", self.sensor_offline)
        esp_layout.addLayout(esp_form)
        tol_grid = QGridLayout()
        tol_grid.addWidget(QLabel("<b>Tolerancia úseku (±)</b>"), 0, 0, 1, 4)
        self.tol_inputs, self.tol_labels = {}, {}
        for i, p in enumerate(ALL_PARAMS):
            self.tol_inputs[p.key] = spin(p.top)
            self.tol_labels[p.key] = QLabel(p.title)
            tol_grid.addWidget(self.tol_labels[p.key], 1 + i // 2, (i % 2) * 2)
            tol_grid.addWidget(self.tol_inputs[p.key], 1 + i // 2, (i % 2) * 2 + 1)
        tol_grid.setColumnStretch(4, 1)
        esp_layout.addLayout(tol_grid)
        self.server_status = QLabel()
        self.server_status.setWordWrap(True)
        self.server_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        esp_layout.addWidget(self.server_status)
        row = QHBoxLayout()
        btn_server = primary(QPushButton("💾 Uložiť a (re)štartovať server"))
        btn_server.clicked.connect(self.save_sensor_settings)
        btn_test = QPushButton("🧪 Poslať skúšobnú hodnotu")
        btn_test.clicked.connect(self.send_test_reading)
        row.addWidget(btn_server)
        row.addWidget(btn_test)
        esp_layout.addLayout(row)
        layout.addWidget(esp)

        stocking = self.stocking_group = QGroupBox("Obsádka (cm rýb na liter vody)")
        stocking_layout = QVBoxLayout(stocking)
        explain_stock = QLabel(
            "Počíta sa súčet dospelých dĺžok rýb voči objemu akvária. Do „pohodlne“ je obsádka v poriadku, do „najviac“ "
            "je plné, ale ešte v norme, s toleranciou už je to na hrane a nad ňou je príliš veľa rýb. Tolerancia objemu: "
            "ak obchod odporúča druhu 60 l a máš 50 l, pri 10 l je to ešte v poriadku.")
        explain_stock.setWordWrap(True)
        stocking_layout.addWidget(explain_stock)
        stock_form = QFormLayout()
        self.cfg_inputs = {key: spin(top) for key, top in (("cm_ok", 10), ("cm_max", 10), ("cm_margin", 1000), ("liters_margin", 500))}
        self.stock_labels = {}
        for label, key in (("Pohodlne do (cm na liter):", "cm_ok"), ("Najviac (cm na liter):", "cm_max"),
                           ("Tolerancia navyše (cm rýb):", "cm_margin"), ("Tolerancia objemu akvária (l):", "liters_margin")):
            self.stock_labels[key] = QLabel(label)
            stock_form.addRow(self.stock_labels[key], self.cfg_inputs[key])
        stocking_layout.addLayout(stock_form)
        btn_stocking = QPushButton("Uložiť obsádku")
        btn_stocking.clicked.connect(self.save_stock_config)
        stocking_layout.addWidget(btn_stocking)
        layout.addWidget(stocking)

        limits = QGroupBox("Hranice hodnôt (kedy appka upozorní)")
        limits_layout = QVBoxLayout(limits)
        explain = QLabel("Pod „Nízke pod“ je hodnota príliš nízka. Od „Zvýšené od“ je zvýšená, ale ešte v norme, od "
                         "„Odporúča sa zásah od“ sa odporúča zasiahnuť (napr. vymeniť vodu) a od „Príliš vysoké od“ je "
                         "už príliš vysoká. Stupeň, ktorý nepotrebuješ, nastav rovnako ako „Príliš vysoké od“.")
        explain.setWordWrap(True)
        limits_layout.addWidget(explain)
        grid = QGridLayout()
        self.limit_inputs, self.limit_labels = {}, {}
        for col, head in enumerate(("Nízke pod", "Zvýšené od", "Odporúča sa zásah od", "Príliš vysoké od"), start=1):
            label = QLabel(f"<b>{head}</b>")
            label.setWordWrap(True)
            grid.addWidget(label, 0, col)
        for row, p in enumerate(ALL_PARAMS, start=1):
            self.limit_labels[p.key] = QLabel(p.title)
            grid.addWidget(self.limit_labels[p.key], row, 0)
            self.limit_inputs[p.key] = {name: spin(p.top) for name in Limits._fields}
            for col, name in enumerate(Limits._fields, start=1):
                grid.addWidget(self.limit_inputs[p.key][name], row, col)
        limits_layout.addLayout(grid)
        btn_limits = QPushButton("Uložiť hranice")
        btn_limits.clicked.connect(self.save_limits)
        limits_layout.addWidget(btn_limits)
        layout.addWidget(limits)
        layout.addStretch()
        scroll = QScrollArea()  # stránka je dlhá, preto sa dá posúvať
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(page)
        return scroll

    def load_settings_form(self):
        for key, lim in get_limits().items():
            for name, box in self.limit_inputs[key].items():
                box.setValue(shown(key, getattr(lim, name)))
        cfg = get_stock_config()
        per_volume = GALLON_L if gallons() else 1  # cm na liter -> cm na galón
        self.cfg_inputs["cm_ok"].setValue(cfg.cm_ok * per_volume)
        self.cfg_inputs["cm_max"].setValue(cfg.cm_max * per_volume)
        self.cfg_inputs["cm_margin"].setValue(cfg.cm_margin)
        self.cfg_inputs["liters_margin"].setValue(vol(cfg.liters_margin))
        self.load_aquariums_table()
        for combo, value in ((self.volume_combo, UNITS["volume"]), (self.temp_combo, UNITS["temp"])):
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(value))
            combo.blockSignals(False)
        self.chk_server.setChecked(sensor_setting("server_on") == "1")
        self.server_port.setValue(int(sensor_setting("server_port")))
        self.server_token.setText(get_setting("server_token"))
        self.sensor_gap.setValue(int(float(sensor_setting("sensor_gap"))))
        self.sensor_offline.setValue(int(float(sensor_setting("sensor_offline"))))
        for key, value in get_tolerances().items():
            self.tol_inputs[key].setValue(shown_delta(key, value))
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(self.theme_key))
        self.theme_combo.blockSignals(False)
        self.update_server_status()

    def save_sensor_settings(self):
        token = self.server_token.text().strip()
        if not token:
            QMessageBox.warning(self, "ESP32", "Token nesmie byť prázdny (chráni appku pred cudzími dátami v sieti).")
            return
        for key, value in (("server_on", "1" if self.chk_server.isChecked() else "0"),
                           ("server_port", str(self.server_port.value())), ("server_token", token),
                           ("sensor_gap", str(self.sensor_gap.value())),
                           ("sensor_offline", str(self.sensor_offline.value()))):
            set_setting(key, value)
        for key, box in self.tol_inputs.items():
            set_setting(f"tol_{key}", str(stored_delta(key, box.value())))
        self.restart_server()
        if self.server.running:
            QMessageBox.information(self, "ESP32", f"Server beží. Do ESP32 zadaj adresu:\n{self.server_url()}\n"
                                    f"a token: {token}")

    def send_test_reading(self):
        """Pošle serveru skúšobnú teplotu, akoby prišla z ESP32 (overí, či všetko funguje bez dosky)."""
        if not self.server.running:
            QMessageBox.information(self, "ESP32", "Server nebeží. Zaškrtni „Prijímať dáta z ESP32“ a ulož.")
            return
        body = json.dumps({"token": get_setting("server_token"), "aquarium": self.aquarium_id,
                           "temp": round(25 + random.uniform(-0.4, 0.4), 2)}).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{sensor_setting('server_port')}/ingest", body,
                                         {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            answer = json.loads(exc.read().decode("utf-8") or "{}")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "ESP32", f"Server neodpovedá: {exc}")
            return
        QMessageBox.information(self, "ESP32", "Odpoveď servera:\n" + json.dumps(answer, ensure_ascii=False, indent=2))

    def load_aquariums_table(self):
        aquariums = get_aquariums()
        self.aq_table.setRowCount(len(aquariums))
        for r, a in enumerate(aquariums):
            for c, text in enumerate((str(a.id), a.name, vol_text(a.liters) if a.liters else "neuvedený")):
                self.aq_table.setItem(r, c, QTableWidgetItem(text))

    def selected_aquarium(self):
        row = self.aq_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "Chyba", "Najprv vyber akvárium v tabuľke.")
            return None
        aquarium_id = int(self.aq_table.item(row, 0).text())
        return next(a for a in get_aquariums() if a.id == aquarium_id)

    def after_aquariums_changed(self):
        self.refresh_aquariums()
        self.load_aquariums_table()

    def add_aquarium(self):
        dialog = AquariumDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            db("INSERT INTO aquariums (name, liters, light, co2) VALUES (?, ?, ?, ?)", dialog.values())
            self.after_aquariums_changed()

    def edit_aquarium(self):
        aquarium = self.selected_aquarium()
        if aquarium is None:
            return
        dialog = AquariumDialog(self, aquarium)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            db("UPDATE aquariums SET name = ?, liters = ?, light = ?, co2 = ? WHERE id = ?", (*dialog.values(), aquarium.id))
            self.after_aquariums_changed()

    def remove_aquarium(self):
        aquarium = self.selected_aquarium()
        if aquarium is None:
            return
        if len(get_aquariums()) <= 1:
            QMessageBox.warning(self, "Akvárium", "Posledné akvárium sa nedá odstrániť.")
            return
        counts = [db(f"SELECT count(*) FROM {table} WHERE aquarium_id = ?", (aquarium.id,), fetch=True)[0][0]
                  for table in ("measurements", "stock")]
        answer = QMessageBox.question(
            self, "Odstrániť akvárium",
            f"Odstrániť akvárium {aquarium.name}? Vymaže sa aj {counts[0]} meraní a {counts[1]} druhov v zozname. "
            "Tento krok sa nedá vrátiť.", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            for table in ("measurements", "stock"):
                db(f"DELETE FROM {table} WHERE aquarium_id = ?", (aquarium.id,))
            db("DELETE FROM aquariums WHERE id = ?", (aquarium.id,))
            self.deleted = [d for d in self.deleted if d[1] != aquarium.id]
            self.after_aquariums_changed()

    def save_stock_config(self):
        values = {key: box.value() for key, box in self.cfg_inputs.items()}
        if values["cm_ok"] > values["cm_max"]:
            QMessageBox.warning(self, "Obsádka", "„Pohodlne do“ nesmie byť väčšie ako „Najviac“.")
            return
        if gallons():  # v databáze je obsádka na liter a tolerancia v litroch
            values["cm_ok"] = round(values["cm_ok"] / GALLON_L, 2)
            values["cm_max"] = round(values["cm_max"] / GALLON_L, 2)
            values["liters_margin"] = round(vol_in(values["liters_margin"]), 1)
        for key, value in values.items():
            set_setting(f"cfg_{key}", str(value))
        QMessageBox.information(self, "Uložené", "Nastavenia obsádky boli uložené.")

    def apply_theme(self):
        self.theme = THEMES[self.theme_key][1]
        self.setStyleSheet(build_style(self.theme))
        self.chart.theme = self.theme
        self.chart.update()
        self.update_server_status()
        if self.pages.currentIndex() == PAGE_HOME:
            self.refresh_home()

    def set_theme(self, key):
        if key in THEMES:
            self.theme_key = key
            set_setting("theme", key)
            self.apply_theme()

    def set_unit(self, key, value):
        """Zmena jednotky objemu alebo teploty (uloží sa hneď, hodnoty v databáze sa nemenia)."""
        set_setting(key, value)
        self.apply_units()

    def apply_units(self):
        """Popisy, rozsahy a hodnoty polí podľa zvolených jednotiek a obnovenie zobrazenia."""
        load_units()
        for labels in (self.limit_labels, self.tol_labels):
            for key, label in labels.items():
                label.setText(title_of(SENSOR_PARAMS[key]))
        for box in self.limit_inputs["temp"].values():
            box.setMaximum(shown("temp", TEMP.top))
        self.tol_inputs["temp"].setMaximum(shown_delta("temp", TEMP.top))
        per = vol_word()
        self.stocking_group.setTitle(f"Obsádka (cm rýb na {per} vody)")
        self.stock_labels["cm_ok"].setText(f"Pohodlne do (cm na {per}):")
        self.stock_labels["cm_max"].setText(f"Najviac (cm na {per}):")
        self.stock_labels["liters_margin"].setText(f"Tolerancia objemu akvária ({vol_unit()}):")
        for key in ("cm_ok", "cm_max"):
            self.cfg_inputs[key].setMaximum(10 * GALLON_L if gallons() else 10)
        for i in range(self.chart_param.count()):
            if self.chart_param.itemData(i) == ("sensor", "temp"):
                self.chart_param.setItemText(i, f"📡 {title_of(TEMP)} – senzor")
        self.refresh_aquariums()
        self.load_settings_form()
        self.refresh_page(self.pages.currentIndex())

    def save_limits(self):
        new = {key: Limits(*(stored(key, boxes[name].value()) for name in Limits._fields))
               for key, boxes in self.limit_inputs.items()}
        bad = [p.name for p in ALL_PARAMS
               if not (new[p.key].lo <= new[p.key].note <= new[p.key].warn <= new[p.key].hi
                       and new[p.key].lo < new[p.key].hi)]
        if bad:
            QMessageBox.warning(self, "Neplatné hranice",
                                "Hranice musia ísť od najnižšej po najvyššiu (nízke pod ≤ zvýšené od ≤ odporúča sa "
                                "zásah od ≤ príliš vysoké od) a „nízke pod“ musí byť menšie ako „príliš vysoké od“: "
                                + ", ".join(bad))
            return
        db_many("UPDATE limits SET min_value = ?, note_value = ?, warn_value = ?, max_value = ? WHERE key = ?",
                [(lim.lo, lim.note, lim.warn, lim.hi, key) for key, lim in new.items()])
        QMessageBox.information(self, "Uložené", "Hranice boli uložené.")


if __name__ == "__main__":
    sys.excepthook = handle_exception
    app = QApplication(sys.argv)
    translator = SlovakTranslator(app)  # tlačidlá v oknách Qt po slovensky (Áno / Nie, Zrušiť ...)
    if translator.load(QLocale("sk_SK"), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
