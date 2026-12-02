/*
  AquaControl – firmvér 2.0 pre ESP32: meria teplotu vody a posiela ju aplikácii AquaControl 2.0.

  Čo vie:
    • Nastavenie cez mobil: pri prvom spustení (alebo po podržaní tlačidla BOOT 3 s) vytvorí Wi-Fi
      „AquaControl-XXXX“ (heslo akvarium123). Po pripojení sa otvorí stránka, kde zadáš domácu Wi-Fi a token.
      Nič netreba prepisovať v kóde, nastavenia sa uložia do pamäte dosky.
    • Sama nájde aplikáciu v sieti: pošle UDP otázku „AQUACONTROL?“ a aplikácia odpovie svojím portom.
      IP adresu počítača netreba zadávať (dá sa zadať ručne, ak sieť UDP broadcast blokuje).
    • Keď aplikácia nebeží alebo vypadne Wi-Fi, merania si odloží (až 12 hodín) a pošle ich neskôr naraz.
    • Voliteľne ukazuje teplotu na OLED displeji 128×64 (SSD1306, I2C) – zapni USE_OLED nižšie.

  Zapojenie:
    DS18B20 (vodotesná sonda)  ->  ESP32
      červený  (VCC)            ->  3V3
      čierny   (GND)            ->  GND
      žltý     (DATA)           ->  GPIO 4  + rezistor 4,7 kΩ medzi DATA a 3V3
    OLED SSD1306 (voliteľne)   ->  SDA = GPIO 21, SCL = GPIO 22, VCC = 3V3, GND = GND

  Knižnice (Arduino IDE -> Správca knižníc): OneWire, DallasTemperature
    s displejom navyše: Adafruit SSD1306, Adafruit GFX Library
  Doska: „ESP32 Dev Module“ (balík dosiek esp32 od Espressif Systems; do Arduino IDE → File → Preferences →
  Additional boards manager URLs pridaj https://espressif.github.io/arduino-esp32/package_esp32_index.json).
  Overené kompiláciou: esp32 4.0.0, OneWire 2.3.8, DallasTemperature 4.0.6 – program 87 % flash, 17 % RAM;
  s displejom (Adafruit SSD1306 2.5.18, Adafruit GFX 2.0.0) 90 % flash, 18 % RAM.

  Príkazy v Serial Monitore (115200 baud, koniec riadku „Newline“):
    stav      – vypíše nastavenia, adresu aplikácie a počet odložených meraní
    nastavit  – zapne nastavovaciu Wi-Fi (ako tlačidlo BOOT)
    vymazat   – zmaže uložené nastavenia a reštartuje dosku

  Formát správy (podrobne v 03_Navrh/navrh-rozhranii.pdf, časť 11):
    jedno meranie:      {"token":"…","aquarium":1,"temp":25.31}
    odložené merania:   {"token":"…","aquarium":1,"readings":[{"temp":25.10,"ago":600},…,{"temp":25.31,"ago":0}]}
                        ago = pred koľkými sekundami sa hodnota namerala
*/

#include <WiFi.h>
#include <WiFiUdp.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <OneWire.h>
#include <DallasTemperature.h>

#define USE_OLED 0  // 1 = je pripojený OLED displej SSD1306 (treba knižnice Adafruit SSD1306 a Adafruit GFX)

#if USE_OLED
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
Adafruit_SSD1306 oled(128, 64, &Wire, -1);
#endif

// ----- Pevné nastavenia (bežne ich netreba meniť) -----
const int ONE_WIRE_PIN = 4;          // DATA sondy DS18B20
const int LED_PIN = 2;               // modrá LED na doske (svieti počas odosielania)
const int BUTTON_PIN = 0;            // tlačidlo BOOT: podržať 3 s = nastavovacia Wi-Fi
const char* AP_PASSWORD = "akvarium123";  // heslo nastavovacej Wi-Fi (aspoň 8 znakov)
const uint16_t DISCOVERY_PORT = 50505;    // rovnaký port ako v aplikácii
const int SAMPLES = 5;               // z koľkých meraní sa spraví priemer
const int BUFFER_SIZE = 720;         // odložené merania: 720 × 1 min = 12 hodín
const int BATCH_SIZE = 100;          // koľko odložených meraní ide v jednej správe (asi 3 KB, appka berie 4 KB)
const int FAILS_BEFORE_SEARCH = 3;   // po koľkých neúspechoch hľadať aplikáciu znova

