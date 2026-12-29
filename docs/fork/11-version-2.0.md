# Version 2.0.0 des Forks

## Einordnung

Upstream hat mit 2.0.0 vor allem einen neuen Preis-Planer, neue Marken und eine umgebaute Treiberstruktur geliefert. Der Fork enthält diese Teile nicht (seit 1.6.1.1 entfernt). Ein Merge von upstream 2.0.0 hätte rund 200 Konflikte erzeugt und den Cleanup rückgängig gemacht. Deshalb ist der Fork ab 2.0.0 eine eigenständige Linie; upstream dient nur noch als Quelle einzelner Fixes, die nachgebaut oder per Cherry-Pick übernommen werden.

Die Config-Entry-Version bleibt **16**. Upstream ist bei 22; die Schritte 17–22 löschen u. a. `capacity_protection_limit`. Eigene Migrationen dürfen deshalb nie die Nummern 17–22 belegen. Ein Wechsel auf das Original 2.x geht nur mit Home-Assistant-Backup und verliert alle Fork-Funktionen.

## Übernommen aus upstream 2.0.0

| Upstream | Im Fork |
|---|---|
| #945 Schreibbefehl beendet Kommunikations-Störung | 1:1 (`non_responsive_tracker.record_write_ok`) |
| #990 Attribute nicht in die Historie | angepasst: Analyse-relevante Attribute (Kapazitätsschutz-Block, Fork-Diagnosesensoren) bleiben erhalten |
| #506 15-Minuten-Fenster | in GridView, auf dem realen Netzzähler, Schalter `peak_window_15min_enabled` |
| #506 Diagnose angefordert/geliefert, 30-s-Warnung | im Peak-Status des Kapazitätsschutzes |

Nicht übernommen: „Maximum Grid Import“ als Ersatz des Peak-Limits (GridView mit Limit aus Entität bleibt), der neu geschriebene Kapazitätsschutz (die Fork-Fixes I/K/L/M fehlen dort), Preis-Planer, Benachrichtigungen, neue Marken, Treiber-Registry, Panel-Umbau.

## 15-Minuten-Fenster

- Voraussetzung: realer Netzsensor in GridView, idealerweise der Abrechnungszähler.
- `GridView.read_physical` summiert den Bezug: der vorige Wert gilt bis zum nächsten Sample. Export zählt als 0.
- Ein Viertel ist vertrauenswürdig, wenn das erste Sample darin einem lebenden Sample innerhalb von 30 s folgt. Ein unbrauchbarer Wert, eine Lücke über 30 s oder ein Neustart machen das laufende Viertel unzuverlässig.
- Mit Schalter und gültigem Viertel ersetzt `window_cap_w(limit, …)` das Limit: `(limit × 900 s − bisheriger Bezug) / Restzeit`, in den ersten und letzten 30 s höchstens das Limit.
- Viertel werden in UTC gezählt; bei Zeitzonen mit ganzen oder halben Stunden Versatz stimmen sie mit den lokalen Vierteln überein.

### Wartezeit bei kurzen Spitzen (ab 2.0.6)

`window_cap_w` behandelt eine Spitze so, als dauere sie bis zum Viertelende. Deshalb wartet der Kapazitätsschutz bis zu 30 s, bevor er entlädt (`peak_waiting` im Attribut `capacity_protection`). Gewartet wird nur, wenn

- das Viertel vertrauenswürdig ist,
- die Batterie noch nicht entlädt und
- sie das Versäumte noch ausgleichen kann: `(Last − window_cap_w) × Rest / (Rest − Wartezeit − 10 s) ≤ 80 %` der Entladeleistung, bei mindestens 30 s verbleibender Zeit danach.

Die Bedingung wird in jedem Zyklus neu geprüft. Fällt die Last unter das Limit, beginnt die Wartezeit bei der nächsten Spitze neu.

### Anzeige im Panel (ab 2.0.2)

Bei eingeschaltetem Schalter und eingeschaltetem Peak Shaving zeigt die Karte „Systemstatus“ unter dem Integrationsstatus eine Zeile „15-min-Fenster“ (ab 2.1.0 auch dann, wenn „Alle Funktionen“ eingeklappt ist):

| Element | Bedeutung |
| --- | --- |
| Chip | noch freie Energie bis Viertelende: `limit × 900 s − bisheriger Bezug`; grün, gelb ab 85 % verbraucht oder wenn das erlaubte Limit unter 30 % des Limits liegt, rot bei 100 % |
| Zeile darunter | laufendes Viertel mit Restzeit, rechts der Zeitanteil |
| Balken | bisheriger Bezug im Verhältnis zum Budget `limit × 15 min` |
| Marke | zeitlicher Fortschritt des Viertels; Balken rechts davon = über Plan |
| Kacheln (ab 2.0.3) | Verbraucht/Budget, Ø bisher, Limit, Rest-Ø möglich (`window_cap_w`); zwei je Reihe bei schmaler Karte, sonst vier |

