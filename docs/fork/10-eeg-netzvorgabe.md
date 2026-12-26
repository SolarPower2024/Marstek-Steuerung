# 10 – EEG-Netzvorgabe (virtueller Netzzähler)

## Zweck

Bei Bezug aus einer Energiegemeinschaft (EEG) zeigt der reale Netzzähler nicht,
ob gerade EEG-Überschuss zum Laden bereitsteht. Der PD-Regler regelt seinen
Regelsensor auf 0. Die EEG-Netzvorgabe berechnet den Wert, den dieser Sensor
zeigen muss, damit der Speicher

- den EEG-Überschuss im Rahmen der Deckel lädt,
- den eigenen PV-Export immer lädt,
- nur entlädt, wenn der Überschuss den Hausverbrauch nicht deckt.

Peak Shaving bleibt Aufgabe des Kapazitätsschutzes (realer Netzsensor), siehe
„Zusammenspiel mit dem Kapazitätsschutz“.

## Formel

```
real       = Bezug Lieferant − eigene Einspeisung + Bezug EEG
last       = real + Batterie-AC        (nur mit frischem AC-Wert)
überschuss = max(0, −EEG-Überschuss)
erlaubt    = min(aktive Deckel)        (Deckel sind Ladeleistungen)
ziel       = min(überschuss, last + erlaubt)
Vorgabe    = round(real − ziel)
```

Deckel:

| Deckel | Wert | aktiv |
|---|---|---|
| Phase | Phasenlimit − Last der Speicherphase ohne Speicher; Phase nicht lesbar → 0 | Schalter „Phasenlimit“ |
| EEG | `max(0, −last)` (nur eigener Export) | nur wenn `pv_only` |

`pv_only`: Die eigene PV-Restprognose (× Faktor × Sicherheitsfaktor) deckt den
Energiebedarf bis zum Lade-SOC-Grenzwert und die freie PV liegt über der
PV-Schwelle. Zwei Bremsen gegen Pendeln: Schmitt-Trigger (Band in kWh um den
Bedarf) und Mindesthaltezeit. Eine ladende Wallbox (über der Schwelle) schaltet
den Zweig sofort ab, auch während der Haltezeit.

Ohne aktiven Deckel gilt `erlaubt = max(0, überschuss − last)`.

## Zusammenspiel mit dem Kapazitätsschutz (ab 2.0.6)

Gilt nur, wenn Kapazitätsschutz und realer Netzsensor aktiv sind, dieser Sensor
der aktive Regelsensor ist und EEG-Überschuss vorliegt (`ziel > 0`). Sonst
bleibt der Kapazitätsschutz unverändert.

- **Unter der SOC-Schwelle** (auch bei fälliger Vollladung und evcc-Halten):
  Der gewollte EEG-Bezug `ziel` zählt nicht als zu schonende Hauslast. Deckt
  der Überschuss das Haus, darf geladen werden; Entladen bleibt gesperrt.
  Deckt er es nicht, bleibt der Akku wie bisher stehen.
- **Fällige Vollladung:** Es lädt nur PV- oder EEG-Überschuss, nie normaler
  Netzstrom, auch oberhalb des eingestellten Lade-Grenzwerts bis 100 %. Dafür
  müssen die Werte frisch sein: Ein Überschuss ungleich 0 zählt höchstens 120 s
  nach dem letzten Schreiben (oder kürzer, falls so eingestellt; von Hand
  eingetragen unbegrenzt), danach lädt nur eigene Einspeisung. Ohne Vorgabe
  sperrt nach 15 s der Blocker `full_charge_due_no_surplus_data` das Laden, bei
  hängendem Zähler nach 120 s. evcc-Netzladen und manuelle Ladefenster sind
  eigene Aufträge und bleiben davon unberührt.
- **Peak-Limit:** Der Regler arbeitet mit der größeren der beiden Abweichungen
  `Vorgabe − Zielwert` und `realer Bezug − Peak-Limit`. Der Übergang ist
  stetig, die Ladung wird gekürzt statt ein- und ausgeschaltet. Mit
  15-min-Fenster gilt dessen Limit.
