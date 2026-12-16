# DartVision – Aufbau und Inbetriebnahme

## 1. Einkaufsliste

| Teil | Empfehlung | Hinweis |
|---|---|---|
| 2× Kamera | **Freenove ESP32-S3-WROOM CAM** mit **OV5640** (oder XIAO ESP32S3 Sense mit OV5640-Modul) | Wichtig: ESP32-**S3** mit **8 MB PSRAM**. OV2640 geht auch, ist aber deutlich unschärfer. |
| Weitwinkel-Objektiv | OV5640 mit ca. 66–120° Bildwinkel | Die Linsenverzeichnung wird seit 0.2 automatisch bestimmt und korrigiert. Echte Fischaugen (160°) trotzdem meiden: Am Bildrand wird das Board zu klein. |
| Licht | LED-Ring um die Scheibe (z. B. 3×120°-Segmente, neutralweiß) | **Das Wichtigste für zuverlässige Erkennung.** Kein flackerndes Licht und kein Tageslicht, das direkt auf die Scheibe fällt. |
| Stromversorgung | 5-V-USB-Netzteil (≥ 1 A pro Kamera) oder ein Netzteil mit Verteiler | Lange, dünne USB-Kabel verursachen Spannungsabfall und damit Neustarts. |
| Halterung | 3D-Druck oder Alu-Winkel am LED-Ring bzw. Surround | Die Kameras dürfen sich beim Treffer nicht bewegen. |

## 2. Montage der Kameras

```
               20
          ┌─────────┐
        ╱             ╲
       │    Scheibe    │
        ╲             ╱
          └─────────┘
     Kam B ●       ● Kam A        (ca. 7:30 und 4:30 Uhr, also 90° versetzt)
```

* **Position:** unterhalb der Scheibe bei etwa 4:30 und 7:30 Uhr, rund 30–35 cm vom Bullseye entfernt.
  Der Winkel zwischen beiden Kameras (von der Mitte aus gesehen) sollte **70–110°** betragen. Daraus wird die Treffer-Position trianguliert.
* **Abstand vor der Scheibe:** 5–10 cm. Die Kamera schaut flach über die Scheibe und zielt auf die Mitte.
  So stehen die Darts im Bild deutlich nach oben aus dem Board heraus.
* **Bildausschnitt:** Die gesamte Scheibe bis zum Doppelring muss sichtbar sein, plus etwas Platz darüber für die Darts.
  Im Tab *Kameras* gibt es ein Livebild zum Ausrichten.
* **Schärfe:** Das OV5640-Objektiv lässt sich mit einer Zange drehen (vorher den Kleber vorsichtig lösen).
  Auf den Bereich zwischen Bull und Triple-Ring scharf stellen.
* **Nicht** genau gegenüber zueinander montieren (180°), sonst schneiden sich die Sichtlinien zu flach.

## 3. Firmware flashen (Arduino IDE / Sketchforge)

1. Board-Paket **esp32 von Espressif** (Version 3.x) installieren.
2. Den Ordner `firmware/DartCam` öffnen und in `config.h` eintragen:
   * `WIFI_SSID` und `WIFI_PASSWORD`
   * `CAMERA_ID` – `"a"` für die erste und `"b"` für die zweite Kamera
   * das Kameramodell (`CAMERA_MODEL_FREENOVE_S3` oder `CAMERA_MODEL_XIAO_S3_SENSE`)
3. Board-Einstellungen:
   * Freenove bzw. generisches „ESP32-S3-CAM“ (zwei USB-C-Buchsen): **ESP32S3 Dev Module**, PSRAM **OPI PSRAM**,
     Flash **8 MB**, Partition **8M with spiffs (3MB APP/1.5MB SPIFFS)**.
     Angeschlossen über die mit **TTL** beschriftete Buchse: USB CDC On Boot **Disabled**.
     Klappt das Hochladen nicht, **BOOT** gedrückt halten, kurz **RST** drücken, BOOT loslassen.
     Hat das Modul einen kleinen Antennenstecker (IPEX), die mitgelieferte Antenne anschließen.
   * XIAO: **XIAO_ESP32S3**, PSRAM **OPI PSRAM**
   * Klassische ESP32-CAM (AI-Thinker, OV2640, meist mit ESP32-CAM-MB-USB-Platine): **AI Thinker ESP32-CAM**,
     in `config.h` `CAMERA_MODEL_AI_THINKER` aktivieren. Funktioniert, ist aber deutlich unschärfer als OV5640.
