# Dreame Local Cloud

Lokaler Cloud-Ersatz für Dreame-Roboter (L10s Ultra Gen 2 & verwandte
Modelle) — als Home-Assistant-Add-on. **Home Assistant übernimmt die Rolle
der Dreame-App**: Steuerung, Status, Karte, Räume/Zonen und Einstellungen.

Der Roboter verbindet sich mit diesem Add-on statt mit der Dreame-Cloud.
Die bestehende **Dreame-Vacuum-Integration** (Tasshack) läuft unverändert
dagegen — inklusive Karten und Kartenfunktionen. Alternativ gibt es einen
schlanken MQTT-Discovery-Modus ohne HACS.

> **Status:** Steuerung, Status und API-Emulation verifiziert auf
> `dreame.vacuum.r2469a`, FW `4.3.9_1642`. Kartenblobs werden angenommen
> und ausgeliefert; die Anzeige übernimmt die Integration/Karte.

> 🇬🇧 **English installation guide:** [jump to English](#english-installation-guide)

---

## 1. Voraussetzungen

| Was | Warum |
|---|---|
| Home Assistant OS oder Supervised | Add-ons |
| HACS + Integration „Dreame Vacuum" | Entitäten, Karte, Karten-Cards (Modus B) |
| Mosquitto + MQTT-Integration | nur für den optionalen Discovery-Modus A |
| AdGuard Home, Pi-hole oder Router mit DNS-Einträgen | Der Roboter muss hierher finden |
| Roboter im WLAN, mit der Dreame-App gekoppelt | Die Kopplung bleibt bestehen |
| Zertifikate in `dreame_local/app/certs/` | Liegen im Repo (aus der Dreame-App) |

---

## 2. Drei Betriebsmodi

| Modus | Was du bekommst | Voraussetzung |
|---|---|---|
| **B – Dreame-API (empfohlen)** | Die bestehende **Tasshack-Integration** + Karten-Cards laufen unverändert gegen den lokalen Server. Home Assistant ersetzt die Dreame-App. | DNS-Rewrite für `eu.iot.dreame.tech` **und** `*.mt…` |
| **C – Valetudo-MQTT** (`mqtt_mode: valetudo`) | **Valetudo-kompatibles MQTT** inkl. Live-Karte (`ValetudoMap`-PNG), Raum- & Zonenreinigung, Verbrauchsmittel-Reset und Dock-Status — ohne HACS, ohne Tasshack, ohne CA-Bridge. Karte in HA mit der *Valetudo Map Card*. | Mosquitto + DNS-Rewrite für `*.mt…` |
| A – MQTT-Discovery (`mqtt_mode: default`) | Eigene, schlanke HA-Entitäten (Vacuum, Sensoren, Selects, Buttons), kein HACS nötig | Mosquitto + DNS-Rewrite für `*.mt…` |

A und C schließen sich aus (`mqtt_mode`). B läuft auch zusammen mit A oder C,
erzeugt dann aber doppelte Entitäten. Empfehlung: **B**. Die komplette Anleitung
inkl. Dashboard-Cards steht in
[`docs/HA-ALS-APP.md`](docs/HA-ALS-APP.md).

### Modus B: Tasshack-Integration lokal

1. Add-on läuft (Broker 19973 + API 13267).
2. DNS-Rewrites:

   ```
   eu.iot.dreame.tech          ->  <HA-IP>
   *.mt.eu.iot.dreame.tech     ->  <HA-IP>
   ```

3. In HA die Integration **Dreame Vacuum** (HACS) einrichten:
   - Konto-Typ: **Dreame Home**
   - Land/Region: `eu`
   - Benutzername/Passwort: **beliebig** (der lokale Server akzeptiert alles)
4. Die Integration bekommt von uns `bindDomain = <HA-IP>:19973` und
   verbindet sich direkt mit dem lokalen Broker. Steuerung, Status und
   Karten funktionieren wie gewohnt; die Karten-Cards bleiben kompatibel,
   weil die Integration den Kartenblob selbst dekodiert.
5. Im Add-on `mqtt_host: ""` setzen, wenn du keine doppelten
   Discovery-Entitäten willst.

> Die Karte erscheint, sobald der Roboter nach einer Reinigung einen
> Kartenblob hochgeladen hat (landet unter `/data/uploads`, wird über
> `getDownloadUrl` ausgeliefert). Ohne Upload bleibt die Karte leer.

---

### API-TLS-Zertifikat für Modus B (Pflicht)

Die Tasshack-Integration prüft das TLS-Zertifikat von
`eu.iot.dreame.tech:13267` vollständig (CA + Hostname/SAN). Das
Default-Zertifikat des Add-ons (`app/certs/server_chain.pem`, `CN=client`)
ist die Kette, die der **Roboter** für MQTT akzeptiert — sie hat kein SAN
und ist nicht öffentlich vertraut. Daher schlägt der Login der Integration
mit `Login failed: certificate verify failed ... CN=client` fehl. Der echte
Cloud-API-Server nutzt dagegen ein öffentliches `CN=*.iot.dreame.tech`-
Zertifikat (`docs/FINDINGS.md`). Lets Encrypt kann die Domain nicht ausstellen.

Beim **ersten Start** erzeugt das Add-on automatisch eine lokale CA + ein
Leaf mit `SAN=DNS:<region>.iot.dreame.tech` unter `/data/certs/` und liefert
es **nur auf Port 13267** aus (Broker 19973 und Upload 8443/19980 behalten
die Dreame-Kette).

> **Wichtig:** Die Integration (Tasshack ≥ 2.0.3) verwendet für die API einen
> eigenen TLS-Stack und prüft **nur gegen `certifi`**. Der System-Trust-Store
> von HA Core (`/usr/local/share/ca-certificates`, `update-ca-certificates`)
> und `SSL_CERT_FILE` werden dabei ignoriert. Die CA muss deshalb in die
> `certifi/cacert.pem` des **HA-Core-Containers** — sonst bleibt der Login
> trotz installierter CA bei `certificate verify failed`.

Das Add-on exportiert die CA nach `/share/dreame-local-ca.pem` und liefert
sie zusätzlich unverschlüsselt unter `http://<HA-IP>:19980/ca.pem` aus.
Damit gibt es zwei Wege:

#### Dauerhaft (empfohlen): Custom Component `dreame_local_ca`

Einmalig im Terminal/SSH-Add-on (Protection Mode kann **an**bleiben):

```bash
curl -fsSL http://<HA-IP>:19980/install-bridge.sh -o /tmp/install-bridge.sh
bash /tmp/install-bridge.sh
ha core restart
```

Das Skript lädt die Custom Component aus dem Add-on und legt sie nach
`/config/custom_components/dreame_local_ca`. Danach unter
**Einstellungen → Geräte & Dienste → Integration hinzufügen → „Dreame Local
CA“** einrichten. Manuell geht es alternativ mit dem Ordner
`dreame_local/app/dreame_local_ca` aus dem Repo.

Die Bridge läuft im HA-Core-Prozess und:

- hängt die CA bei jedem HA-Start erneut an `certifi` an, falls sie fehlt,
- setzt den TLS-Cache der Dreame-Vacuum-Integration zurück,
- sperrt den HTTPDNS-Lookup der Integration (ab Tasshack 2.0.5, siehe unten),
- lädt vorhandene `dreame_vacuum`-Einträge nach dem Start neu.

Damit entfällt das Skript nach **HA-Core-Updates**. Wichtig: Der Ordner muss
in `/config` liegen (persistent), nicht im Add-on-Container.

**Betrieb nach der Einrichtung:** Es ist nichts regelmäßig auszuführen.

| Ereignis | Verhalten / Aktion |
|---|---|
| HA-Core-Start oder Core-Update | Bridge trägt die CA automatisch wieder ein; keine Aktion |
| HACS-Update der Dreame-Vacuum-Integration | Bridge setzt den TLS-Cache zurück und lädt die Einträge neu; keine Aktion |
| Add-on-Update mit neuer CA | einmal `ha core restart` |
| `/share/dreame-local-ca.pem` fehlt | Add-on starten, dann `ha core restart` |
| Custom Component gelöscht / Backup ohne sie | `install-bridge.sh` einmal erneut ausführen und Integration erneut hinzufügen |

Prüfen, ob die Bridge eingerichtet ist:

```bash
grep -o '"domain": "dreame_local_ca"' /config/.storage/core.config_entries
```

Eine Ausgabe bedeutet: Bridge ist als Integration vorhanden.

#### Einmalig / Fallback: `install-ca.sh`

Auf dem HA-OS-Host bzw. im Terminal/SSH-Add-on (Protection **AUS**):

```bash
curl -fsSL http://<HA-IP>:19980/install-ca.sh -o /tmp/install-ca.sh
bash /tmp/install-ca.sh
ha core restart
```

Das Skript kopiert die CA in den `certifi`-Store des `homeassistant`-
Containers, legt ein Backup an und prüft den TLS-Handshake gegen
`eu.iot.dreame.tech:13267`. Danach die Integration neu einrichten. Im
Add-on-Log muss `Login von ...` erscheinen; bei einem Zertifikatsfehler
steht dort jetzt zusätzlich `API-TLS: Alert vom Client ...`.

Der Fallback muss nach jedem **HA-Core-Update** erneut laufen, da das
Container-Image `certifi` ersetzt. Mit der Custom Component entfällt das.
Das Skript liegt auch im Repo unter `dreame_local/app/install_ca.sh`.

#### Tasshack ≥ 2.0.5: HTTPDNS (kein Patch mehr nötig)

Ab 2.0.5 löst die Integration den MQTT-Host `app.mt.<region>.iot.dreame.tech`
nicht mehr über das System-DNS auf, sondern per HTTPDNS
(`https://223.6.6.6/resolve`). Der DNS-Rewrite greift dann nicht, die
Integration landet beim echten Broker und meldet
`Device client connection failed: 4`. Scheitert der HTTPDNS-Aufruf, fällt
sie selbst auf das System-DNS zurück – darauf bauen beide Wege:

1. **Bridge (empfohlen):** Ab Bridge 1.1.0 ersetzt `dreame_local_ca` im
   Protokollmodul der Integration nur den Namen `requests` durch einen
   Stellvertreter, der Anfragen an `223.5.5.5`/`223.6.6.6` ablehnt. Die
   Dateien der Integration bleiben unverändert, HACS-Updates brauchen keinen
   neuen Patch. Bestehende Bridge aktualisieren: `install-bridge.sh` erneut
   ausführen und `ha core restart`. Im HA-Log steht dann
   `HTTPDNS-Lookup der Dreame-Vacuum-Integration gesperrt`.
2. **Ohne Bridge:** Im Router/Firewall ausgehend TCP 443 vom HA-Host zu
   `223.5.5.5` und `223.6.6.6` sperren.

In beiden Fällen muss `*.mt.<region>.iot.dreame.tech` (bzw. exakt
`app.mt.eu.iot.dreame.tech`) per DNS-Rewrite auf die HA-IP zeigen.

Optional lässt sich das Zertifikat über die Optionen `api_cert`/`api_key`
überschreiben (Pfad im Add-on oder inline-PEM); `tools/gen_local_api_cert.sh`
erzeugt manuell eine CA für eigene SANs. Auch dann muss die zugehörige CA
in `certifi` liegen.

---

## 3. Installation (über das Add-on-Repository)

1. **Repository hinzufügen**
   - Einstellungen → Add-ons → Add-on-Store
   - oben rechts ⋮ → **Repositories**
   - `https://github.com/dwyschka/Dreame-local` eintragen → **Hinzufügen**

2. **Add-on installieren**
   - Store neu laden (Seite aktualisieren)
   - „Dreame Local Cloud" öffnen → **Installieren** (baut das Image lokal)

3. **Konfigurieren** (Tab „Konfiguration"):

   ```yaml
   device_did: ""                        # leer = automatisch beim Verbinden
   device_uid: ""                        # leer = automatisch (dev_start)
   device_model: "dreame.vacuum.r2469a"
   region: "eu"
   device_name: "Dreame"
   mqtt_host: ""                         # leer = keine Discovery-Duplikate (Modus B)
   mqtt_port: 1883
   mqtt_username: ""
   mqtt_password: ""
   mqtt_mode: "default"                  # "default" = Modus A, "valetudo" = Modus C (Valetudo-MQTT + Karte)
   valetudo_topic_prefix: "valetudo"     # nur fuer mqtt_mode: valetudo
   valetudo_identifier: ""               # leer = aus device_name abgeleitet
   valetudo_language: "de"               # Sprache fuer Dreame-Standard-Raumtypen (de|en)
   discovery_prefix: "homeassistant"
   lan_ip: "10.10.48.10"                 # IP des HA-Hosts (BindDomain + Upload-URLs)
   upload_host: ""                       # optional: Hostname statt lan_ip, z. B. eu.iot.dreame.tech
   device_ip: ""                         # optional: nur dieser Host darf sich als Roboter verbinden
   allowed_clients: ""                   # empfohlen: nur diese IPs/Netze duerfen zugreifen
   mac: ""                               # optional, für die Integration
   broker_port: 19973
   api_port: 13267
   api_cert: ""                          # optional: ueberschreibt das automatisch erzeugte API-Zertifikat (Pfad im Add-on oder inline-PEM), siehe "API-TLS-Zertifikat"
   api_key: ""                           # optional: zugehoeriger Key
   web_port: 8099
   upload_port: 8443
   log_level: "info"
   ```

   `lan_ip` ist die IP, unter der der Roboter den HA-Host erreicht
   (bei HA OS meist die LAN-IP der VM/des Hosts).

   `upload_host` überschreibt nur den Host in den Upload-URLs (Port bleibt
   `upload_port`). Manche Firmware akzeptiert keine IP-basierten
   Presigned-URLs; dann `eu.iot.dreame.tech` eintragen (DNS-Rewrite auf den
   HA-Host). Die Karten-Download-URLs nutzen weiterhin den Host, über den die
   Integration die API aufruft.

   `device_ip` ist eine optionale Absicherung: Ist sie gesetzt, werden
   MQTT-Clients mit der Kennung `device_<did>` nur von dieser IP akzeptiert.
   Das verhindert, dass ein Testclient mit den Roboter-Zugangsdaten die
   echte Roboter-Session besetzt. Der Broker wirft außerdem bei gleicher
   Client-ID die alte Session aktiv raus (MQTT-Takeover).

   `allowed_clients` begrenzt, wer Broker, API und Karten-Upload nutzen darf.
   Der lokale Server kann Zugangsdaten nicht prüfen: Solange das Feld leer ist,
   kann **jeder Rechner im LAN** dem Roboter Befehle senden, auch wenn
   `device_ip` gesetzt ist. Erlaubt sind IPs und Netze, getrennt durch Komma oder
   Leerzeichen; `device_ip` gilt automatisch mit. Ohne Tasshack-Integration
   (Modus A und C) genügt die IP des Roboters. Für Modus B zusätzlich die Adresse
   eintragen, mit der Home Assistant ankommt. Steht sie nicht im Feld, nennt das
   Log sie in der Zeile „abgewiesen (nicht in allowed_clients)“.

4. **Starten** → Logs beobachten:
   ```
   MQTT-Broker lauscht auf :19973 (TLS)
   Web-UI auf :8099
   HTTPS-Upload auf :8443
   ```

> Manuell (ohne Repository): Ordner `dreame_local` nach
> `/addons/dreame_local/` kopieren, dann Store neu laden.

---

## 4. DNS-Rewrite (der wichtigste Schritt)

Der Roboter fragt `{shard}.mt.{region}.iot.dreame.tech` ab (bei mir
`10000.mt.eu.iot.dreame.tech`). Diese Namen müssen auf die HA-IP zeigen.

**AdGuard Home** → Filter → **DNS rewrites** → Eintrag hinzufügen:

```
*.mt.eu.iot.dreame.tech      ->  10.10.48.10
```

**Pi-hole** → Local DNS → DNS Records: gleicher Eintrag.
**Fritzbox/Router** ohne Wildcard: exakt `10000.mt.eu.iot.dreame.tech`
eintragen (den Shard-Namen bekommst du aus der Cloud, Feld `bindDomain`).

> ⚠️ Für Modus B muss `eu.iot.dreame.tech` auf den HA-Host zeigen (API und
> Karten-Downloads). **Nicht** umleiten: `dreame-eu.iot.dreame.tech`,
> `oss.iot.dreame.tech`, `*.dreame.tech` — sonst brechen OTA/CDN.

Prüfen:

```bash
dig +short 10000.mt.eu.iot.dreame.tech @10.10.48.3
# muss die HA-IP liefern
```

---

## 5. Roboter umstellen

1. Roboter **stromlos** machen (1–2 s warten) und wieder einschalten.
2. Im Add-on-Log erscheint nach ~1 Minute:
   ```
   CONNECT device_909669328 user=909669328
   Roboter verbunden: did=909669328
   SUBSCRIBE /ctrl/909669328/
   ```
3. In Home Assistant erscheint das Gerät **„Dreame"** mit Vacuum, Sensoren,
   Selects und Buttons.

---

## 6. Entitäten in Home Assistant (Modus A)

| Entität | Typ | Funktion |
|---|---|---|
| Vacuum | `vacuum` | Start, Stop, Pause, Zur Basis, Finden, Akku |
| Batterie | `sensor` | % |
| Status / Fehler | `sensor` | z. B. `CHARGING_COMPLETED`, Fehlertext |
| Fläche / Reinigungszeit | `sensor` | letzter Lauf |
| Hauptbürste / Seitenbürste / Filter / Sensor | `sensor` | Reststand in % |
| Gesamtfläche / -zeit / Reinigungen | `sensor` | Lebenszeit |
| Saugstufe / Wassermenge / Modus | `select` | direkt schaltbar |
| Finden / Absaugen / Mopp waschen | `button` | Aktionen |
| `props` (Attribut am Vacuum) | Attribute | alle nicht-leeren Properties |

### Modus C: Valetudo-kompatibles MQTT (`mqtt_mode: valetudo`)

Mit `mqtt_host` (z. B. `core-mosquitto`) und `mqtt_mode: valetudo` spricht das
Add-on das offene **Valetudo-MQTT-Protokoll** unter
`<valetudo_topic_prefix>/<valetudo_identifier>/...` — ohne HACS, ohne
Tasshack-Integration und ohne `dreame_local_ca`-Bridge:

- **Live-Karte** als `camera.valetudo_<id>_map_data` (`MapData/map-data-hass`,
  PNG mit eingebettetem `zTXt`-Chunk `ValetudoMap` v2) + Raumliste als
  `sensor.valetudo_<id>_map_segments` (`MapData/segments`)
- **Raum- und Zonenreinigung** über `MapSegmentationCapability/clean/set` und
  `ZoneCleaningCapability/start/set`
- **Steuerung & Status**: `vacuum`, `dock_status`, `status_flag`, `error`,
  `battery_level`, `fan`/`water`/`mode`-Selects, `carpet_mode`/`lock_keys`-Schalter,
  Statistiken (cm²/s) sowie Verbrauchsmittel (min) inkl. Reset-Buttons
- **Station**: Frisch- und Schmutzwassertank, Staubbeutel und Reinigungsmittel als
  `sensor.valetudo_<id>_<teil>_dock_component` (`ok`, `missing`, `empty`, `full`)
- **Einstellungen**: Lautstärke, Hindernisvermeidung, Ruhezeit (an/aus, Beginn, Ende),
  automatische Mopptrocknung und Trocknungsdauer. Ruhezeit und Trocknung bietet
  Valetudo selbst nicht über MQTT an, ihre Topics gibt es nur hier.

Station und Einstellungen erscheinen erst, wenn der Roboter den jeweiligen Wert meldet.

**Karten-Cards:** Die *Valetudo Map Card* (HACS) zeichnet Räume, Wände und
Fahrspur direkt aus dem Kamerabild. Sie zeigt nur an, Räume antippen geht damit
nicht:

```yaml
type: custom:valetudo-map-card
vacuum: valetudo_<id>
```

Die *Xiaomi Vacuum Map Card* verwendet für Räume und Zonen dasselbe Befehlsformat,
ist mit Modus C aber **nicht getestet**. Räume und Kalibrierung müssen dort von Hand
eingetragen werden, und das reine Kamerabild zeigt weder Roboter noch Spur.

**CleanGenius** bestimmt Reinigungsart, Saugstufe und Wassermenge selbst, solange
es an ist. Wer den `mode`-Select umstellt, schaltet CleanGenius deshalb ab; zurück
geht es über `select.valetudo_<id>_cleangenius`.

`<id>` ist `valetudo_identifier` in Kleinbuchstaben. Die Entity-IDs gelten für neu
angelegte Entitäten ab Home Assistant 2025.10; bereits vorhandene behalten ihren Namen.

> Für die Karte reicht `lan_ip` (Upload-Port `19980`/`8443`); die
> API-Emulation auf Port `13267` und `eu.iot.dreame.tech`-DNS-Rewrites werden
> im Modus C nicht benötigt.

---

## 7. Web-UI und REST

Über das Add-on-Panel (Ingress) oder `http://<HA-IP>:8099`:

```
GET  /api/state
POST /api/command   {"action":"start"}
POST /api/command   {"set":"SUCTION_LEVEL","value":"turbo"}
POST /api/command   {"method":"get_properties","params":[{"did":"…","siid":3,"piid":1}]}
GET  /health                 (200, solange der Broker läuft; für den Watchdog)
PUT  /upload/<name>          (für den Roboter, HTTPS auf 8443)
```

### Karte & Räume (Web-UI)

Das Add-on-Panel → **Karte & Räume** (oder `/rooms`) ist der vollständige
Kartenbereich, unabhängig von der HA-Karte:

- Live-Karte mit Roboterposition, gefahrener Spur, Räumen und Raumfarben
- Räume auswählen, **umbenennen**, **zusammenführen**, per Linie **teilen**
  und **reinigen**
- **Zonen**: Sperrzonen, Wisch-Verbote, virtuelle Wände und Reinigungszonen
  aufziehen, speichern und eine Zonenreinigung starten
- **Karte anfordern**, **Karte sichern** und **Schnellkartierung**
- Start/Pause/Stop, Saugstufe, Wassermenge und Modus auf der Hauptseite

Die Raum-/Zonenbefehle nutzen dieselbe `UPDATE_MAP_DATA`-Action
(`siid 6, aiid 2`) wie die Dreame-Integration. Die HA-Karte ist damit für
die Kartenbearbeitung nicht mehr erforderlich.

Für die HA-Integration liefert das Add-on den Kartenframe im
`frame_map`-Format aus (`fsm=1`, Segment-IDs erhalten). Dadurch erscheinen
die Räume in `camera.*_map`, ohne dass `map.py` der Integration gepatcht
werden muss.

---

## 8. Fehlerbehebung

| Symptom | Ursache / Lösung |
|---|---|
| Add-on beendet sich sofort | „MQTT-Broker kann Port 19973 nicht oeffnen“ im Log: Der Port ist belegt, z. B. durch eine zweite Instanz des Add-ons → diese stoppen, Add-on neu starten |
| „abgewiesen (nicht in allowed_clients)“ im Log | Die genannte Adresse fehlt in `allowed_clients` → eintragen, falls sie zugreifen soll |
| Roboter verbindet nicht | DNS-Rewrite prüfen (`dig`), Port 19973 in der Firewall, `lan_ip` korrekt |
| „Roboter verbunden" von falscher IP | Ein Testclient nutzt `device_<did>`; `device_ip` auf die echte Roboter-IP setzen und den Testclient stoppen. Der Broker wirft die alte Session bei gleicher Client-ID raus |
| `TLS handshake failed` im Log | falsches Zertifikat in `app/certs/` (muss die Dreame-Kette sein) |
| `Login failed: certificate verify failed` ... `CN=client` in HA | Zuerst prüfen, ob **Dreame Local CA** als Integration eingerichtet ist (`grep -o '"domain": "dreame_local_ca"' /config/.storage/core.config_entries`). Sonst `install-bridge.sh` ausführen, `ha core restart`, Integration hinzufügen. Fallback: `install-ca.sh` (nicht System-Trust-Store!) |
| `Device client connection failed: 4` (Tasshack ≥ 2.0.5) | HTTPDNS umgeht den DNS-Rewrite: Bridge ≥ 1.1.0 installieren (`install-bridge.sh`, `ha core restart`) oder `223.5.5.5`/`223.6.6.6` TCP 443 sperren; Rewrite für `app.mt.eu.iot.dreame.tech` prüfen |
| Roboterposition in HA springt nur alle ~15 s | Ab 0.9.13 schließen weitergeleitete P-Frames an die Karte der Integration an; Add-on aktualisieren |
| Keine Entitäten in HA | Mosquitto/MQTT-Integration prüfen, `discovery_prefix` = `homeassistant` |
| Roboter „offline" in der Dreame-App | **normal** im lokalen Betrieb |
| Karte fehlt | Uploads landen in `/data/uploads`; Diagnose: `/api/diagnostics` → `uploads`, `presigned_urls`, `upload`. Der Roboter holt neue Upload-URLs nur etwa stündlich bzw. nach Neustart/Kartenänderung – nach einem Add-on-Update einmal Roboter neu starten oder kurz reinigen lassen |
| `GET /files/...` 404 | Datei wurde noch nie hochgeladen (kein Upload in `events`) oder der Roboter nutzt eine alte URL aus dem Cache (30 min) |
| Zurück zur Cloud | DNS-Rewrite löschen, Roboter neu starten |

---

## 9. Wie es funktioniert

```
                     ┌──────────── Add-on ────────────┐
Roboter ─TLS/MQTT───►│ :19973 Broker                 │
                     │    │                           │
                     │    ├─ Device-Layer (siid/piid) │
                     │    ├─ :13267 Dreame-API-Emu ───┼──► Tasshack-Integration (HA)
                     │    ├─ MQTT-Discovery ──────────┼──► HA-Entitäten (Modus A)
                     │    └─ :8099 Web-UI / REST      │
                     └────────────────────────────────┘
```

- Der Roboter meldet sich als `device_<did>` an, abonniert
  `/ctrl/<did>/` und `/result/<did>/` und publiziert Status auf
  `/status/<did>/<uid>/<model>/<region>/`.
- Das Add-on beantwortet `local.query_time` und
  `_sync.gen_*presigned_url` (Upload-URLs auf sich selbst) und schickt
  Kommandos als `/ctrl/`-Envelopes (`action`, `set_properties`,
  `get_properties`).
- Die TLS-Kette stammt aus der Dreame-App und wird vom Roboter
  akzeptiert (er prüft die Kette, nicht den Hostnamen).

Mehr Hintergrund, Messungen und die Reverse-Engineering-Notizen:
[`docs/FINDINGS.md`](docs/FINDINGS.md).
Dokumentation zur lokalen Kamera (100-%-Offline-Fotos/MJPEG/MP4 sowie
optionales 30-fps-Hybrid-RTMP/MediaMTX für Modelle wie den L20 Ultra):
[`docs/CAMERA.md`](docs/CAMERA.md).

---

## 10. Sicherheit und Grenzen

- Der Broker akzeptiert **jede** Authentifizierung. Nur in einem
  vertrauenswürdigen LAN/VLAN betreiben, **nicht** ins Internet öffnen.
- `dreame_local/app/certs/server.key` ist ein Schlüssel aus der
  Dreame-App. Nicht weitergeben, nicht in öffentliche Repos stellen.
- Solange der Roboter lokal läuft: kein Fernzugriff, keine App-Karte,
  kein OTA über die App.
- Zeitpläne/DND werden nicht verwaltet. Karten werden im Add-on-WebUI
  gerendert und bearbeitet; die HA-Karte bleibt optional.
- Kein offizielles Dreame-Produkt, keine Garantie. Nutzung auf eigene
  Gefahr, nur für eigene Geräte.

---

## 11. Repository-Struktur

```
.
├── repository.yaml          # macht das Repo zum HA-Add-on-Repository
├── dreame_local/            # das Add-on
│   ├── config.yaml
│   ├── Dockerfile
│   ├── run.sh
│   ├── requirements.txt
│   └── app/                 # Broker, Protokoll, HA-Bridge, Web-UI, Mapping
├── docs/FINDINGS.md         # Reverse-Engineering-Notizen
├── docs/CAMERA.md           # Lokale Kamera (Offline-Fotos/MJPEG & Hybrid-RTMP)
└── tools/                   # Forschungs-Skripte (Capture, eMudhra, MQTT-Observer)
```

## 12. Entwicklung ohne HA

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r dreame_local/requirements.txt
DEVICE_DID=909669328 DEVICE_UID=VB847569 DEVICE_MODEL=dreame.vacuum.r2469a \
REGION=eu LAN_IP=<deine-ip> DATA_DIR=./data \
python dreame_local/app/main.py
```

Ohne `MQTT_HOST` startet nur Broker + Web-UI (Port 8099), ohne Discovery.

---

## English Installation Guide

This guide installs **Dreame Local Cloud** as a Home Assistant add-on and
moves a Dreame robot (for example the L10s Ultra Gen 2, `dreame.vacuum.r2469a`)
from the Dreame cloud to the local add-on. The existing **Dreame Vacuum**
integration (Tasshack) and its map cards keep working against the local API
(Mode B, recommended).

> Tested with add-on **0.3.18+**. That version includes the local map fallback,
> live robot position and the persisted cleaning trail.

### 1. Requirements

| Item | Why |
|---|---|
| Home Assistant OS or Supervised | Required for add-ons |
| HACS + **Dreame Vacuum** (Tasshack) | Entities, map and map cards (Mode B) |
| Mosquitto + MQTT integration | Only for the optional Mode A (discovery) |
| AdGuard Home, Pi-hole or a router with DNS rewrites | The robot must resolve the local add-on |
| Robot already paired with the Dreame app | Pairing and certificates stay as they are |
| Add-on certificates in `dreame_local/app/certs/` | Already included; keep them private |

### 2. Ports

| Port | Purpose |
|---|---|
| `19973/tcp` | MQTT over TLS for the robot (DNS rewrite target) |
| `13267/tcp` | Dreame API emulation (DNS rewrite target for the integration) |
| `8443/tcp` | HTTPS upload endpoint for map/log files |
| `8099/tcp` | Web UI, diagnostics and REST API |

Open `19973`, `13267` and `8443` from the robot/integration VLAN to the HA
host. Do **not** expose any of these ports to the internet.

### 3. Install the add-on

1. In Home Assistant open **Settings → Add-ons → Add-on Store**.
2. Open the three-dot menu (⋮) → **Repositories**.
3. Add `https://github.com/dwyschka/Dreame-local` and confirm.
4. Reload the store, open **Dreame Local Cloud** and click **Install**.
5. Open the **Configuration** tab and paste the configuration below, then
   start the add-on.

```yaml
device_did: ""                        # empty = auto-detect on connect
device_uid: ""                        # empty = auto-detect (dev_start)
device_model: "dreame.vacuum.r2469a"
region: "eu"
device_name: "Dreame"
mqtt_host: ""                         # empty = no discovery duplicates (Mode B)
mqtt_port: 1883
mqtt_username: ""
mqtt_password: ""
discovery_prefix: "homeassistant"
lan_ip: "192.168.1.10"                # HA host IP reachable by the robot
upload_host: ""                       # optional: e.g. eu.iot.dreame.tech instead of lan_ip
device_ip: ""                         # optional: only this robot IP may use device_<did>
allowed_clients: ""                   # recommended: only these IPs/networks may connect
mac: ""                               # optional
broker_port: 19973
api_port: 13267
api_cert: ""                         # optional: overrides the auto-generated API certificate (path inside the add-on or inline PEM)
api_key: ""                          # optional: matching key
web_port: 8099
upload_port: 8443
log_level: "info"
```

Notes:

- `lan_ip` is the HA host IP that the robot can reach (normally the LAN IP of
  the HA OS VM/host).
- `upload_host` only changes the host in the presigned upload URLs; the port
  stays `upload_port`. Some firmware rejects IP-based URLs. In that case set
  `upload_host: eu.iot.dreame.tech` and make that name resolve to the HA host.
- `device_ip` is optional. Leave it empty unless you need to lock the robot
  session to one IP. The broker also performs an MQTT session takeover when the
  same client ID reconnects.
- `allowed_clients` limits who may use the broker, the API and the map upload.
  While it is empty, **any machine in the LAN** can send commands to the robot,
  even with `device_ip` set. List IPs or networks separated by commas or spaces;
  `device_ip` is included automatically. In modes A and C the robot's IP is
  enough. Mode B also needs the address Home Assistant connects from; the log
  names it in the line "abgewiesen (nicht in allowed_clients)".
- `device_did`/`device_uid` can stay empty. Set them if auto-detection is not
  desired.
- `mqtt_host` stays empty for Mode B. Set it only for the optional Mode A.

After start, the log should contain:

```text
MQTT-Broker lauscht auf :19973 (TLS)
Web-UI auf :8099
HTTPS-Upload auf :8443
Dreame-API-Emulation auf :13267 (HTTPS)
```

### 4. DNS rewrites (most important step)

The robot resolves its MQTT broker and the API through DNS. Point these names
to the HA host:

```text
eu.iot.dreame.tech          ->  <HA-IP>
*.mt.eu.iot.dreame.tech     ->  <HA-IP>
```

If your DNS server has no wildcard support, add the exact broker name from the
robot's `bindDomain`, usually:

```text
10000.mt.eu.iot.dreame.tech ->  <HA-IP>
```

**Do not rewrite** `dreame-eu.iot.dreame.tech`, `oss.iot.dreame.tech` or
`*.dreame.tech`; these are used for OTA/CDN and must keep resolving to the real
cloud. `eu.iot.dreame.tech` is required locally for the API and map download
URLs in Mode B.

Verify from a client in the robot/integration VLAN:

```bash
dig +short eu.iot.dreame.tech
dig +short 10000.mt.eu.iot.dreame.tech
```

Both must return the HA IP.

### 5. Start the robot against the add-on

1. Power-cycle the robot completely (switch it off, wait a few seconds, switch
   it on).
2. Wait 30–90 seconds.
3. In the add-on log you should see:

```text
CONNECT device_<did> user=<uid> von ('<robot-ip>', ...)
Roboter verbunden: did=<did>
SUBSCRIBE /ctrl/<did>/
SUBSCRIBE /result/<did>/
```

If you see `mqtt_reject`, the connecting IP does not match `device_ip`. If a
test client uses the robot credentials, set `device_ip` to the real robot IP
and stop the test client.

### 6. Home Assistant integration (Mode B)

1. Install **Dreame Vacuum** (Tasshack) through HACS if it is not installed.
2. Open **Settings → Devices & Services → Add Integration → Dreame Vacuum**.
3. Select account type **Dreame Home**, country/region `eu`.
4. Username and password can be arbitrary values; the local add-on accepts
   them. Use the same values consistently.
5. The integration receives the local `bindDomain` (`<HA-IP>:19973`) and
   connects to the add-on through the DNS rewrites.
6. Keep `mqtt_host` empty in the add-on to avoid duplicate discovery entities.

The existing vacuum entity, sensors, map camera and map cards keep working.
Reload the integration after an add-on update.

> **API TLS certificate (required for Mode B):** the integration verifies TLS
> for `eu.iot.dreame.tech:13267` (CA + SAN). The add-on's robot certificate
> (`CN=client`) fails this check with
> `Login failed: certificate verify failed ... CN=client`. On first start the
> add-on auto-generates a local CA + leaf with `SAN=DNS:eu.iot.dreame.tech`
> under `/data/certs/` and serves it on port 13267 only.
>
> **The integration (Tasshack ≥ 2.0.3) uses its own TLS stack and trusts only
> `certifi`.** The HA Core system trust store (`update-ca-certificates`) and
> `SSL_CERT_FILE` are ignored, so installing the CA there does not fix the
> login. The CA must be appended to the `certifi/cacert.pem` of the
> `homeassistant` container. The add-on exports it to
> `/share/dreame-local-ca.pem` and also serves it at
> `http://<HA-IP>:19980/ca.pem`.
>
> **Persistent (recommended):** run once in the Terminal/SSH add-on
> (protection mode may stay **on**):
>
> ```bash
> curl -fsSL http://<HA-IP>:19980/install-bridge.sh -o /tmp/install-bridge.sh
> bash /tmp/install-bridge.sh
> ha core restart
> ```
>
> The script installs `dreame_local_ca` to
> `/config/custom_components/dreame_local_ca`. Then add the **Dreame Local CA**
> integration once. It re-appends the CA to `certifi` on every HA start and
> reloads `dreame_vacuum`, so no script is needed after HA Core updates.
> Manual alternative: copy `dreame_local/app/dreame_local_ca` from the repo.
>
> **One-shot fallback:** on the HA OS host (Terminal/SSH add-on, protection
> **off**):
>
> ```bash
> curl -fsSL http://<HA-IP>:19980/install-ca.sh -o /tmp/install-ca.sh
> bash /tmp/install-ca.sh
> ha core restart
> ```
>
> The fallback must be repeated after every HA Core update. Override
> `api_cert`/`api_key` if needed; `tools/gen_local_api_cert.sh` generates a
> custom CA manually, but that CA must also be added to `certifi`.
>
> **Tasshack ≥ 2.0.5 (HTTPDNS):** the integration now resolves
> `app.mt.<region>.iot.dreame.tech` via HTTPDNS (`https://223.6.6.6/resolve`)
> instead of system DNS, bypassing the DNS rewrite
> (`Device client connection failed: 4`). If that lookup fails it falls back
> to system DNS. Bridge 1.1.0+ blocks only these HTTPDNS requests inside the
> integration's protocol module at runtime (no file patch, survives HACS
> updates; re-run `install-bridge.sh` + `ha core restart` to update the
> bridge). Without the bridge, block outbound TCP 443 from the HA host to
> `223.5.5.5` and `223.6.6.6` on your router. Either way
> `*.mt.<region>.iot.dreame.tech` must resolve to the HA IP.

### 7. Map, live position and trail

The map is served by the add-on through the Dreame API emulation. With 0.3.18:

- The add-on answers `REQUEST_MAP` and `getDeviceData` with a full I-frame.
- The current robot position is taken from the live P-frames.
- The cleaning trail is accumulated, shown on the map and persisted in
  `/data/map_path.txt`.
- A new cleaning (`START`) clears the old trail.
- Since 0.9.13 the live P-frames forwarded over MQTT always continue the
  frame the integration last received (map ID and frame ID). If they do not
  fit, they are sent as position-only updates (robot position, trail,
  timestamp, no pixel delta), so the robot moves in HA as smoothly as in the
  add-on Web UI instead of jumping every ~15 s.

### 7a. Map & room management in the add-on Web UI

Open the add-on panel → **Karte & Räume** (or `/rooms`). This is the complete
map workspace and does not need the Home Assistant map card:

- live map with robot position, cleaning trail, room areas and colors
- select rooms, **rename**, **merge**, **split** by drawing a line, and
  **clean** selected rooms
- **zones**: draw no-go areas, no-mopping areas, virtual walls and cleaning
  zones; save them and start a zone cleaning
- **request map**, **back up map** and **fast mapping**
- start/pause/stop, suction, water volume and cleaning mode on the main page

The map edit commands use the same `UPDATE_MAP_DATA` action
(`siid 6, aiid 2`) as the Dreame integration.

For the Home Assistant integration, the add-on serves the map frame in
`frame_map` format (`fsm=1`, segment IDs preserved). Rooms therefore appear
in `camera.*_map` without patching the integration's `map.py`.

If the map is empty:

1. Open the add-on Web UI (`http://<HA-IP>:8099`) and use **Karte prüfen**.
2. Check `/api/diagnostics` for `uploads`, `presigned_urls` and `upload`.
3. Confirm that the robot can reach `8443` and that `upload_host`/`upload_port`
   are correct.
4. Trigger a short cleaning or power-cycle the robot so it requests fresh
   presigned URLs.
5. Reload the integration.

The map room colors are a renderer/color-scheme detail: the imported cloud map
does not contain the app's per-room color indexes, so the integration may use
its first palette color for all rooms. Change the integration's color scheme or
enrich the map with color indexes if you need the exact cloud colors.

### 8. Verify

- Add-on Web UI: `http://<HA-IP>:8099`
  - Clients list shows `device_<did>` and `p_...` (the integration).
  - State shows the robot as online.
- Log: `CONNECT`, `SUBSCRIBE`, `presigned_urls`, `upload`.
- Home Assistant: vacuum entity, map camera and map card are available.

Useful REST calls:

```text
GET  http://<HA-IP>:8099/api/state
GET  http://<HA-IP>:8099/api/diagnostics
GET  http://<HA-IP>:8099/api/mapcheck
GET  http://<HA-IP>:8099/api/camera/snapshot.jpg
GET  http://<HA-IP>:8099/api/camera/mjpeg?fps=2
POST http://<HA-IP>:8099/api/command   {"action":"start"}
```

For camera-equipped models (tested on the L20 Ultra, `dreame.vacuum.r2253c`),
see [`docs/CAMERA.md`](docs/CAMERA.md) for 100 % offline snapshots/MJPEG/MP4
and optional local 30 fps LinkVisual/MediaMTX streaming.

### 9. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Add-on does not start | Port `19973`/`13267`/`8443` already in use; stop the old test broker/container |
| Robot does not connect | Check DNS rewrites, port `19973` and the firewall; verify `lan_ip` |
| `mqtt_reject` in the log | `device_ip` does not match the robot; correct it or clear it |
| Robot connects from the wrong IP | A test client is using `device_<did>`; stop it and/or set `device_ip` |
| `TLS handshake failed` | Wrong certificate in `app/certs/`; use the Dreame chain from the app |
| `Login failed: certificate verify failed` ... `CN=client` in HA logs | First check that **Dreame Local CA** is set up (`grep -o '"domain": "dreame_local_ca"' /config/.storage/core.config_entries`). Otherwise run `install-bridge.sh`, `ha core restart`, add the integration. Fallback: `install-ca.sh` (not the system trust store) |
| No integration entities | Check HACS integration, DNS for `eu.iot.dreame.tech`, and reload the integration |
| Map empty / `GET /files/...` 404 | No upload yet or stale URL; check `8443`, `upload_host`, `uploads` and power-cycle the robot |
| `Device client connection failed: 4` (Tasshack ≥ 2.0.5) | HTTPDNS bypasses the DNS rewrite: install bridge 1.1.0+ or block `223.5.5.5`/`223.6.6.6` TCP 443 |
| Robot position in HA only jumps every ~15 s | Update to 0.9.13+ |
| Map has no trail | Update to 0.3.18+, trigger a cleaning; the trail is persisted per run |
| Robot offline in the Dreame app | Expected in local mode |
| Return to the cloud | Remove the DNS rewrites and power-cycle the robot |

### 10. Security

- The broker accepts any authentication. Set `allowed_clients` and run it only in
  a trusted LAN/VLAN.
- Never expose ports `19973`, `13267`, `8443` or `8099` to the internet.
- `dreame_local/app/certs/server.key` is a key extracted from the Dreame app.
  Keep it private and never publish it in a public repository.
- Local mode means no remote access, no cloud map in the Dreame app and no OTA
  through the app.
- This is not an official Dreame product. Use it at your own risk and only with
  your own robot.

### 11. Optional Mode A (MQTT discovery) & Mode C (Valetudo MQTT)

Set `mqtt_host` to the Mosquitto host, configure `mqtt_username`/
`mqtt_password`, and keep `discovery_prefix: homeassistant`.

- **`mqtt_mode: default` (Mode A):** publishes slim `dreame_local` vacuum,
  sensors, selects and buttons via MQTT discovery. No HACS integration required.
- **`mqtt_mode: valetudo` (Mode C):** publishes the open **Valetudo MQTT**
  schema under `<valetudo_topic_prefix>/<valetudo_identifier>/...`, including
  the live map camera (`MapData/map-data-hass` PNG with `zTXt` `ValetudoMap`),
  room segments (`MapData/segments`), room & zone cleaning
  (`MapSegmentationCapability`, `ZoneCleaningCapability`), dock status,
  statistics and consumable reset buttons — no HACS, no Tasshack integration,
  and no CA bridge required. Dock components (water tanks, dust bag, detergent),
  speaker volume, obstacle avoidance, do not disturb and mop drying appear once the
  robot reports them. Valetudo itself has no MQTT topics for do not disturb and mop
  drying; those are specific to this add-on.

**Map cards:** the *Valetudo Map Card* (HACS, `vacuum: valetudo_<id>`) draws rooms,
walls and the path straight from the camera image; it is display-only. The *Xiaomi
Vacuum Map Card* uses the same command format for rooms and zones but is **untested**
with Mode C: rooms and calibration have to be entered by hand, and the plain camera
image shows neither the robot nor its path.

While CleanGenius is on it decides mode, suction and water itself. Changing the
`mode` select therefore turns CleanGenius off; `select.valetudo_<id>_cleangenius`
turns it back on.

Entity IDs are `<domain>.valetudo_<id>_...` (`<id>` = `valetudo_identifier` in
lower case) for newly created entities on Home Assistant 2025.10 or later; existing
entities keep their name.

Modes A and C exclude each other (`mqtt_mode`). Do not run either together with
Mode B unless you want duplicate entities.

### 12. Development without Home Assistant

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r dreame_local/requirements.txt
DEVICE_DID=909669328 DEVICE_UID=VB847569 DEVICE_MODEL=dreame.vacuum.r2469a \
REGION=eu LAN_IP=<your-ip> DATA_DIR=./data \
python dreame_local/app/main.py
```

Without `MQTT_HOST`, only the broker, API and Web UI (port 8099) start.
