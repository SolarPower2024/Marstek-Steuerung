"""Status card: headline, battery lines and which rows show over the fold."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PANEL = Path("custom_components/omnibattery/frontend/marstek-panel.js").resolve()

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const ctx = {
  HTMLElement: class {},
  customElements: { get: () => null, define: () => {} },
  document: {}, window: {}, console,
};
vm.createContext(ctx);
const src = fs.readFileSync(process.argv[2], "utf8").replace(/import\.meta\.url/g, '"file:///"');
vm.runInContext(src + "\n;this.__cls = MarstekVenusPanel; this.__rows = DIAG_ROWS;", ctx);
const { attributes, battery, flow, nonResponsive } = JSON.parse(process.argv[3]);
const states = {}, entities = {};
const add = (key, attrs) => {
  const id = `sensor.${key}`;
  states[id] = { entity_id: id, state: "x", attributes: attrs };
  entities[id] = { entity_id: id, platform: "omnibattery", translation_key: key, device_id: "sys" };
};
add("integration_status", attributes);
add("non_responsive_batteries", nonResponsive);
const inst = Object.create(ctx.__cls.prototype);
Object.assign(inst, {
  _panelConfig: {},
  _hass: {
    states, entities, language: "en", locale: { language: "en" },
    // The user renamed the battery; the backend still says "Venus".
    devices: { d1: { name: "Venus", name_by_user: "Garage" } },
  },
  _lang: () => "en",
});
const top = {};
for (const tone of ["good", "warn", "bad", "neutral"]) {
  top[tone] = [...ctx.__rows].filter((row) => inst._diagOnTop(row, tone)).map((row) => row.key);
}
console.log(JSON.stringify({
  says: inst._nowBattery({ dev: "d1", name: "Garage", ...battery }, flow), top,
}));
"""

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@pytest.fixture
def card(tmp_path):
    script = tmp_path / "harness.js"
    script.write_text(HARNESS, encoding="utf-8")

    def run(**given):
        args = {"attributes": {}, "battery": {"powerW": 0}, "flow": 0, "nonResponsive": {}, **given}
        out = subprocess.run(
            ["node", str(script), str(PANEL), json.dumps(args)],
            capture_output=True, text=True, check=True, encoding="utf-8",
        ).stdout
        return json.loads(out.strip().splitlines()[-1])

    return run


FULL = {"battery_charge_blockers": {"Venus": {"max_soc": {}, "charge_hysteresis": {}}}}
WAITING = {"battery_charge_blockers": {"Venus": {"charge_hysteresis": {}}}}
EMPTY = {"battery_discharge_blockers": {"Venus": {"min_soc": {}}}}


@pytest.mark.parametrize(
    ("attributes", "flow", "expected"),
    [
        (FULL, 0, "Idle · full"),
        (FULL, -0.8, "Idle"),
        (WAITING, 1.5, "Idle · Hysteresis"),
        (EMPTY, -0.8, "Idle · at minimum SOC"),
        (EMPTY, 1.5, "Idle"),
        ({}, 0, "Idle"),
    ],
)
def test_an_idle_battery_gives_a_reason_only_when_it_is_known(card, attributes, flow, expected):
    assert card(attributes=attributes, flow=flow)["says"] == {"text": expected, "tone": "neutral"}


def test_a_battery_that_needs_attention_warns(card):
    assert card(battery={"powerW": -804}, flow=-0.804)["says"]["tone"] == "good"
    assert card(battery={"powerW": -804}, nonResponsive={"Venus": {"excluded": True}})["says"] == {
        "text": "No response", "tone": "warn"}
    assert card(attributes={"manual_batteries": ["Venus"]})["says"] == {
        "text": "Manual mode", "tone": "warn"}


def test_only_active_features_and_warnings_show_over_the_fold(card):
    top = card()["top"]
    assert top["neutral"] == []
    assert top["good"] == ["discharge_window", "capacity_protection_active"]
    assert "three_phase_protection_status" in top["warn"]
    assert "system_alarm_status" in top["bad"]
    assert "system_pd_control_quality" not in top["warn"]