// ----- Nastavenia uložené v pamäti dosky (mení sa cez mobil) -----
struct Settings {
  String ssid, pass, token, server;  // server prázdny = nájsť aplikáciu automaticky
  int aquarium = 1;
  int interval = 60;                 // sekundy medzi meraniami
} cfg;

struct Sample {
  float temp;
  uint32_t at;                       // millis() v čase merania
};

Preferences prefs;
OneWire oneWire(ONE_WIRE_PIN);
DallasTemperature sensors(&oneWire);
WebServer web(80);
DNSServer dns;
WiFiUDP udp;

Sample buffer[BUFFER_SIZE];
int bufStart = 0, bufCount = 0;
String serverUrl;                    // kam posielať (zadaná alebo nájdená adresa)
bool configMode = false;
String apName;
int failures = 0;
float lastTemp = NAN;
String lastResult = "zatiaľ nič";
unsigned long lastMeasure = 0, buttonDown = 0;

// ================= Nastavenia v pamäti =================
void loadSettings() {
  prefs.begin("aqua", true);
  cfg.ssid = prefs.getString("ssid", "");
  cfg.pass = prefs.getString("pass", "");
  cfg.token = prefs.getString("token", "");
  cfg.server = prefs.getString("server", "");
  cfg.aquarium = prefs.getInt("aquarium", 1);
  cfg.interval = prefs.getInt("interval", 60);
  prefs.end();
}

void saveSettings() {
  prefs.begin("aqua", false);
  prefs.putString("ssid", cfg.ssid);
  prefs.putString("pass", cfg.pass);
  prefs.putString("token", cfg.token);
  prefs.putString("server", cfg.server);
  prefs.putInt("aquarium", cfg.aquarium);
  prefs.putInt("interval", cfg.interval);
  prefs.end();
}

// ================= Pomocné funkcie =================
String htmlEscape(const String& s) {
  String out;
  out.reserve(s.length() + 16);
  for (unsigned int i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '&') out += "&amp;";
    else if (c == '<') out += "&lt;";
    else if (c == '>') out += "&gt;";
    else if (c == '"') out += "&quot;";
    else out += c;
  }
  return out;
}

String jsonEscape(const String& s) {
  String out;
  for (unsigned int i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') out += '\\';
    if (c >= 32) out += c;
  }
  return out;
}

// Celé číslo za kľúčom v jednoduchej JSON odpovedi, napr. jsonInt("{\"port\": 8080}", "port") = 8080; inak -1.
long jsonInt(const String& json, const char* key) {
  int pos = json.indexOf(String("\"") + key + "\"");
  if (pos < 0) return -1;
  pos = json.indexOf(':', pos);
  if (pos < 0) return -1;
  pos++;
  while (pos < (int)json.length() && json[pos] == ' ') pos++;
  long value = 0;
  bool digits = false;
  while (pos < (int)json.length() && isDigit(json[pos])) {
    value = value * 10 + (json[pos] - '0');
    digits = true;
    pos++;
  }
  return digits ? value : -1;
}

void showStatus() {
#if USE_OLED
  oled.clearDisplay();
  oled.setTextColor(SSD1306_WHITE);
  oled.setTextSize(1);
  oled.setCursor(0, 0);
  if (configMode) {
    oled.println("Nastavenie:");
    oled.println(apName);
    oled.println("heslo akvarium123");
    oled.println("otvor 192.168.4.1");
  } else {
    oled.println(WiFi.status() == WL_CONNECTED ? "Wi-Fi OK" : "Wi-Fi: hladam...");
  }
  oled.setTextSize(3);
  oled.setCursor(0, 32);
  if (isnan(lastTemp)) oled.print("--.-");
  else oled.print(lastTemp, 1);
  oled.setTextSize(1);
  oled.print(" C");
  oled.setCursor(0, 56);
  oled.print("odlozene: ");
  oled.print(bufCount);
  oled.display();
#endif
}

