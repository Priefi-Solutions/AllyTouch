# IMPORTANT: THIS REPO IS 100% VIBECODED. IT WORKS FOR ME BUT USE AT YOUR OWN RISK!!

# ally-touchpad

Macht eine Ecke des Touchscreens am **ROG Xbox Ally X** zu einem echten Touchpad, auch im
**Steam-GameMode**. Standard: 50×50 mm unten rechts.

(HINWEIS: Auf meinem XBOX ALLY X läuft CachyOS, es ist nicht für andere Betriebssysteme getestet)


- **Touchpad-Bereich:** Zeiger bewegen, **antippen = Linksklick**, mit zwei Fingern tippen = Rechtsklick,
  mit zwei Fingern scrollen, Tippen-und-Ziehen. Die Mausbewegung ist relativ wie bei einem
  Laptop-Touchpad, funktioniert also auch in Spielen mit Mauskamera.
- **Rest des Bildschirms:** bleibt ein normaler Touchscreen.
- **Mit drei Fingern ca. 1 Sekunde still halten:** Touchpad-Bereich an/aus. Beim Einschalten blinkt
  der Bereich kurz blau auf, beim Ausschalten verschwindet er einfach.
- **Beide Sticks eindrücken und halten (L3 + R3):** zeigt den Bereich über dem Spiel an, solange du
  hältst. Ist der Bereich aus, wird nichts angezeigt.