- **Hauslast allein über dem Limit:** normales Peak Shaving, auch oberhalb der
  SOC-Schwelle.

Status im Attribut `capacity_protection`: `eeg_import_w` (gewollter EEG-Bezug)
und `eeg_peak_capped` (Peak-Limit begrenzt gerade).

## Umsetzung

| Teil | Datei |
|---|---|
| Rechenkern (rein, ohne HA) | `control/eeg_grid_target.py` |
| Laufzeit: Entitäten lesen, Bremsen-Zustand, Neuberechnung 100 ms nach einer Quelländerung (gleichzeitige gebündelt, am Peak-Limit sofort) + 60-s-Takt | `control/eeg_grid_target_source.py` |
| Sensor `sensor.omnibattery_system_eeg_grid_target` | `sensors/aggregate_sensors.py` (`EegGridTargetSensor`) |
| Schalter Phasenlimit / PV-Prognose (ohne Reload) | `switch.py` |
| Options-Schritt „EEG-Netzvorgabe“ | `config_flow.py` |
| Hook | `__init__.py` (`# FORK: EEG grid target`) |

Eingefrorene Quellen: Ein Leistungswert ungleich 0, der länger als „Max. Alter
der Leistungswerte“ nicht mehr geschrieben wurde, gilt als hängende Quelle.
Überschuss → zählt als 0 (Warnung `surplus_stale`), Phase → Laden gesperrt,
Bezug Lieferant/Einspeisung → kein Wert (Bezug EEG wird nicht geprüft). Ein alter Wert 0 ist zulässig, weil viele
Quellen eine unveränderte 0 nicht erneut schreiben. Ausnahme: Stehen Bezug
Lieferant, Einspeisung und Bezug EEG alle auf 0 und sind alle drei älter als die
Frist, während Phase, PV, Batterie-AC oder Wallbox frisch sind, hängt der
Zähler → kein Wert. Bezug Lieferant und Einspeisung allein genügen nicht: Deckt
die EEG das Haus, stehen beide stundenlang auf 0. Ohne Einspeise-Sensor entfällt
die Prüfung.
Ein von Hand eingetragener Überschuss (Ersatzwert bei ausgefallener Quelle)
ändert sich nie von selbst. Ist sein Helfer unter „Von Hand eingetragener
Überschuss“ gewählt und stimmt er mit dem Überschuss-Sensor überein, gilt der
Wert unbegrenzt.

Fehlt eine Pflichtquelle, ist der Sensor `unavailable`; der Regler behandelt
das wie einen ausgefallenen Regelsensor. Eigene Einspeisung und Wallbox sind
optional (fehlend = 0). Fehlt Phase oder AC-Wert, greifen sichere Zweige
(Laden gesperrt bzw. ohne Speicher-Kompensation).

Große Diagnose-Attribute werden nicht im Recorder gespeichert.

## Konfiguration

Optionen → „EEG-Netzvorgabe“: Aktivieren, Quellen, Parameter (Standard in
Klammern): Phasenlimit (4600 W), Kapazität (5,12 kWh), Faktor PV-Rest (0,7),
Sicherheitsfaktor (0,9), PV-Schwelle (200 W), Wallbox-Schwelle (100 W),
max. Alter AC-Wert (90 s), max. Alter der Leistungswerte (300 s), Prognose-Hysterese (0,3 kWh), Haltezeit (20 min).

Der Sensor steuert erst, wenn er unter Optionen → Sensoren als Regelsensor
gewählt ist.

## Inbetriebnahme ohne doppelte Vorgabe

1. Funktion aktivieren, Regelsensor unverändert lassen (Schattenbetrieb).
2. Den neuen Sensor einige Tage mit der bisherigen Vorgabe vergleichen.
3. Regelsensor auf `sensor.omnibattery_system_eeg_grid_target` umstellen.
4. Bisherige externe Berechnung abschalten.

## Grenzen

- Nach Neustart/Reload entscheidet die Lage ohne Vorzustand (Hysterese und
  Haltezeit beginnen neu).
- Beim Start kann der erste Regelzyklus laufen, bevor der Sensor seinen ersten
  Wert hat; der Regler meldet dann kurz einen fehlenden Regelsensor.
