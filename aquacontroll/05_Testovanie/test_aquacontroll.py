"""Automatické testy AquaControl 2.0 (PyQt6, bez zobrazenia okna).

Spustenie:  py -m pip install -r ..\\04_Implementacia\\src\\requirements.txt   a potom   py test_aquacontroll.py
Každý test pracuje s vlastnou dočasnou databázou, tvoje merania sa nezmenia.
Skript vypíše výsledok každého testu a uloží ho do test_results.json (aj s nameranými časmi).
"""
import json
import os
import shutil
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "04_Implementacia", "src")
sys.path.insert(0, SRC)

import platform  # noqa: E402

from PyQt6.QtCore import PYQT_VERSION_STR, QDateTime  # noqa: E402
from PyQt6.QtGui import QColor, QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QPushButton  # noqa: E402

import aquacontroll as aq  # noqa: E402

app = QApplication.instance() or QApplication([])
YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
OK = QMessageBox.StandardButton.Ok
ACCEPTED = QDialog.DialogCode.Accepted
HOME, MANUAL, SCAN, HISTORY, CHARTS, FISH, SETTINGS = range(7)

popups = []       # zaznamenané okná: (druh, nadpis, text)
answer = [YES]    # čo „klikne“ používateľ v otázke / upozornení
timings = {}      # namerané časy (sekundy) pre nefunkčné požiadavky
windows = []      # otvorené okná (na konci sa zastavia ich servery)


def fake(kind):
    def _show(parent, title, text, *args):
        popups.append((kind, title, text))
        return OK if kind in ("information", "critical") else answer[0]
    return staticmethod(_show)


for _kind in ("warning", "information", "question", "critical"):
    setattr(QMessageBox, _kind, fake(_kind))


def fresh(db_file=None):
    """Nová dočasná databáza (alebo kópia db_file) a nové okno."""
    popups.clear()
    answer[0] = YES
    folder = tempfile.mkdtemp()
    aq.DATA_DIR = folder
    aq.DB_NAME = os.path.join(folder, "test.db")
    if db_file:
        shutil.copy(db_file, aq.DB_NAME)
    w = aq.MainWindow()
    windows.append(w)
    return w


def fill(w, **vals):
    for key, value in vals.items():
        w.inputs[key].setValue(value)


def add(date, aquarium_id=1, note="", **vals):
    v = {**GOOD, **vals}
    aq.db(f"INSERT INTO measurements (aquarium_id, date, {aq.COLS}, note) VALUES (?, ?, {', '.join('?' * len(aq.KEYS))}, ?)",
          (aquarium_id, date, *(v[k] for k in aq.KEYS), note))


def measurements():
    return aq.db("SELECT id, date, no3, ph, note, aquarium_id FROM measurements ORDER BY id", fetch=True)


