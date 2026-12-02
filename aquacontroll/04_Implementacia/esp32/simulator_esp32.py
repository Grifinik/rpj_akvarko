"""Simulátor ESP32: posiela appke AquaControl teplotu (a voliteľne NO₂) ako skutočná doska s firmvérom 2.0.
Hodí sa na vyskúšanie servera, grafov aj odložených meraní bez hardvéru.

Použitie:
  py simulator_esp32.py TOKEN                     appku nájde sám v sieti (ako firmvér 2.0) a posiela každých 5 s
  py simulator_esp32.py TOKEN --url http://127.0.0.1:8080/ingest
  py simulator_esp32.py TOKEN --outage 120        najprv pošle 120 minút „odložených“ meraní (ako po výpadku appky)
  py simulator_esp32.py TOKEN --every 60 --aquarium 2 --no2
"""
import argparse
import json
import math
import random
import socket
import time
import urllib.error
import urllib.request

DISCOVERY_PORT = 50505
BATCH = 100  # ako firmvér: najviac 100 meraní v jednej správe

parser = argparse.ArgumentParser(description="Posiela appke AquaControl vymyslené hodnoty ako ESP32.")
parser.add_argument("token", help="token z Nastavení → Senzory ESP32")
parser.add_argument("--url", help="adresa appky; bez nej ju simulátor nájde v sieti (UDP „AQUACONTROL?“)")
parser.add_argument("--every", type=float, default=5, help="sekundy medzi odoslaniami")
parser.add_argument("--aquarium", type=int, default=1)
parser.add_argument("--no2", action="store_true", help="posielať aj NO₂")
parser.add_argument("--outage", type=int, default=0, help="najprv poslať toľko minút odložených meraní (1 za minútu)")
args = parser.parse_args()


def temperature(minute):
    """Teplota pomaly kolíše okolo 25 °C (ohrievač zapína a vypína) + trochu šumu."""
    return round(25 + 0.8 * math.sin(minute / 12) + random.uniform(-0.05, 0.05), 2)


def discover():
    """Rovnako ako firmvér: pošle do siete „AQUACONTROL?“ a z odpovede zloží adresu appky."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(1.5)
        for target in ("255.255.255.255", "127.0.0.1"):
            try:
                s.sendto(b"AQUACONTROL?", (target, DISCOVERY_PORT))
                data, (host, _) = s.recvfrom(512)
                reply = json.loads(data.decode("utf-8"))
                if reply.get("app") == "AquaControl":
                    return f"http://{host}:{reply['port']}{reply.get('path', '/ingest')}"
            except (OSError, ValueError, KeyError):
                continue
    return None


def send(url, body):
    request = urllib.request.Request(url, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")
    except OSError as exc:
        return None, str(exc)


url = args.url or discover()
if not url:
    raise SystemExit("Appka sa v sieti nenašla. Beží a je v Nastaveniach zapnutý príjem dát z ESP32? Prípadne zadaj --url.")
print("Posielam na", url)

if args.outage:  # odložené merania: najstaršie prvé, po dávkach ako firmvér
    readings = [{"temp": temperature(-m), "ago": m * 60} for m in range(args.outage, 0, -1)]
    for i in range(0, len(readings), BATCH):
        chunk = readings[i:i + BATCH]
        code, answer = send(url, {"token": args.token, "aquarium": args.aquarium, "readings": chunk})
        print(f"odložené {len(chunk)} meraní ->", code, answer)

step = 0
while True:
    data = {"token": args.token, "aquarium": args.aquarium, "temp": temperature(step)}
    if args.no2:
        data["no2"] = round(max(0.0, 0.3 + 0.3 * math.sin(step / 30)), 2)
    code, answer = send(url, data)
    print(data, "->", code, answer)
    if code is None:
        print("Appka neodpovedá – hľadám ju znova…")
        url = args.url or discover() or url
    step += 1
    time.sleep(args.every)