4. Hochladen und den seriellen Monitor (115200 Baud) öffnen. Die Kamera meldet ihre IP-Adresse.
5. Spätere Updates gehen auch über WLAN (OTA): Im Port-Menü erscheint `dartcam-a`.
6. Im Router eine **feste IP** für jede Kamera reservieren.

Kontrolle im Browser: `http://<kamera-ip>/` zeigt ein Vorschaubild und den Status.

## 4. DartVision auf Umbrel installieren

### Variante A: Community App Store (empfohlen)

1. Code auf GitHub hochladen, z. B. als Repository `dartvision`.
   Beim Pushen eines Tags `v0.1.0` baut GitHub Actions automatisch das Docker-Image für den Pi
   (`ghcr.io/joelgoerzen/dartvision:0.1.0`). Danach in GitHub unter *Packages* das Paket auf **public** stellen.
2. Den Inhalt von `umbrel-store/` in ein **eigenes** Repository legen (z. B. `dartvision-umbrel-store`).
   In `docker-compose.yml` und `umbrel-app.yml` dabei `joelgoerzen` durch den eigenen GitHub-Namen ersetzen.
3. In Umbrel: *App Store → ⋯ → Community App Stores* → URL des Store-Repositorys hinzufügen → **DartVision** installieren.
4. Öffnen: `http://umbrel.local:8091`

### Variante B: direkt mit Docker

```bash
ssh umbrel@umbrel.local
git clone https://github.com/joelgoerzen/dartvision.git && cd dartvision
docker compose up -d --build        # → http://umbrel.local:8091
```

## 5. Einrichtung in der App

1. **Kameras**: Kameras mit ihren IP-Adressen eintragen. Beide sollten nach wenigen Sekunden *online* sein.
2. **Licht an**, kurz warten, dann bei jeder Kamera *Bildeinstellungen → Belichtung & Weißabgleich fixieren*.
   Ohne Fixierung regelt die Kamera nach jedem Wurf leicht nach, was falsche Bewegungen erzeugt.
   **Bildausschnitt** (nur OV5640, Firmware ab 1.1.0): *Bildeinstellungen → Bildausschnitt → Einstellen* zeigt das ganze
   Sensorbild. Den Rahmen um die Scheibe ziehen (etwas Rand lassen) und *Übernehmen*. Die Kamera liest dann nur diesen
   Teil des Sensors aus und überträgt nur ihn. Das spart WLAN-Bandbreite, die du in eine bessere JPEG-Qualität
   oder mehr Bilder pro Sekunde stecken kannst. *100 %* nutzt die volle Sensorschärfe, *50 %* halbiert die Bildgröße
   (2×2-Binning, rauschärmer). Während der Auswahl pausiert die Erkennung. Danach die Kamera **neu kalibrieren**,
   bis dahin zeigt der Tab *Kameras* einen Hinweis.
3. **Kalibrieren**: Für jede Kamera die angezeigten Punkte antippen (Außenkante Doppelring an den Drähten 20|1, 6|10, 3|19, 11|14
   und gern 2–3 weitere). Beim Ziehen eines Punkts erscheint eine Lupe. Das grüne Gitter muss danach genau auf der Scheibe liegen.
   Werte unter 1,5 px mittlerer Abweichung sind gut.
   Beim **Speichern** richtet DartVision das Board-Modell automatisch an hunderten Ring- und Segmentkanten aus
   (*Auto-Feinjustierung*). Das gleicht ungenaue Klicks aus und bestimmt die Linsenverzeichnung. Board dafür leer lassen
   und gut ausleuchten. Unter dem Bild erscheint z. B. „✓ Auto-Feinjustierung: 740 Kantenpunkte, 0,6 px, Verzeichnung k1=-0,28“.
   Später lässt sich das mit **Feinjustieren** jederzeit wiederholen.
