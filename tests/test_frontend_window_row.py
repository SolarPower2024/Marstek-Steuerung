"""FORK 2.0.2: the panel shows the 15-minute window in the System status card."""

from pathlib import Path

PANEL = Path("custom_components/omnibattery/frontend/marstek-panel.js")


def _src() -> str:
    return PANEL.read_text(encoding="utf-8")


def _body(src: str, start: str, end: str) -> str:
    body = src[src.index(start):]
    return body[: body.index(end)]


def test_row_is_built_outside_the_fold_and_patched_from_integration_status():
    src = _src()
    build = _body(src, "_buildDiagBody() {", "_patchWindowRow(so) {")
    assert 'win.className = "win-row"' in build
    # Always in view: a sibling above the fold, never inside it.
    assert "wrap.append(now, top.box, win, fold)" in build
    assert "fold.appendChild(win)" not in build
    assert "win.hidden = true" in build
    assert "this._patchWindowRow(ds[K.integration])" in src


def test_row_hidden_unless_window_switch_and_peak_shaving_are_on():
    body = _body(_src(), "_patchWindowRow(so) {", "_diagDisplay(key, so, m) {")
    assert "cp.window_enabled !== true" in body
    assert 'cp.action === "disabled"' in body
    assert "w.row.hidden = true" in body


def test_budget_and_untrusted_quarter():
    body = _body(_src(), "_patchWindowRow(so) {", "_diagDisplay(key, so, m) {")
    assert "(limitW * QUARTER_S) / 3.6e6" in body
    assert "cp.window_valid !== true" in body
    assert 'this._t("winCollecting")' in body


def test_all_languages_have_the_row_texts():
    src = _src()
    for key in ("winTitle:", "winFree:", "winCollecting:", "winAllowed:", "winLeft:", "winDirect:"):
        assert src.count(key) == 6, key


def test_mobile_layout_uses_tiles_and_no_floating_pace_label():
    src = _src()
    build = _body(src, "_buildDiagBody() {", "_patchWindowRow(so) {")
    assert build.count('class="win-k"') == 4
    assert 'class="num win-share"' in build
    assert ".win-pace::after" not in src
    assert "@container win-row (min-width: 560px)" in src
    assert 'winAllowed: "Rest-Ø möglich"' in src