- **Optional per Tastenkombination an/aus**, siehe [Ein- und Ausschalten](#ein--und-ausschalten-per-tasten).

## Installation (auf dem Ally)

Den Ordner `ally-touchpad` auf den Ally kopieren, dann dort:

```sh
cd ally-touchpad
./install.sh
```

Das Skript installiert bei Bedarf `python-evdev`, kopiert die Dateien nach `/usr/local/lib/ally-touchpad/`
und startet den Dienst `ally-touchpad.service`. Er startet auch nach jedem Neustart automatisch.

Entfernen: `./uninstall.sh`

## Erst testen (empfohlen)

Bevor du den Dienst nutzt, kannst du ohne Eingriff prüfen, ob der Bereich stimmt. Der Dienst darf dabei
nicht laufen:

```sh
sudo systemctl stop ally-touchpad
sudo python3 ally_touchpad.py --dry-run
```

Jetzt auf den Bildschirm tippen: Das Log zeigt `pad: finger down at …` (im Bereich) oder
`screen: finger down at …` (außerhalb). Der Touchscreen funktioniert dabei ganz normal weiter.
Mit `Strg+C` beenden.

## Einstellungen

In `/etc/ally-touchpad.conf`, danach `sudo systemctl restart ally-touchpad`:

```sh
ALLY_TOUCHPAD_ARGS="--size 50x50 --corner bottom-right --overlay combo --overlay-combo BTN_THUMBL+BTN_THUMBR"
```

| Option | Bedeutung |
|---|---|
| `--size 60x40` | Größe in mm (der Bildschirm hat 160×90 mm) |
| `--corner bottom-left` | Ecke: `bottom-right`, `bottom-left`, `top-right`, `top-left` |
| `--margin 5` | Abstand zu beiden Rändern in mm |
| `--region 0.6,0.5,1,1` | statt Größe/Ecke: Bereich als Anteile des Bildschirms (x0,y0,x1,y1) |
| `--overlay always` | Bereich immer anzeigen (`combo` = nur beim Halten, `off` = nie) |
| `--overlay-combo BTN_SELECT+BTN_TR` | andere Tastenkombination fürs Anzeigen |
| `--start-disabled` | nach dem Start ist der Bereich aus |
| `--toggle-combo BTN_SELECT+BTN_TR` | Tastenkombination zum Ein- und Ausschalten (siehe unten) |
| `--toggle-mode press` | `press`, `hold` oder `while` |
| `--toggle-hold-time 1.5` | Haltezeit für den Modus `hold` in Sekunden |
| `--no-gesture` | 3-Finger-Geste abschalten |
| `--trigger-threshold 0.5` | ab wann LT/RT in einer Kombination als gedrückt zählen (0 bis 1) |

## Ein- und Ausschalten per Tasten

Zusätzlich zur 3-Finger-Geste lässt sich der Bereich über eine Tastenkombination schalten. Drei Modi:

| Modus | Verhalten | Beispiel für `ALLY_TOUCHPAD_ARGS` (ergänzen) |
|---|---|---|
| `press` | Einmal drücken: an ↔ aus | `--toggle-combo BTN_SELECT+BTN_TR --toggle-mode press` |
| `hold` | Halten (Standard 1 s): an ↔ aus | `--toggle-combo BTN_SELECT+BTN_TR --toggle-mode hold --toggle-hold-time 1.5` |
| `while` | Touchpad nur **solange** gehalten, Rahmen dabei sichtbar | `--toggle-combo BTN_TL+BTN_TR --toggle-mode while` |

- Beim Einschalten blinkt der Rahmen kurz blau auf, beim Ausschalten verschwindet er.
- Im Modus `while` startet der Bereich aus, und die 3-Finger-Geste ist abgeschaltet. Erst die Tasten
  halten, dann den Finger aufsetzen.
- `--no-gesture` schaltet die 3-Finger-Geste auch in den anderen Modi ab.
- Die Tasten kommen weiterhin auch im Spiel und bei Steam an. Wähle also eine Kombination, die dort
  nichts Wichtiges auslöst. Nimm nicht dieselbe wie `--overlay-combo`.

Tasten-Namen: `BTN_SOUTH` (A), `BTN_EAST` (B), `BTN_NORTH`, `BTN_WEST`, `BTN_TL`/`BTN_TR` (LB/RB),
`BTN_SELECT` (View), `BTN_START` (Menü), `BTN_THUMBL`/`BTN_THUMBR` (Sticks eindrücken). Auch die Trigger gehen:
`LT` und `RT` (= `ABS_Z`/`ABS_RZ`). Sie zählen als gedrückt, sobald sie halb durchgedrückt sind. Das
lässt sich mit `--trigger-threshold 0.2` (leicht) bis `0.9` (fast ganz) einstellen. Welche Codes
z. B. die Rücktasten senden, zeigt `sudo evtest` → „ASUS ROG Ally X Gamepad“.

Umschalten per Befehl, z. B. über SSH:

```sh
sudo systemctl kill --kill-whom=main -s USR1 ally-touchpad
```

## Wie es funktioniert

`ally_touchpad.py` übernimmt den Touchscreen exklusiv und erzeugt zwei virtuelle Geräte:

- **„ally-touchpad virtual touchpad“:** bekommt alle Finger, die im Bereich aufsetzen. libinput behandelt
  es wie ein echtes 50×50-mm-Touchpad. Es hat absichtlich keine Klick-Taste, deshalb schaltet libinput
  das Antippen zum Klicken von selbst ein. Gamescope ändert an libinput nichts.
- **„ally-touchpad virtual touchscreen“:** bekommt alle anderen Finger, 1:1 wie vorher.

Ein Finger bleibt bei dem Gerät, auf dem er aufgesetzt hat. Wer im Bereich startet und hinauszieht,
bewegt also weiter den Zeiger.

`ally_overlay.py` zeichnet den Rahmen als *External Overlay* von Gamescope, so wie MangoHud.
Das Fenster bekommt nie Eingaben und erscheint nur im GameMode, nicht im Desktop-Modus. Es läuft als
eigener Prozess unter deinem Benutzer und wird nur gestartet, wenn es gebraucht wird.

## Fehlersuche

```sh
journalctl -u ally-touchpad -f        # Log live ansehen
sudo libinput list-devices | grep -A3 ally-touchpad   # braucht: sudo pacman -S libinput-tools
```

- **Touchscreen reagiert gar nicht mehr:** `sudo systemctl stop ally-touchpad`, dann gibt der Dienst den
  Touchscreen wieder frei. Bitte das Log schicken.
- **Zeiger zu schnell oder zu langsam:** Das richtet sich nach der Größe. Ein kleinerer Bereich wirkt
  schneller. Ein eigener Geschwindigkeitsregler kann noch kommen.
- **Overlay erscheint nicht oder verschwindet gleich wieder:** Gamescope bis Version 3.17 zeigt nur
  *ein* externes Overlay gleichzeitig. Das Leistungsoverlay von Steam (MangoHud) und der Rahmen sind
  gleich deckend und würden sich abwechseln. Deshalb setzt `ally_overlay.py` andere Overlays, solange
  der Rahmen zu sehen ist, um eine unsichtbare Stufe herunter (Deckkraft 0xFFFFFFFE statt 0xFFFFFFFF)
  und stellt sie danach wieder her. Die Leistungsanzeige ist also kurz weg, solange der Rahmen
  angezeigt wird. Diagnose im GameMode (als normaler Benutzer):
  ```sh
  python3 /usr/local/lib/ally-touchpad/ally_overlay.py --list
  ```
  Das zeigt alle Fenster, die Gamescope kennt, mit Overlay-Markierung und Deckkraft.

## Bekannte Grenzen

- Die drei Finger der Umschalt-Geste kommen im Spiel an, bis die Geste auslöst (ca. 0,8 s).
- Mit Gamescope bis 3.17 ist die Leistungsanzeige von Steam ausgeblendet, solange der Rahmen sichtbar ist.