void printStatus() {
  Serial.println("----- Stav -----");
  Serial.printf("Wi-Fi: %s (%s)\n", cfg.ssid.c_str(), WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "nepripojené");
  Serial.printf("Aplikácia: %s\n", serverUrl.length() ? serverUrl.c_str() : "zatiaľ nenájdená");
  Serial.printf("Akvárium: %d, meranie každých %d s\n", cfg.aquarium, cfg.interval);
  Serial.printf("Posledná teplota: %.2f °C, odložené merania: %d\n", lastTemp, bufCount);
  Serial.printf("Posledné odoslanie: %s\n", lastResult.c_str());
}

// ================= Nastavovacia Wi-Fi (stránka v mobile) =================
String pageHead(const char* title) {
  return String("<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'><title>") + title + "</title><style>"
                "body{font-family:sans-serif;background:#0e1120;color:#f2f1f7;margin:0;padding:20px}"
                "h1{color:#ff4d8d;font-size:24px}label{display:block;margin-top:14px;color:#aeb3cf}"
                "input{width:100%;box-sizing:border-box;padding:10px;margin-top:4px;border-radius:8px;border:1px solid #2c3356;"
                "background:#1a1f38;color:#f2f1f7;font-size:16px}"
                "button{margin-top:20px;width:100%;padding:12px;border:0;border-radius:10px;font-size:17px;font-weight:bold;"
                "background:linear-gradient(135deg,#ff4d8d,#8b6cff);color:#fff}small{color:#8d93b5}</style></head><body>";
}

void handleRoot() {
  String networks;
  int n = WiFi.scanComplete();
  for (int i = 0; i < n && i < 20; i++) {
    networks += "<option value=\"" + htmlEscape(WiFi.SSID(i)) + "\">";
  }
  String html = pageHead("AquaControl – nastavenie");
  html += "<h1>🐠 AquaControl – ESP32</h1>";
  html += "<form method='post' action='/save'>";
  html += "<label>Názov domácej Wi-Fi<input name='ssid' list='nets' required value=\"" + htmlEscape(cfg.ssid) + "\"></label>";
  html += "<datalist id='nets'>" + networks + "</datalist>";
  html += "<label>Heslo Wi-Fi<input name='pass' type='password' placeholder='" +
          String(cfg.pass.length() ? "nechaj prázdne = bez zmeny" : "") + "'></label>";
  html += "<label>Token (z aplikácie: Nastavenia → Senzory ESP32)<input name='token' required value=\"" + htmlEscape(cfg.token) + "\"></label>";
  html += "<label>Číslo akvária<input name='aquarium' type='number' min='1' value='" + String(cfg.aquarium) + "'></label>";
  html += "<label>Meranie každých (sekúnd)<input name='interval' type='number' min='10' max='3600' value='" + String(cfg.interval) + "'></label>";
  html += "<label>Adresa aplikácie (nepovinné)<input name='server' placeholder='prázdne = nájsť automaticky' value=\"" +
          htmlEscape(cfg.server) + "\"></label>";
  html += "<small>Napr. http://192.168.1.22:8080/ingest – vyplň, len ak ju doska nenájde sama.</small>";
  html += "<button type='submit'>Uložiť a reštartovať</button></form></body></html>";
  web.send(200, "text/html; charset=utf-8", html);
}

void handleSave() {
  cfg.ssid = web.arg("ssid");
  if (web.arg("pass").length()) cfg.pass = web.arg("pass");
  cfg.token = web.arg("token");
  cfg.server = web.arg("server");
  cfg.server.trim();
  cfg.aquarium = max(1, (int)web.arg("aquarium").toInt());
  cfg.interval = constrain((int)web.arg("interval").toInt(), 10, 3600);
  saveSettings();
  String html = pageHead("Uložené");
  html += "<h1>Uložené ✔</h1><p>Doska sa reštartuje a pripojí na Wi-Fi „" + htmlEscape(cfg.ssid) +
          "“. Teplota sa v aplikácii objaví do minúty.</p></body></html>";
  web.send(200, "text/html; charset=utf-8", html);
  delay(1500);
  ESP.restart();
}

