# Testaufnahme – reale Würfe aufzeichnen und auswerten

Mit einer Testaufnahme hält DartVision fest, was die Erkennung bei echten Würfen sieht, zusammen mit dem, was wirklich
getroffen wurde. Die Aufnahme lässt sich als **eine ZIP-Datei** exportieren. Damit kann jede einzelne Analyse später
am Rechner exakt nachgespielt werden: mit derselben Kalibrierung, denselben Referenzbildern und denselben Einstellungen.
So lässt sich die Erkennung gezielt an deinem Board, deinen Kameras und deinem Licht verbessern, und jede Änderung
lässt sich an deinen Würfen messen, bevor sie ausgeliefert wird.

## Kurzfassung

1. Board leeren, Tab **Aufnahme** → **Aufnahme starten**.
2. **Rund 20 Darts werfen**, wie immer in Dreierrunden ziehen. Nichts bestätigen, nichts korrigieren.
3. **Beenden**, **Exportieren**, ZIP-Datei weitergeben.

Wo die Darts wirklich steckten, lässt sich später aus den Bildern ablesen. Der Rest dieser Anleitung ist nur für einen genaueren
Test mit sofortiger Trefferquote nötig.

## Was gespeichert wird

| Inhalt | Wozu |
|---|---|
| Standbilder jeder Analyse (pro Kamera), dazu die Referenzbilder des leeren Boards | Grundlage für das Nachspielen |
| Kalibrierung jeder Kamera, wie sie zum Zeitpunkt der Analyse galt (inkl. automatischer Nachführung) | Geometrie exakt wie live |
| Erkennungs-Einstellungen (bei Änderungen mit Zeitpunkt) und Board-Maße | Einstellungen exakt wie live |
| Ergebnis der Live-Erkennung (Feld, Position, Sicherheit, Messwerte pro Kamera, Analysezeit) | Vergleich alt ↔ neu |
| Deine Angaben: bestätigt, korrigiert (optional mit exakter Position), nicht erkannt, Fehlalarm, Bedingung, Notizen | die „Wahrheit“ |
| Kamera-Infos: Name, Auflösung, Bildrate, Bildeinstellungen der Firmware (Belichtung, Gain …) | Diagnose |

**Nicht** gespeichert werden Kamera-Adressen (IP, URLs), WLAN-Daten oder Spielernamen. Die Bilder zeigen nur, was die
Kameras sehen: das Board und, falls jemand gerade davor steht, auch ihn. Alles bleibt auf dem Pi
(`/data/recordings/`), bis du selbst exportierst.

Speicherbedarf: etwa **0,5 MB pro Wurf** im Format JPEG (Standard), etwa 3 MB im Format PNG (verlustfrei, nur nötig,
wenn kleinste Details untersucht werden sollen). Ein Test mit 60 Darts ergibt rund 30–40 MB. Wird der Speicher
knapp (unter 400 MB frei), beendet DartVision die Aufnahme automatisch.

## Genauer Test (optional)

Die Knöpfe dafür stehen während der Aufnahme unter *Genauer Test*.

1. **Vorbereiten**: Kameras kalibriert (Tab *Kalibrieren*, Feinjustierung grün), Board leer.
2. Tab **Aufnahme** → Name vergeben (z. B. „Test LED 1“), unter *Aufbau / Notizen* kurz den Aufbau beschreiben
   (Kamerapositionen und Abstand, Lichtquelle, Board-Modell). Haken „Board ist leer – mit frischem Referenzbild
   beginnen“ gesetzt lassen. **Aufnahme starten**. Oben rechts erscheint ein roter **REC**-Hinweis.
3. **Bedingung** (optional): Jede Analyse wird mit der gerade aktiven Bedingung markiert (z. B. *Tageslicht*); so
   sieht die Auswertung später, unter welchen Umständen Fehler passieren. Nur nötig, wenn sich das Licht während des
   Tests ändert. Bei gleichbleibendem Licht (z. B. LED-Streifen immer an) einfach leer lassen.
4. **Werfen.** Nach jedem Wurf erscheint oben die Karte *Letzter Wurf*:
   - **✓ Richtig**: das erkannte Feld stimmt.
   - **Korrigieren**: im Dialog die **Dartspitze im Kamerabild** antippen. Erstes Tippen vergrößert, zweites setzt
     den Punkt (Ziehen verschiebt, +/− zoomen, am PC auch Mausrad). DartVision rechnet den Punkt in Board-Millimeter
     um und zeigt das Feld an; mit *Übernehmen* speichern. Das ist die genaueste Angabe: Sie zeigt nicht nur, *dass*
     das Feld falsch war, sondern *wie weit* die Erkennung danebenlag. Wenn die Spitze in keinem Bild zu sehen ist:
     *Feld wählen*.
   - **Kein Dart**: Die App hat einen Dart gemeldet, obwohl keiner geworfen wurde (Fehlalarm).
5. **Dart wurde gar nicht gemeldet?** Solange er noch steckt, **„Dart nicht erkannt“** drücken. DartVision analysiert
   das Board sofort neu. Findet es den Dart jetzt, bitte bestätigen oder korrigieren. Sonst die Spitze im gerade
   aufgenommenen Bild antippen. Damit enthält die Aufnahme Bilder genau dieses Falls, und er kann später nachgespielt
   werden.
6. **Darts ziehen** wie gewohnt. Wird das Ziehen nicht erkannt, *Einstellungen → Referenzbild neu aufnehmen*; das
   wird in der Aufnahme als „Darts nicht als gezogen erkannt“ vermerkt.