4. Board leer lassen. Nach dem Speichern wird automatisch ein **Referenzbild** aufgenommen.
5. Spiel starten und werfen.

## 6. Ablauf beim Spielen

* Nach jedem Wurf wartet das System, bis das Board ca. 0,5 s still ist. Dann vergleicht es das Bild mit dem Zustand vorher.
* Nach 3 Darts (oder einem Bust) erscheint *Darts ziehen*. Sobald das Board wieder leer ist, ist der nächste Spieler dran.
  Ist ein Dart danebengegangen, einfach ziehen: Fehlende Darts zählen als Miss.
* Falsch erkannt? Den Dart antippen und korrigieren. Gelb umrandete Darts haben eine niedrige Sicherheit (z. B. knapp am Draht).
* Jedes Mal, wenn das Board leer ist (Referenzbild, Darts gezogen), prüft DartVision die Lage der Board-Kanten in jedem
  Kamerabild. Hat sich eine Kamera leicht bewegt (Stoß, Wärme), wird die Kalibrierung **automatisch nachgeführt**.
  Im Tab *Kameras* steht dann „Nachgeführt 2× · zuletzt 3,1 px“. Größere Sprünge melden sich mit einem Hinweis.
* Helligkeitsänderungen (Belichtung, Tageslicht, gedimmtes Licht) und Schatten der Darts werden herausgerechnet.
  Schatten erkennt DartVision daran, dass sie auf der Board-Oberfläche liegen und damit in beiden Kameras an derselben
  Board-Stelle erscheinen. Dafür sind zwei kalibrierte Kameras nötig.
* Die Korrekturen fließen in die Trefferquote im Tab *Statistik* ein. Dort zeigt *Letzte Analysen* für jeden Wurf,
  was die Kameras gesehen haben (hilfreich bei der Fehlersuche).

## 7. Fehlersuche

| Problem | Lösung |
|---|---|
| Kamera *offline* | IP prüfen, `http://<ip>/` im Browser öffnen. Es darf nur **ein** Programm den Stream (Port 81) lesen. |
| Ständig „Bewegung…“ | Belichtung fixieren, flackerndes Licht vermeiden, *Bewegungsschwelle* in den Einstellungen erhöhen. |
| Darts werden nicht erkannt | *Statistik → Letzte Analysen* ansehen: Ist der Dart magenta markiert? Wenn nicht, *Mindest-Bildunterschied* senken. |
| Treffer systematisch verschoben | *Kalibrieren → Feinjustieren* bei leerem Board. Hilft das nicht (Hinweis „Kalibrierung prüfen“ im Tab *Kameras*), hat sich die Kamera zu stark bewegt: Punkte neu setzen. |
| Auto-Feinjustierung wird nicht übernommen | Mehr Licht, Objektiv scharf stellen, Darts aus dem Board nehmen. Im Tab *Kameras* zeigt *Bildqualität*, wie viele Board-Kanten gefunden werden (gut: mehrere Hundert). |
| Hinweise zu Bildqualität (dunkel, überbelichtet, unscharf) | Erscheinen im Tab *Kameras*, geprüft bei jedem leeren Board. Licht bzw. Belichtung anpassen oder Objektiv scharf stellen. |
| Gezogene Darts werden nicht erkannt | *Einstellungen → Referenzbild neu aufnehmen* (bei leerem Board), z. B. nach einer sehr starken Lichtänderung. |
| Bild gespiegelt | In den Bildeinstellungen *Horizontal spiegeln* umschalten, danach neu kalibrieren. |
| Erkennung bleibt unzuverlässig | Eine **Testaufnahme** machen (Tab *Aufnahme*, Anleitung: [testaufnahme.md](testaufnahme.md)) und die exportierte Datei weitergeben: Damit lässt sich jeder Fehler am Rechner exakt nachstellen. |