void startConfigPortal() {
  configMode = true;
  Serial.println("Zapínam nastavovaciu Wi-Fi…");
  WiFi.disconnect();
  WiFi.mode(WIFI_AP_STA);
  WiFi.scanNetworks();  // zoznam sietí pre formulár
  String mac = WiFi.macAddress();
  mac.replace(":", "");
  apName = "AquaControl-" + mac.substring(8);
  WiFi.softAP(apName.c_str(), AP_PASSWORD);
  dns.start(53, "*", WiFi.softAPIP());  // každá adresa vedie na formulár (mobil ho otvorí sám)
  web.on("/", handleRoot);
  web.on("/save", HTTP_POST, handleSave);
  web.onNotFound(handleRoot);
  web.begin();
  Serial.printf("Pripoj sa na Wi-Fi „%s“ (heslo %s) a otvor http://%s\n", apName.c_str(), AP_PASSWORD,
                WiFi.softAPIP().toString().c_str());
  showStatus();
}

// ================= Wi-Fi a hľadanie aplikácie =================
bool connectWiFi(unsigned long timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) return true;
  if (cfg.ssid.length() == 0) return false;
  Serial.printf("Pripájam sa na Wi-Fi %s", cfg.ssid.c_str());
  WiFi.mode(WIFI_STA);
  WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < timeoutMs) {
    delay(250);
    Serial.print(".");
  }
  bool ok = WiFi.status() == WL_CONNECTED;
  Serial.println(ok ? "\nPripojené, IP " + WiFi.localIP().toString() : String("\nWi-Fi sa nepripojila, skúsim neskôr."));
  return ok;
}

// Pošle do siete „AQUACONTROL?“ a čaká na odpoveď aplikácie, napr. {"app":"AquaControl","port":8080,"path":"/ingest"}.
bool discoverServer() {
  if (cfg.server.length()) {  // adresa zadaná ručne
    serverUrl = cfg.server;
    return true;
  }
  udp.begin(DISCOVERY_PORT + 1);
  for (int attempt = 0; attempt < 3; attempt++) {
    udp.beginPacket(IPAddress(255, 255, 255, 255), DISCOVERY_PORT);
    udp.print("AQUACONTROL?");
    udp.endPacket();
    unsigned long start = millis();
    while (millis() - start < 1000) {
      if (udp.parsePacket() > 0) {
        char data[256];
        int len = udp.read(data, sizeof(data) - 1);
        data[max(len, 0)] = 0;
        String reply(data);
        long port = jsonInt(reply, "port");
        if (reply.indexOf("\"AquaControl\"") >= 0 && port > 0 && port < 65536) {
          serverUrl = "http://" + udp.remoteIP().toString() + ":" + String(port) + "/ingest";
          udp.stop();
          Serial.println("Aplikácia nájdená: " + serverUrl);
          return true;
        }
      }
      delay(20);
    }
  }
  udp.stop();
  Serial.println("Aplikácia sa v sieti nenašla (beží? je zapnutý príjem dát z ESP32?).");
  return false;
}

// ================= Meranie a odložené merania =================
float readTemperature() {
  float sum = 0;
  int ok = 0;
  for (int i = 0; i < SAMPLES; i++) {
    sensors.requestTemperatures();
    float t = sensors.getTempCByIndex(0);
    if (t != DEVICE_DISCONNECTED_C && t > -20 && t < 60) {
      sum += t;
      ok++;
    }
    delay(100);
  }
  return ok ? sum / ok : NAN;
}

void bufferAdd(float temp) {
  if (bufCount == BUFFER_SIZE) {  // plno: najstaršie meranie sa zahodí
    bufStart = (bufStart + 1) % BUFFER_SIZE;
    bufCount--;
  }
  buffer[(bufStart + bufCount) % BUFFER_SIZE] = {temp, millis()};
  bufCount++;
}

// Zloží správu z najstarších `count` meraní. Jedno meranie = jednoduchý tvar, viac = pole readings s vekom.
String buildMessage(int count) {
  String body = "{\"token\":\"" + jsonEscape(cfg.token) + "\",\"aquarium\":" + String(cfg.aquarium) + ",";
  if (count == 1 && millis() - buffer[bufStart].at < 5000) {
    body += "\"temp\":" + String(buffer[bufStart].temp, 2) + "}";
    return body;
  }
  body += "\"readings\":[";
  for (int i = 0; i < count; i++) {
    const Sample& s = buffer[(bufStart + i) % BUFFER_SIZE];
    uint32_t ago = (millis() - s.at) / 1000;  // funguje aj po pretečení millis()
    if (i) body += ",";
    body += "{\"temp\":" + String(s.temp, 2) + ",\"ago\":" + String(ago) + "}";
  }
  body += "]}";
  return body;
}