7. **Variieren.** Die Anzeige *Abdeckung* zeigt, was schon geworfen wurde. Gute Tests enthalten:
   - Single, Double, Triple, Bull und 25 – auch Würfe **nah am Draht**;
   - mehrere Darts dicht beieinander (Verdeckung aus Sicht einer Kamera);
   - verschiedene Segmente rund ums Board (vor allem die Bereiche, die eine Kamera nur flach sieht);
   - nur falls das Licht wechselt (Tageslicht, Kunstlicht, Ringlicht an/aus): jeweils die **Bedingung umstellen**;
   - jemand bleibt kurz vor dem Board stehen (Schatten), eine Kamera wird leicht angestoßen.
8. Etwas Auffälliges passiert (Dart abgeprallt, Licht flackert, Kamera angestoßen)? **+ Notiz**.
9. **Beenden.** Offene, nicht bestätigte Darts vorher prüfen oder mit *Alle offenen ✓* bestätigen; unbestätigte
   zählen in der Auswertung nicht als richtig.
10. **Exportieren** und die ZIP-Datei weitergeben.

Richtwert: **rund 60 Darts** bei gleichbleibendem Licht (z. B. LED-Streifen immer an), etwa 30–45 Minuten. Die App
gibt keine Runden vor. Die Abdeckungsziele (20× Single, 10× Double, 10× Triple, 3× Bull, 3× 25, 10× nah am Draht,
2× außerhalb) sind nur eine Orientierung. Wird bei wechselndem Licht getestet, lieber mehrere kürzere Aufnahmen
(eine pro Lichtsituation) als eine sehr lange.

### Während eines Spiels aufnehmen

Die Aufnahme läuft auch im Hintergrund eines normalen Spiels. Korrekturen im Spiel (auf einen Dart tippen → richtiges
Feld) zählen automatisch auch als Wahrheit der Aufnahme. Von Hand eingetragene Darts zählen als „nicht erkannt“.
Für eine saubere Auswertung ist der Tab *Aufnahme* aber genauer: Er zeigt jede Analyse, auch Fehlalarme und
übersehene Darts.

### Die Zahlen im Tab

| Kachel | Bedeutung |
|---|---|
| Darts erkannt | Analysen, die einen Dart gemeldet haben |
| richtig | Anteil richtiger Felder an allen Darts mit bekannter Wahrheit (bestätigt, korrigiert oder als verpasst gemeldet) |
| falsches Feld | erkannt, aber falsches Feld |
| nicht erkannt | als verpasst gemeldete Darts |
| Fehlalarme | als „Kein Dart“ markierte Meldungen |
| noch offen | erkannte Darts ohne deine Bestätigung |

## Auswerten (am Rechner, im Repository)

```bash
cd server && pip install -r requirements.txt
python ../tools/replay.py ~/Downloads/dartvision-20261204-191500-abend-kunstlicht.zip
```

Das Werkzeug spielt jede Analyse der Aufnahme mit ihren Originaldaten erneut durch die aktuelle Erkennung und
vergleicht mit der Wahrheit:

```
  Aufnahme    131/150  richtig  87.3 %  falsch  12  verpasst   6  Fehlalarm   2  Median  1.4 mm
  Replay      143/150  richtig  95.3 %  falsch   5  verpasst   2  Fehlalarm   1  Median  0.9 mm

Nach Bedingung (Aufnahme → Replay):
  Kunstlicht              91.0 % →  97.4 %   (78 Darts, Fehlalarme 1 → 0)
  Abends / dunkel         83.3 % →  93.1 %   (72 Darts, Fehlalarme 1 → 1)

Besser als in der Aufnahme (9):   …
Schlechter als in der Aufnahme (1): …
```

(Beispielausgabe, keine Messung.)

| Option | |
|---|---|
| `--defaults` | aktuelle Standard-Einstellungen statt der aufgenommenen |
| `--set NAME=WERT` | einzelne Einstellung ändern, z. B. `--set min_diff=18` (mehrfach möglich) |
| `--basis` | gegen ein Replay mit den aufgenommenen Einstellungen vergleichen statt gegen das Live-Ergebnis (empfohlen beim Feintuning, siehe unten) |
| `--autocal` | automatische Feinjustierung der Kalibrierung neu rechnen |
| `--track` | Kamera-Nachführung beim Ziehen zulassen |
| `--event ID` | nur bestimmte Analysen |
| `--captures ORDNER` | Bilder mit eingezeichneter Erkennung (Änderungsmaske, Dartachse, Spitze) für jeden Fehler |
| `--json DATEI` | vollständiger Bericht mit jeder einzelnen Analyse |
| `-q` | ohne Ereignislisten |

Jede Analyse wird **für sich** nachgespielt: Ein geändertes Ergebnis verändert die folgenden nicht. JPEG-Bilder
weichen minimal von dem ab, was die Live-Erkennung sah (Positionen typisch um ein bis zwei Zehntel Millimeter, in
Grenzfällen mehr). Für Vergleiche von Einstellungen deshalb `--basis` verwenden (Replay gegen Replay ist exakt) oder
im Format PNG aufnehmen.

Ohne echte Hardware lässt sich eine synthetische Aufnahme mit exakter Wahrheit erzeugen:

```bash
python tools/benchmark.py schatten belichtung --rounds 4 --record /tmp/bench
python tools/replay.py /tmp/bench/recordings/*/ --set shadow_suppression=false
```

## Format

Die ZIP-Datei enthält einen Ordner mit `manifest.json` (Format, App-Version, Board, Einstellungen, Kameras,
Zusammenfassung), `events.jsonl` (eine Zeile pro Ereignis, nur angehängt: übersteht Stromausfall und Neustart),
`frames/` (jedes Bild genau einmal) und `calibrations/` (jede verwendete Kalibrierung genau einmal). Beschreibung der
Ereignisse: `server/app/recorder.py`. Läuft beim Neustart des Servers eine Aufnahme, wird sie fortgesetzt.
