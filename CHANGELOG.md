# Changelog

## 0.3.0 – Erkennung für echte Boards

Gemessen mit simulierten Bildern; am echten Board noch nicht bestätigt.

### Behoben
- **Verwackeln**: Jeder Treffer verschiebt Board oder Kamera um ein bis zwei Pixel. Dadurch galten alle Drähte und Feldkanten als
  „Änderung“, und der Dart ging darin unter. Jedes Bild wird jetzt zuerst am leeren Board ausgerichtet.
- **Wenig Licht**: Die Schwellen für Änderung und Bewegung waren feste Helligkeitswerte. Sie richten sich jetzt nach der Belichtung.
- **WLAN-Verzögerung**: Sieht erst eine Kamera den Dart, wartet die Analyse kurz auf die andere. Vorher wurde ein Dart zu zweien.

### Geändert
- **Neue Dartsuche** (`match.py`): Statt des größten Flecks im Bild wird ein 3D-Dartmodell gesucht, das in allen Kameras zugleich
  passt. Zerfallene Darts (dunkler Barrel vor dunklem Hintergrund), angestoßene Nachbardarts, Schatten und Verdeckung führen
  nicht mehr zu Positionen weit neben dem Board. Die Einstellungen *Min. Dartlänge*, *Min. Schlankheit* und *Ausrichtung zur
  Board-Normalen* entfallen; neu sind *Verwackeln ausgleichen* und *Kanten-Toleranz*.
- **Testaufnahme ohne Bestätigen**: starten, rund 20 Darts werfen, exportieren. Bestätigen und Korrigieren ist optional.
- Benchmark mit Alltagsbedingungen (`wackeln`, `dunkel`, `alltag`, `alltag-dunkel`), rechnet mehrere Bedingungen gleichzeitig.

## 0.2.0 – Kameraerkennung auf dem nächsten Level

### Neu
- **Auto-Feinjustierung der Kalibrierung**: Nach dem Anklicken richtet DartVision das Board-Modell an mehreren hundert
  Ring- und Segmentkanten aus. Gleicht ungenaue Klicks aus (Board-Fehler typ. 0,1–0,2 mm statt 0,5–1 mm) und läuft
  automatisch beim Speichern; Button *Feinjustieren* zum Wiederholen.
- **Linsenverzeichnung** (radial, k1/k2) wird bestimmt und in der gesamten Erkennung korrigiert. Weitwinkel-Objektive
  sind damit nutzbar (vorher bis zu 6 mm systematischer Fehler).
- **Automatische Kamera-Nachführung**: Bei jedem leeren Board wird die Lage der Board-Kanten geprüft; kleine
  Kamerabewegungen (Stoß, Wärme) werden korrigiert und gespeichert, große gemeldet.
- **Lichtausgleich**: Belichtungs-, Weißabgleich- und Helligkeitsverläufe zwischen zwei Bildern werden herausgerechnet
  (vorher führten sie zu übersehenen Darts). Auch die Bewegungserkennung ignoriert globale Helligkeitssprünge.
- **Schattenunterdrückung** über Ebenen-Parallaxe zwischen den Kameras.
- **Bildqualität pro Kamera** (Helligkeit, Überbelichtung, Schärfe, gefundene Board-Kanten) mit Hinweisen im Tab *Kameras*.
- Neue Schalter unter *Einstellungen → Erkennung*: Lichtausgleich, Schatten ignorieren, Kameras automatisch nachführen.
- `tools/benchmark.py`: Genauigkeits-Benchmark unter realistischen Störungen; der Simulator rendert dafür
  Linsenverzeichnung, Schatten, Unschärfe, JPEG-Artefakte, Lichtverläufe und verschobene Kameras.
- **Testaufnahme** (neuer Tab *Aufnahme*): zeichnet bei echten Würfen alle analysierten Standbilder, Referenzbilder,
  Kalibrierungen und Einstellungen auf, zusammen mit der Wahrheit: bestätigen, korrigieren (Dartspitze im zoombaren
  Kamerabild antippen → exakte Position in mm), „Dart nicht erkannt“ (analysiert sofort neu und hält die Bilder fest),
  „Kein Dart“. Dazu Bedingungen (Licht …), Notizen, Live-Trefferquote und Abdeckung (Single/Double/Triple/Bull, nah am
  Draht). Export als eine ZIP-Datei; läuft auch während eines Spiels, übersteht Neustarts, stoppt bei knappem Speicher.
  Anleitung: [docs/testaufnahme.md](docs/testaufnahme.md).
- `tools/replay.py`: spielt jede Analyse einer Aufnahme mit ihren Originaldaten durch die aktuelle Erkennung und
  vergleicht mit der Wahrheit (pro Bedingung, besser/schlechter, Fehlerbilder, JSON). `tools/benchmark.py --record`
  erzeugt synthetische Aufnahmen mit exakter Wahrheit.

### Verbessert
- Die dünne Stahlspitze wurde bei der Trennung „neu/entfernt“ weg-erodiert; die Spitze lag dadurch systematisch
  ~0,4 mm daneben. Behoben (Median im Idealfall 0,95 → 0,55 mm).
- Benchmark (36 Würfe, alle Störungen kombiniert): 10/36 → 33/36 richtig erkannt, Median 21 mm → 0,7 mm.
  Details in der README.
- Analysezeit pro Wurf trotz zusätzlicher Schritte im Rahmen (schnellere Kanal-Operationen).

### Behoben
- Kalibrierseite blieb leer, wenn sie direkt über `#calibrate` geöffnet wurde.