def ago(**delta):
    return (datetime.now() - timedelta(**delta)).strftime(aq.DATE_FMT)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ask_discovery(message=b"AQUACONTROL?", timeout=1.5):
    """Pošle otázku na UDP port hľadania appky, vráti odpoveď (dict) alebo None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(message, ("127.0.0.1", aq.DISCOVERY_PORT))
        try:
            return json.loads(s.recvfrom(512)[0].decode("utf-8"))
        except (socket.timeout, ConnectionResetError):
            return None


def start_server(w, token="test-token"):
    aq.DISCOVERY_PORT = free_udp_port()  # nekoliduje so spustenou appkou na porte 50505
    port = free_port()
    aq.set_setting("server_on", "1")
    aq.set_setting("server_port", str(port))
    aq.set_setting("server_token", token)
    w.restart_server(quiet=True)
    assert w.server.running, w.server_error
    return port


def post(port, body=None, raw=None):
    """(HTTP kód, odpoveď ako slovník)"""
    data = raw if raw is not None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(f"http://127.0.0.1:{port}/ingest", data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def segments(key="temp"):
    return aq.db("SELECT ref, count, start, end FROM sensor_segments WHERE key = ? ORDER BY id", (key,), fetch=True)


def button(w, page, text):
    return next(b for b in w.pages.widget(page).findChildren(QPushButton) if text in b.text())


GOOD = dict(no3=20, no2=0, gh=8, kh=6, ph=7.2, cl2=0)
BAD = dict(no3=120, no2=0, gh=8, kh=6, ph=5.0, cl2=0)


# ---------- pôvodné scenáre (upravené na verziu 2.0) ----------
def tc_001():
    w = fresh()
    assert "Zatiaľ nie sú žiadne merania" in w.home_label.text()


def tc_002():
    w = fresh()
    fill(w, **GOOD)
    w.save_measurement()
    assert len(measurements()) == 1
    assert not [p for p in popups if p[0] == "warning"], "nemal sa zobraziť popup s upozornením"
    w.go(HOME)
    assert ">✔</td>" in w.home_label.text() and "Všetky hodnoty sú v norme" in w.home_label.text()
    assert all(sb.value() == 0 for sb in w.inputs.values()), "formulár sa mal vynulovať"


def tc_003():
    w = fresh()
    answer[0] = NO
    fill(w, **BAD)
    w.save_measurement()
    warnings = [p for p in popups if p[0] == "warning"]
    assert len(warnings) == 1
    assert "NO₃ je príliš vysoké" in warnings[0][2] and "pH je príliš nízke" in warnings[0][2]
    assert len(measurements()) == 0, "pri odpovedi Nie sa nemalo nič uložiť"


def tc_004():
    w = fresh()
    fill(w, **BAD)
    w.save_measurement()
    assert len(measurements()) == 1
    w.go(HOME)
    text = w.home_label.text()
    assert ">⚠</td>" in text and "NO₃ je príliš vysoké" in text and "Vymeň časť vody." in text and "pH je príliš nízke" in text


def tc_005():
    w = fresh()
    add("2026-10-01 08:00:00", note="stare")
    add("2026-10-02 08:00:00", no3=120, note="nove")
    w.go(HISTORY)
    t = w.table
    assert t.rowCount() == 2
    assert t.item(0, 1).text() == "2026-10-02 08:00:00", "najnovšie meranie má byť prvé"
    assert t.isColumnHidden(0)
    assert t.horizontalHeaderItem(2).text() == "NO₃ (mg/l)"
    red = QColor(*aq.LEVEL_CELL["bad"][0])
    assert t.item(0, 2).background().color() == red, "NO₃ = 120 má byť červené"
    assert t.item(1, 2).background().color() != red, "NO₃ = 20 nemá byť zvýraznené"


def tc_006():
    w = fresh()
    for note in ("prve", "druhe"):  # rovnaký dátum, rôzne ID
        add("2026-10-01 08:00:00", note=note)
    w.go(HISTORY)
    w.table.selectRow(0)
    w.delete_selected_measurement()
    assert len(measurements()) == 1, "zmazať sa malo len vybrané meranie"


def tc_007():
    w = fresh()
    add("2026-10-01 08:00:00")
    w.go(HISTORY)
    w.table.clearSelection()
    w.table.setCurrentCell(-1, -1)
    w.delete_selected_measurement()
    assert any("Najprv vyber meranie" in p[2] for p in popups)
    assert len(measurements()) == 1


def tc_008():
    w = fresh()
    add("2026-10-01 08:00:00")
    w.go(HISTORY)
    w.table.selectRow(0)
    answer[0] = NO
    w.delete_selected_measurement()
    assert len(measurements()) == 1


def tc_009():
    w = fresh()
    w.go(SETTINGS)
    boxes = w.limit_inputs["no3"]
    boxes["lo"].setValue(30)
    boxes["hi"].setValue(10)
    w.save_limits()
    assert any(p[0] == "warning" and "Hranice musia ísť od najnižšej" in p[2] for p in popups)
    assert aq.get_limits()["no3"] == (0, 25, 50, 100), "neplatné hranice sa nemali uložiť"
    for name, value in (("lo", 0), ("note", 100), ("warn", 140), ("hi", 150)):
        boxes[name].setValue(value)
    w.save_limits()
    assert aq.get_limits()["no3"] == (0, 100, 140, 150)
    popups.clear()
    fill(w, **GOOD)
    w.inputs["no3"].setValue(120)
    w.save_measurement()
    assert not [p for p in popups if p[0] == "warning"], "pri hornej hranici 150 už 120 nemá zastaviť uloženie"


def tc_010():
    w = fresh()
    fill(w, **GOOD)
    w.input_date.setDateTime(QDateTime(2026, 10, 1, 8, 30, 0))
    w.save_measurement()
    assert measurements()[0][1] == "2026-10-01 08:30:00"


def tc_011():
    w = fresh()
    for key, (_, colors) in aq.THEMES.items():
        w.set_theme(key)
        assert colors["accent"] in w.styleSheet() and colors["bg"] in w.styleSheet(), key
        assert aq.get_setting("theme") == key
        assert w.chart.theme is colors
    w2 = aq.MainWindow()  # téma sa zapamätá
    windows.append(w2)
    assert w2.theme_key == list(aq.THEMES)[-1]
    w.set_theme("neexistuje")
    assert w.theme_key == list(aq.THEMES)[-1], "neznáma téma sa má ignorovať"
    popups.clear()  # databáza zo staršej verzie s tmavým režimom dostane tému „Tmavá“
    aq.DB_NAME = os.path.join(tempfile.mkdtemp(), "old.db")
    aq.db("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    aq.db("INSERT INTO settings VALUES ('dark_mode', '1')")
    w3 = aq.MainWindow()
    windows.append(w3)
    assert w3.theme_key == "tmava"


def tc_012():
    w = fresh()
    tmp = tempfile.mkdtemp()
    bad = os.path.join(tmp, "zle.png")
    with open(bad, "w") as f:
        f.write("toto nie je obrázok")
    QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (bad, ""))
    w.import_photo()
    assert any("nepodarilo načítať" in p[2] for p in popups)
    good = os.path.join(tmp, "dobre.png")
    strip_image(dict(no3=50, no2=5, gh=8, kh=10, ph=7.6, cl2=1.5)).save(good)
    QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (good, ""))
    aq.ScanResultDialog.exec = lambda self: ACCEPTED  # používateľ potvrdí „Použiť hodnoty“
    w.import_photo()
    assert w.pages.currentIndex() == MANUAL, "po potvrdení sa má otvoriť formulár"
    assert w.inputs["gh"].value() == 8 and w.inputs["ph"].value() == 7.6
    assert len(measurements()) == 0, "skenovanie nič neukladá, len predvyplní formulár"


def tc_013():
    w = fresh()
    fill(w, **GOOD)
    w.save_measurement()
    w2 = aq.MainWindow()  # simulácia opätovného spustenia appky
    windows.append(w2)
    w2.go(HISTORY)
    assert w2.table.rowCount() == 1


def tc_014():
    w = fresh()
    w.inputs["ph"].setValue(20)
    assert w.inputs["ph"].value() == 14, "pH nemá ísť nad 14"
    w.inputs["no3"].setValue(-5)
    assert w.inputs["no3"].value() == 0, "záporná hodnota nie je povolená"


def tc_015():
    w = fresh()
    rows = [(1, f"2026-01-01 {i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}", 7.0, 6, 8, 0, 20, 0, "")
            for i in range(10000)]
    with sqlite3.connect(aq.DB_NAME) as conn:
        conn.executemany("INSERT INTO measurements (aquarium_id, date, ph, kh, gh, no2, no3, cl2, note) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    start = time.perf_counter()
    w.go(HOME)
    timings["TC-015 Domov (10 000 meraní)"] = home = time.perf_counter() - start
    start = time.perf_counter()
    w.go(HISTORY)
    timings["TC-015 História (10 000 meraní)"] = history = time.perf_counter() - start
    assert home < 3, "Domov musí byť pripravený do 3 s (NFR-P-01)"
    assert history < 5, "História 10 000 záznamov do 5 s"
    assert w.table.rowCount() == 10000


def tc_019():
    w = fresh()
    big = os.path.join(tempfile.mkdtemp(), "mobil.jpg")
    strip_image(dict(no3=50, no2=5, gh=8, kh=10, ph=7.6, cl2=1.5), 4032, 3024).save(big, "JPG", 90)
    QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (big, ""))
    aq.ScanResultDialog.exec = lambda self: ACCEPTED
    start = time.perf_counter()
    w.import_photo()
    timings["TC-019 Fotka 4032 × 3024 px"] = took = time.perf_counter() - start
    assert took < 5, f"vyhodnotenie veľkej fotky trvalo {took:.1f} s"
    assert w.inputs["kh"].value() == 10


# ---------- nové scenáre verzie 2.0 ----------
def tc_020():
    w = fresh()
    assert w.aq_combo.isHidden(), "pri jednom akváriu sa výber nezobrazuje"

    def new_aquarium(self):
        self.name.setText("Krevetárium")
        self.liters.setValue(30)
        return ACCEPTED
    aq.AquariumDialog.exec = new_aquarium
    w.go(SETTINGS)
    w.add_aquarium()
    aquariums = aq.get_aquariums()
    assert [a.name for a in aquariums] == ["Moje akvárium", "Krevetárium"] and aquariums[1].liters == 30
    assert not w.aq_combo.isHidden(), "pri dvoch akváriách sa výber zobrazí"
    w.set_aquarium(aquariums[1].id)
    fill(w, **GOOD)
    w.save_measurement()
    assert measurements()[0][5] == aquariums[1].id, "meranie patrí vybranému akváriu"
    assert not aq.has_measurements(aquariums[0].id)
    w.aq_table.selectRow(1)
    w.remove_aquarium()
    assert len(aq.get_aquariums()) == 1 and not measurements(), "s akváriom sa zmažú aj jeho merania"
    w.aq_table.selectRow(0)
    w.remove_aquarium()
    assert any("Posledné akvárium sa nedá odstrániť" in p[2] for p in popups)


def tc_021():
    w = fresh()
    add("2026-10-01 08:00:00", note="omyl")

    def edit(self):
        self.form.inputs["no3"].setValue(30)
        self.form.note.setPlainText("opravené")
        return ACCEPTED
    aq.EditDialog.exec = edit
    w.go(HISTORY)
    w.table.selectRow(0)
    w.edit_selected_measurement()
    row = measurements()[0]
    assert row[2] == 30 and row[4] == "opravené" and row[1] == "2026-10-01 08:00:00"


def tc_022():
    w = fresh()
    add("2026-10-01 08:00:00", note="vratit")
    original = measurements()
    w.go(HISTORY)
    w.table.selectRow(0)
    w.delete_selected_measurement()
    assert not measurements() and w.btn_undo.isEnabled()
    w.undo_delete()
    assert measurements() == original, "vrátené meranie má rovnaké ID aj hodnoty"
    assert not w.btn_undo.isEnabled()


def tc_023():
    w = fresh()
    add(ago(days=40), no3=10)
    add(ago(days=10), no3=30)
    add(ago(days=1), no3=50)
    w.go(CHARTS)
    w.chart_param.setCurrentIndex(0)   # 🧪 NO₃
    w.chart_period.setCurrentIndex(4)  # celá história
    stats = w.chart_stats.text()
    assert "Meraní: 3" in stats and "minimum: 10 mg/l" in stats and "maximum: 50 mg/l" in stats
    assert "priemer: 30.00 mg/l" in stats
    w.chart_period.setCurrentIndex(2)  # posledných 30 dní
    assert "Meraní: 2" in w.chart_stats.text() and len(w.chart.points) == 2


def tc_024():
    w = fresh()
    aq.db("UPDATE aquariums SET liters = 54")
    add(ago(hours=1))

    def choose(self):
        self.combo.setCurrentIndex(self.combo.findData("poecilia-reticulata"))
        self.count.setValue(5)
        return ACCEPTED
    aq.AddSpeciesDialog.exec = choose
    w.go(FISH)
    w.add_fish()
    assert w.fish_table.rowCount() == 1
    assert w.fish_table.item(0, 1).text() == "Živorodka dúhová (gupka)" and w.fish_table.item(0, 2).text() == "5"
    assert w.fish_table.item(0, 3).text() == "✔ v poriadku"
    summary = w.fish_summary.text()
    assert "Obsádka: 30 cm rýb v 54 l" in summary and "v poriadku" in summary
    w.add_fish()  # ten istý druh druhýkrát
    assert any("už máš v zozname" in p[2] for p in popups)


def tc_025():
    w = fresh()
    port = start_server(w)
    code, body = post(port, {"token": "test-token", "aquarium": 1, "temp": 25.0})
    assert code == 200 and body["stored"]["temp"]["segment"] == "new"
    assert post(port, {"token": "test-token", "temp": 25.15})[1]["stored"]["temp"]["segment"] == "extended"
    assert post(port, {"token": "test-token", "temp": 25.3})[1]["stored"]["temp"]["segment"] == "new"
    code, body = post(port, {"token": "test-token", "values": {"no2": 0.1, "kh": 6}})
    assert code == 200 and set(body["stored"]) == {"no2", "kh"}
    seg = segments()
    assert [(s[0], s[1]) for s in seg] == [(25.0, 2), (25.3, 1)], "25,15 sa líši o 0,15 ≤ 0,2 → ten istý úsek"
    app.processEvents()  # signál zo servera do okna
    assert "Teplota 25.3" in w.last_received or "NO₂" in w.last_received


def tc_026():
    w = fresh()
    port = start_server(w)
    assert post(port, {"token": "zly", "temp": 25})[0] == 403
    assert post(port, raw=b"{zly json")[0] == 400
    code, body = post(port, {"token": "test-token", "aquarium": 99, "temp": 25})
    assert code == 400 and "neexistuje" in body["error"]
    code, body = post(port, {"token": "test-token", "temp": -127})
    assert code == 200 and body["ok"] is False and "temp" in body["skipped"], "odpojená sonda (-127) sa neuloží"
    assert post(port, {"token": "test-token", "nieco": 1})[0] == 400
    assert post(port, raw=b"{" + b" " * 5000 + b"}")[0] == 413
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=5) as r:
        assert json.loads(r.read())["version"] == aq.APP_VERSION
    assert not segments(), "nič neplatné sa nemalo uložiť"


def tc_027():
    w = fresh()
    start = datetime.now() - timedelta(hours=3)
    assert aq.store_reading(1, "temp", 25.0, start, 0.2, 15) == "new"
    assert aq.store_reading(1, "temp", 25.1, start + timedelta(minutes=5), 0.2, 15) == "extended"
    assert aq.store_reading(1, "temp", 25.1, start + timedelta(minutes=40), 0.2, 15) == "new", "výpadok > 15 min"
    assert aq.store_reading(1, "temp", 25.0, start + timedelta(minutes=1), 0.2, 15) == "new", "starší čas nepredĺži úsek"
    w.go(HOME)
    assert "offline" in w.home_label.text(), "senzor, ktorý 3 h neposlal nič, je offline"
    assert "temp" not in aq.current_water(1), "offline hodnota sa nepoužije na vyhodnotenie"


def tc_028():
    w = fresh()
    aq.db("UPDATE aquariums SET liters = 54")
    add(ago(hours=2))
    aq.db("INSERT INTO stock (species_id, count, aquarium_id) VALUES ('poecilia-reticulata', 5, 1)")
    aq.ingest({"token": aq.get_setting("server_token"), "temp": 29}, aq.get_setting("server_token"))
    w.go(HOME)
    home = w.home_label.text()
    assert "Senzory ESP32" in home and "29.0" in home and "práve teraz" in home
    assert "Teplota je zvýšená: 29 °C" in home, "teplota 29 je od 28 v pásme „odporúča sa zásah“"
    w.go(FISH)
    assert "teplota 29 je nad 27" in w.fish_table.item(0, 3).text(), "teplota zo senzora sa porovná s nárokmi gupky"


def tc_029():
    w = fresh()
    now = datetime.now()
    for minutes, value in ((90, 24.0), (60, 24.1), (30, 25.0), (1, 25.1)):
        aq.store_reading(1, "temp", value, now - timedelta(minutes=minutes), 0.2, 45)
    w.go(CHARTS)
    w.chart_param.setCurrentIndex(w.chart_param.count() - len(aq.ALL_PARAMS))  # 📡 Teplota – senzor
    w.chart_period.setCurrentIndex(0)  # posledných 24 hodín
    stats = w.chart_stats.text()
    assert "Úsekov: 2" in stats and "hodnôt zo senzora: 4" in stats and "maximum: 25.1 °C" in stats
    assert len(w.chart.points) == 4 and not w.chart.dots


def tc_030():
    w = fresh()
    port = start_server(w)
    durations = []
    for i in range(50):
        start = time.perf_counter()
        code, _ = post(port, {"token": "test-token", "temp": 24 + (i % 10) * 0.05})
        durations.append(time.perf_counter() - start)
        assert code == 200
    timings["TC-030 Príjem merania – priemer"] = sum(durations) / len(durations)
    timings["TC-030 Príjem merania – najdlhšie"] = max(durations)
    assert max(durations) < 3, "prijatie merania musí trvať menej ako 3 s (NFR-P-03)"


def tc_031():
    w = fresh()
    base = datetime.now() - timedelta(days=100)
    rows = [(1, (base + timedelta(minutes=14 * i)).strftime(aq.DATE_FMT), 7.0, 6, 8, 0, 10 + i % 40, 0, "")
            for i in range(10000)]
    with sqlite3.connect(aq.DB_NAME) as conn:
        conn.executemany("INSERT INTO measurements (aquarium_id, date, ph, kh, gh, no2, no3, cl2, note) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    w.resize(1280, 800)
    start = time.perf_counter()
    w.go(CHARTS)
    w.chart_param.setCurrentIndex(0)
    w.chart_period.setCurrentIndex(4)
    w.chart.grab()  # vykreslenie grafu
    timings["TC-031 Graf (10 000 meraní)"] = took = time.perf_counter() - start
    assert took < 5, "graf za zvolené obdobie do 5 s (NFR-P-02)"
    assert "Meraní: 10000" in w.chart_stats.text()


def tc_032():
    w = fresh()
    log = os.path.join(aq.DATA_DIR, "aquacontroll.log")
    old_hook = sys.excepthook
    sys.excepthook = aq.handle_exception  # ako pri spustení appky
    os.chmod(aq.DB_NAME, stat.S_IREAD)
    try:
        fill(w, **GOOD)
        button(w, MANUAL, "Uložiť meranie").click()
    finally:
        os.chmod(aq.DB_NAME, stat.S_IREAD | stat.S_IWRITE)
        sys.excepthook = old_hook
    errors = [p for p in popups if p[0] == "critical"]
    assert errors and "readonly" in errors[0][2], "používateľ má dostať chybové hlásenie"
    with open(log, encoding="utf-8") as f:
        assert "OperationalError" in f.read(), "chyba sa má zapísať do aquacontroll.log"
    assert not measurements()


def tc_033():
    expected = dict(no3=50, no2=5, gh=8, kh=10, ph=7.6, cl2=1.5)
    readings = aq.analyze_strip(strip_image(expected), aq.KEYS)
    assert {k: r.value for k, r in readings.items()} == expected
    reversed_readings = aq.analyze_strip(strip_image(expected, keys=aq.KEYS[::-1]), aq.KEYS[::-1])
    assert {k: r.value for k, r in reversed_readings.items()} == expected, "obrátené poradie prúžku"


def tc_034():
    w = fresh()
    w.go(SETTINGS)
    w.chk_server.setChecked(True)
    w.server_port.setValue(free_port())
    w.server_token.setText("")
    w.save_sensor_settings()
    assert any("Token nesmie byť prázdny" in p[2] for p in popups) and not w.server.running
    w.server_token.setText("moj-token")
    w.tol_inputs["temp"].setValue(0.5)
    w.save_sensor_settings()
    assert w.server.running and aq.get_tolerances()["temp"] == 0.5 and aq.get_setting("server_token") == "moj-token"
    assert "/ingest" in w.server_status.text()
    popups.clear()
    w.send_test_reading()
    assert popups and '"ok": true' in popups[-1][2], popups
    assert len(segments()) == 1
    w.chk_server.setChecked(False)
    w.save_sensor_settings()
    assert not w.server.running and "Vypnutý" in w.server_status.text()


def tc_035():
    old_db = os.path.join(SRC, "aquarium.db")
    with sqlite3.connect(old_db) as conn:
        before = conn.execute("SELECT date, no3, ph FROM measurements ORDER BY id").fetchall()
        columns = [r[1] for r in conn.execute("PRAGMA table_info(measurements)")]
    assert "aquarium_id" not in columns, "testovacia databáza má byť zo starej verzie 1.0"
    w = fresh(old_db)
    after = aq.db("SELECT date, no3, ph FROM measurements ORDER BY id", fetch=True)
    assert after == before, "staré merania sa musia zachovať"
    assert aq.get_aquariums()[0].id == 1 and all(m[5] == 1 for m in measurements())
    assert set(aq.get_limits()) == {p.key for p in aq.ALL_PARAMS}
    if before:
        assert os.path.exists(os.path.join(aq.DATA_DIR, "aquarium-zaloha-pred-viac-akvariami.db")), "záloha pred zmenou"
    w.go(HOME)
    assert "Posledný test" in w.home_label.text() if before else True


def tc_036():
    w = fresh()
    port = start_server(w)
    readings = [{"temp": 25.05, "ago": 480}, {"temp": 25.0, "ago": 600}, {"temp": 25.1, "ago": 540}]  # zámerne nezoradené
    code, body = post(port, {"token": "test-token", "readings": readings, "temp": 25.15})
    assert code == 200 and body["readings"] == 4 and body["stored"]["temp"]["count"] == 4, body
    seg = segments()
    assert len(seg) == 1 and seg[0][0] == 25.0 and seg[0][1] == 4, f"4 hodnoty v tolerancii = 1 úsek: {seg}"
    start, end = aq.parse_date(seg[0][2]), aq.parse_date(seg[0][3])
    assert 590 <= (datetime.now() - start).total_seconds() <= 620, "úsek začína časom najstaršieho merania"
    assert (datetime.now() - end).total_seconds() < 10, "a končí aktuálnym meraním"


def tc_037():
    w = fresh()
    port = start_server(w)
    assert post(port, {"token": "test-token", "temp": 26.0})[0] == 200
    code, body = post(port, {"token": "test-token", "readings": [{"temp": 24.0, "ago": 7200}, {"temp": 24.1, "ago": 7140}]})
    assert code == 200 and body["stored"]["temp"]["count"] == 2
    assert len(segments()) == 2, "staršie merania vytvoria vlastný úsek v minulosti"
    value, when = aq.latest_sensors(1)["temp"]
    assert value == 26.0 and (datetime.now() - when).total_seconds() < 10, "Domov ukáže najnovšiu hodnotu, nie odloženú"
    w.go(HOME)
    assert "26.0" in w.home_label.text()


def tc_038():
    w = fresh()
    port = start_server(w)
    code, body = post(port, {"token": "test-token", "readings": [
        {"temp": 25, "ago": -5}, {"temp": 25, "ago": 8 * 86400}, "text", {"temp": -127, "ago": 60}, {"temp": 25.2, "ago": 60}]})
    assert code == 200 and body["stored"]["temp"]["count"] == 1, body
    assert set(body["skipped"]) == {"readings[0].ago", "readings[1].ago", "readings[2]", "readings[3].temp"}, body["skipped"]
    assert post(port, {"token": "test-token", "readings": "zle"})[0] == 400
    many = [{"temp": 25, "ago": i} for i in range(aq.MAX_READINGS + 1)]
    assert post(port, {"token": "test-token", "readings": many})[0] == 400, "viac ako 150 meraní v jednej správe"
    assert post(port, {"token": "zly", "readings": [{"temp": 25, "ago": 1}]})[0] == 403
    assert len(segments()) == 1


def tc_039():
    w = fresh()
    port = start_server(w)
    answer_ = ask_discovery()
    assert answer_ == {"app": "AquaControl", "version": aq.APP_VERSION, "port": port, "path": "/ingest"}, answer_
    assert ask_discovery(b"HELLO?", timeout=0.6) is None, "na inú správu appka neodpovedá"
    w.go(SETTINGS)
    assert "nájde appku v sieti sám" in w.server_status.text()
    w.server.stop()
    assert ask_discovery(timeout=0.6) is None, "po vypnutí servera už neodpovedá"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocker:  # port obsadený iným programom
        blocker.bind(("0.0.0.0", aq.DISCOVERY_PORT))
        w.restart_server(quiet=True)
        assert w.server.running and not w.server.discovery.running, "HTTP server beží aj bez hľadania"
        assert "zadaj adresu do ESP32 ručne" in w.server_status.text()


def tc_040():
    w = fresh()
    port = start_server(w)
    now = 100 * 60
    readings = [{"temp": round(24 + (i % 20) * 0.05, 2), "ago": now - i * 60} for i in range(100)]
    start = time.perf_counter()
    code, body = post(port, {"token": "test-token", "readings": readings})
    timings["TC-040 Dávka 100 odložených meraní"] = took = time.perf_counter() - start
    assert code == 200 and body["stored"]["temp"]["count"] == 100
    assert len(json.dumps({"token": "test-token", "aquarium": 1, "readings": readings})) < aq.MAX_BODY, "dávka sa zmestí do 4 KB"
    assert took < 3, "uloženie dávky do 3 s (NFR-P-03)"


def tc_043():
    w = fresh()
    for name in ("Krevetárium", "Akvárium v obývačke"):
        aq.db("INSERT INTO aquariums (name, liters) VALUES (?, 30)", (name,))
    w.refresh_aquariums()
    ids = [a.id for a in aq.get_aquariums()]
    w.go(HOME)

    def order():
        text = w.home_label.text()
        return sorted(("Moje akvárium", "Krevetárium", "Akvárium v obývačke"), key=text.index)
    assert order() == ["Moje akvárium", "Krevetárium", "Akvárium v obývačke"]
    w.aq_combo.setCurrentIndex(w.aq_combo.findData(ids[1]))  # výber vľavo hore v menu
    assert order() == ["Krevetárium", "Moje akvárium", "Akvárium v obývačke"], "vybrané akvárium má byť prvé"
    w.aq_combo.setCurrentIndex(w.aq_combo.findData(ids[2]))
    assert order() == ["Akvárium v obývačke", "Moje akvárium", "Krevetárium"], "ostatné zostanú v pôvodnom poradí"
    w2 = aq.MainWindow()  # po reštarte sa zapamätá posledné vybrané akvárium
    windows.append(w2)
    w2.go(HOME)
    assert w2.home_label.text().index("Akvárium v obývačke") < w2.home_label.text().index("Moje akvárium")


def set_units(w, volume, temp):
    """Prepne jednotky cez výbery v Nastaveniach (ako používateľ)."""
    w.go(SETTINGS)
    w.volume_combo.setCurrentIndex(w.volume_combo.findData(volume))
    w.temp_combo.setCurrentIndex(w.temp_combo.findData(temp))


def tc_044():
    w = fresh()
    aq.db("UPDATE aquariums SET liters = 54")
    add(ago(hours=1))
    aq.db("INSERT INTO stock (species_id, count, aquarium_id) VALUES ('poecilia-reticulata', 5, 1)")
    aq.ingest({"temp": 29}, "")
    set_units(w, "gal", "F")
    assert aq.get_setting("unit_volume") == "gal" and aq.get_setting("unit_temp") == "F"
    assert w.aq_combo.itemText(0) == "Moje akvárium (14.3 gal)"
    assert w.limit_labels["temp"].text() == "Teplota (°F)" and w.tol_labels["temp"].text() == "Teplota (°F)"
    assert round(w.limit_inputs["temp"]["lo"].value(), 2) == 71.6 and round(w.tol_inputs["temp"].value(), 2) == 0.36
    assert w.stock_labels["cm_ok"].text() == "Pohodlne do (cm na galón):" and round(w.cfg_inputs["cm_ok"].value(), 2) == 3.79
    w.go(HOME)
    home = w.home_label.text()
    assert "14.3 gal" in home and "84.2" in home and "°F" in home, "dlaždica 29 °C = 84,2 °F"
    assert "Teplota je zvýšená: 84.2 °F (od 82.4 sa odporúča zásah)" in home
    assert "Obsádka: 30 cm rýb v 14.3 gal (2.1 cm na galón)" in home
    w.go(FISH)
    assert "teplota 84.2 je nad 80.6" in w.fish_table.item(0, 3).text()
    w.fish_table.selectRow(0)
    assert "Teplota: 71.6 – 80.6 °F · teraz 84.2" in w.fish_info.text()
    w.go(CHARTS)
    w.chart_param.setCurrentIndex(w.chart_param.count() - len(aq.ALL_PARAMS))
    assert w.chart_param.currentText() == "📡 Teplota (°F) – senzor" and "84.2 °F" in w.chart_stats.text()
    w2 = aq.MainWindow()  # jednotky sa zapamätajú
    windows.append(w2)
    w2.go(HOME)
    assert "84.2" in w2.home_label.text()
    set_units(w, "l", "C")
    w.go(HOME)
    assert "54 l" in w.home_label.text() and "Teplota je zvýšená: 29 °C (od 28 sa odporúča zásah)" in w.home_label.text()
    assert w.limit_labels["temp"].text() == "Teplota (°C)" and w.limit_inputs["temp"]["lo"].value() == 22


def tc_045():
    w = fresh()
    aq.db("UPDATE aquariums SET liters = 54")
    set_units(w, "gal", "F")
    before_limits, before_cfg, before_tol = aq.get_limits(), aq.get_stock_config(), aq.get_tolerances()
    w.save_limits()
    w.save_stock_config()
    w.server_token.setText("tok")
    w.save_sensor_settings()
    assert aq.get_limits() == before_limits, "uloženie bez zmeny nesmie posunúť hodnoty prepočtom"
    assert aq.get_stock_config() == before_cfg and aq.get_tolerances() == before_tol
    w.limit_inputs["temp"]["hi"].setValue(86)  # 86 °F = 30 °C
    w.limit_inputs["temp"]["warn"].setValue(84.2)  # 29 °C
    w.save_limits()
    assert aq.get_limits()["temp"] == (22, 27, 29, 30)
    w.tol_inputs["temp"].setValue(0.9)  # 0,5 °C
    w.save_sensor_settings()
    assert aq.get_tolerances()["temp"] == 0.5

    def rename_only(self):
        self.name.setText("Hlavné")
        return ACCEPTED
    aq.AquariumDialog.exec = rename_only
    w.aq_table.selectRow(0)
    w.edit_aquarium()
    assert aq.get_aquariums()[0] == (1, "Hlavné", 54), "pri nezmenenom objeme sa uloží presne pôvodných 54 l"

    def twenty_gallons(self):
        self.liters.setValue(20)
        return ACCEPTED
    aq.AquariumDialog.exec = twenty_gallons
    w.aq_table.selectRow(0)
    w.edit_aquarium()
    assert aq.get_aquariums()[0].liters == 75.7, "20 gal = 75,7 l"

    def custom(self):
        self.name.setText("Skúšobný druh")
        self.ranges["temp"][0].setValue(68)
        self.ranges["temp"][1].setValue(77)
        self.min_liters.setValue(20)
        return ACCEPTED
    aq.CustomSpeciesDialog.exec = custom
    w.go(FISH)
    w.add_custom_fish()
    sp = next(s for s in aq.get_species().values() if s.name == "Skúšobný druh")
    assert sp.temp == (20, 25) and sp.min_liters == 75.7, (sp.temp, sp.min_liters)


def tc_046():
    w = fresh()
    aq.db("UPDATE aquariums SET liters = 54")
    add(ago(hours=1), no3=25, cl2=0.8)
    aq.db("INSERT INTO stock (species_id, count, aquarium_id) VALUES ('corydoras-paleatus', 4, 1)")
    w.go(HOME)
    html = w.home_label.text()
    icons = [icon for icon in ("✔", "⚠", "ℹ", "🐟", "📏") if f">{icon}</td>" in html]
    assert {"⚠", "ℹ", "🐟", "📏"} <= set(icons), icons
    rows = html.count("<td width='28' align='center'")
    assert rows >= 4 and "<br>" not in html.split("Posledný test")[-1].split("</table>", 2)[-1], \
        "každý riadok má ikonu v samostatnom stĺpci rovnakej šírky (bez riadkov oddelených <br>)"


def strip_image(values, width=600, height=300, keys=None):
    """Umelá fotka prúžku: políčka rámika vyfarbené farbami zo škály pre zadané hodnoty."""
    keys = keys or aq.KEYS
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(200, 200, 200))
    _, cells = aq.guide_cells(width, height)
    for key, cell in zip(keys, cells):
        rgb = dict(aq.SCALES[key])[values[key]]
        for x in range(cell.left(), cell.right() + 1):
            for y in range(cell.top(), cell.bottom() + 1):
                image.setPixelColor(x, y, QColor(*rgb))
    return image


TESTS = {name.upper().replace("_", "-"): fn for name, fn in globals().items() if name.startswith("tc_")}

if __name__ == "__main__":
    results = {}
    for tc_id, fn in sorted(TESTS.items()):
        try:
            fn()
            results[tc_id] = "Prejde"
        except Exception:
            results[tc_id] = "Neprejde: " + traceback.format_exc().strip().splitlines()[-1]
        finally:
            for window in windows:
                window.server.stop()
            windows.clear()
        print(f"{tc_id}: {results[tc_id]}")
    for name, seconds in timings.items():
        print(f"  {name}: {seconds * 1000:.0f} ms")
    out = {"results": results, "timings_ms": {k: round(v * 1000, 1) for k, v in timings.items()},
           "environment": f"Python {sys.version.split()[0]}, PyQt6 {PYQT_VERSION_STR}, {platform.system()} {platform.release()}",
           "date": datetime.now().strftime("%d.%m.%Y")}
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_results.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    sys.exit(0 if all(r == "Prejde" for r in results.values()) else 1)