// Pošle odložené merania po dávkach (najstaršie prvé). Úspešne odoslané z pamäte zmaže.
void sendBuffered() {
  if (bufCount == 0) return;
  if (serverUrl.length() == 0 && !discoverServer()) {
    lastResult = "aplikácia nenájdená";
    return;
  }
  while (bufCount > 0) {
    int count = min(bufCount, BATCH_SIZE);
    String body = buildMessage(count);
    digitalWrite(LED_PIN, HIGH);
    HTTPClient http;
    http.begin(serverUrl);
    http.addHeader("Content-Type", "application/json");
    http.setTimeout(5000);
    int code = http.POST(body);
    String answer = code > 0 ? http.getString() : http.errorToString(code);
    http.end();
    digitalWrite(LED_PIN, LOW);
    Serial.printf("Odoslané %d meraní -> %d %s\n", count, code, answer.c_str());
    if (code == 200) {
      bufStart = (bufStart + count) % BUFFER_SIZE;
      bufCount -= count;
      failures = 0;
      lastResult = "OK (" + String(count) + ")";
      continue;
    }
    lastResult = "chyba " + String(code);
    if (code == 403) Serial.println("Nesprávny token – oprav ho: podrž BOOT 3 s alebo napíš „nastavit“.");
    if (code == 400) {  // aplikácia správu odmietla: neposielať ju dookola
      bufStart = (bufStart + count) % BUFFER_SIZE;
      bufCount -= count;
    }
    if (code < 0 && ++failures >= FAILS_BEFORE_SEARCH && cfg.server.length() == 0) {
      serverUrl = "";  // aplikácia sa možno presunula na inú adresu: nabudúce ju hľadať znova
      failures = 0;
    }
    break;  // zvyšok skúsime pri ďalšom meraní
  }
}

// ================= Ovládanie =================
void handleSerial() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd == "stav") printStatus();
  else if (cmd == "nastavit") startConfigPortal();
  else if (cmd == "vymazat") {
    prefs.begin("aqua", false);
    prefs.clear();
    prefs.end();
    Serial.println("Nastavenia zmazané, reštartujem…");
    delay(500);
    ESP.restart();
  } else if (cmd.length()) Serial.println("Príkazy: stav, nastavit, vymazat");
}

void handleButton() {
  if (digitalRead(BUTTON_PIN) == LOW) {
    if (buttonDown == 0) buttonDown = millis();
    else if (!configMode && millis() - buttonDown > 3000) startConfigPortal();
  } else {
    buttonDown = 0;
  }
}

void setup() {
  Serial.begin(115200);
  delay(300);
  pinMode(LED_PIN, OUTPUT);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  sensors.begin();
#if USE_OLED
  if (!oled.begin(SSD1306_SWITCHCAPVCC, 0x3C)) Serial.println("OLED displej sa nenašiel.");
#endif
  Serial.printf("\nAquaControl ESP32 2.0 – nájdené sondy DS18B20: %d\n", sensors.getDeviceCount());
  loadSettings();
  if (cfg.ssid.length() == 0 || cfg.token.length() == 0) {
    startConfigPortal();  // prvé spustenie: najprv nastaviť cez mobil
  } else if (connectWiFi(20000)) {
    discoverServer();
  }
  lastMeasure = millis() - (unsigned long)cfg.interval * 1000;  // prvé meranie hneď
}

void loop() {
  handleSerial();
  handleButton();
  if (configMode) {
    dns.processNextRequest();
    web.handleClient();
    digitalWrite(LED_PIN, (millis() / 150) % 2);  // rýchle blikanie = čaká na nastavenie
  }
  if (millis() - lastMeasure >= (unsigned long)cfg.interval * 1000) {
    lastMeasure = millis();
    float temp = readTemperature();
    if (isnan(temp)) {
      Serial.println("Sonda DS18B20 neodpovedá – skontroluj zapojenie a rezistor 4,7 kΩ.");
    } else {
      lastTemp = temp;
      bufferAdd(temp);
      Serial.printf("Teplota %.2f °C (odložené: %d)\n", temp, bufCount);
    }
    if (!configMode && connectWiFi(10000)) sendBuffered();
    showStatus();
  }
  delay(10);
}