„Rest-Ø möglich“ ist der Durchschnitt, den der Rest des Viertels noch ziehen darf. Er kann bei wenig bisherigem Bezug weit über dem Limit liegen (z. B. rund 16 kW bei 6,9 kW Limit, 0,08 kWh verbraucht und 6 min Rest); die Regelung nutzt ihn als Peak-Limit und begrenzt ihn bewusst nicht nach oben.

Ist das Viertel nicht vertrauenswürdig, zeigt der Chip „Sammelt Daten“ und es gilt das normale Limit. Die Werte kommen aus dem Attribut `capacity_protection` des Sensors Integrationsstatus; dafür liefert `GridView.window_status()` zusätzlich `window_limit_w` (Limit vor dem Fenster) und `window_quarter_start` (Beginn des Viertels, ISO).

## Relais-Fixes

Jeder Fix hat einen eigenen Schalter (Standard aus) und einen Tageszähler im Sensor „Relais-Schutz“. Das Attribut `fixes` listet die eingeschalteten. Rückbau: Schalter aus, das Verhalten ist dann wie in 1.6.1.4.

| Schalter | Wirkung | Zähler |
|---|---|---|
| `relay_guard_stale_strict_enabled` | Timer-Zyklus ohne neuen Zählerwert: kein Einschalten aus dem Stillstand, kein Richtungswechsel. Abschalten und Weiterlaufen bleiben erlaubt, Peak-Bypass geht vor. | `stale_blocked_today` |
| `relay_guard_error_debounce_enabled` | `|error| ≥ pd_guard_bypass_error` zählt erst nach 15 s ununterbrochenem Anstehen als Bypass-Grund. Liegt zwischen zwei bewerteten Zyklen mehr als 15 s (Totband, Timer-Zyklus, Zwangs-Idle), beginnt die Wartezeit neu. | `error_debounced_today` (Episoden) |
| `charge_spike_hold_enabled` | Laufende Ladung, die wegen einer Bezugsspitze (Sprung > max(200 W, 3× Totband)) stoppen oder kippen soll, bleibt bis 30 s auf Mindestladeleistung. Im Kapazitätsschutz „conserving“ entfällt dann das Zwangs-Idle und der Regler sieht das normale Ziel, damit er die Ladung auf die Mindestleistung herunterfährt. Danach geht der Stopp durch; neu scharf erst, wenn die Ladung wieder normal läuft. Nie bei Peak Shaving. Ab 2.0.6 gilt der Halt im Kapazitätsschutz „conserving“ für jeden Bezug, nicht nur für Sprünge. | `charge_spike_holds_today` |
| `discharge_floor_enabled` | Kein Entladebefehl unter 50 W (außer Peak Shaving): bei Fehler ≥ 50 W − Totband wird mit 50 W entladen, sonst 0. Reines Nullsetzen würde den inkrementellen Regler jedes Mal bei 0 neu starten und Bedarf bis etwa 50 W / Kp ungedeckt lassen. | `discharge_floor_today` (Episoden) |

Reihenfolge im Regelzyklus: … Mindestleistung → Relais-Nachlauf → Kapazitätsschutz-Entladesperre → **Spitzen-Halt** → **Entlade-Untergrenze** → Relais-Schutz (mit **Timer-Zyklus-Sperre** und **Fehler-Entprellung**) → Betriebssperren. Im Trace erscheint der Wert nach den beiden neuen Stufen als `p_fix`, eine Timer-Zyklus-Sperre als `rg=stale_block`.

Ab 2.0.6: Hält der Relais-Nachlauf eine laufende Entladung, setzt die Entlade-Untergrenze sie auf 50 W statt auf 0. Der Nachlauf vergleicht die Netzabweichung beim Entladen mit der gemessenen statt nur mit der befohlenen Leistung, damit das Nachliefern des Wechselrichters nach einem Lastende nicht als Überschuss gilt.

## Konstanten

`RG_ERROR_PERSIST_S = 15`, `CHARGE_SPIKE_HOLD_S = 30`, `CHARGE_SPIKE_MIN_W = 200`, `DISCHARGE_FLOOR_W = 50`, `PEAK_WINDOW_WAIT_S = 30`, `PEAK_WINDOW_RAMP_S = 10`, `PEAK_WINDOW_RESERVE_FACTOR = 0.8` in `const/integration_const.py`.

## Tests

`tests/test_peak_window_15min.py`, `tests/test_peak_cap_diagnostics.py`, `tests/test_relay_fixes_2_0.py`, `tests/test_comm_glitch_spell.py`, `tests/test_unrecorded_attributes.py`, `tests/test_fixes_2_0_6.py`.
