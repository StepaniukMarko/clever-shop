"""Phone mask on the checkout page (Phase 2E, found with a real browser): every way of writing the same Ukrainian number must
give the same, correct value. The helper is a pure JS file, executed here with Node (skipped only if Node is not installed)."""
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

JS = r"""
const {format, national} = require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
const out = {};
for (const t of cases) {
  let v = '+380 ';                                   // the field is pre-filled on focus
  for (const ch of t) v = format(v + ch);            // typed key by key
  out[t] = {typed: v, pasted: format(t)};
}
console.log(JSON.stringify(out));
"""


def run(cases):
    r = subprocess.run([NODE, "-e", JS, os.path.join(ROOT, "static", "ua-phone.js"), json.dumps(cases)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


SAME_NUMBER = ["501234567", "0501234567", "+380501234567", "380501234567", "80501234567", "+38 050 123 45 67",
               "050 123 45 67", "+38 (050) 123-45-67", "+380 50 123 45 67 89"]


def test_every_common_way_of_writing_a_number_gives_the_same_correct_value():
    for text, got in run(SAME_NUMBER).items():
        assert got["typed"] == "+380 50 123 45 67", (text, got)
        assert got["pasted"] == "+380 50 123 45 67", (text, got)


def test_numbers_that_really_start_with_80_or_44_are_not_mangled():
    got = run(["0800123456", "800123456", "0441234567"])
    assert got["0800123456"]["typed"] == got["800123456"]["typed"] == "+380 80 012 34 56"
    assert got["0441234567"]["typed"] == "+380 44 123 45 67"


def test_partial_input_and_clearing_keep_the_prefix_and_never_invent_digits():
    got = run(["", "0", "05", "050", "3", "38", "380"])
    assert got[""]["pasted"] == "+380 "
    assert got["0"]["typed"] == "+380 " and got["05"]["typed"] == "+380 5"
    assert got["050"]["typed"] == "+380 50"
    assert got["380"]["pasted"] == "+380 "            # only the country code -> still empty


def test_result_always_round_trips_through_the_server_normalisation():
    import app as shop
    for text, got in run(SAME_NUMBER).items():
        assert shop._normalize_ua_phone(got["typed"]) == "+380501234567", text


def test_checkout_page_loads_the_helper_before_its_own_script(client):
    html = client.get("/checkout").get_data(as_text=True)
    assert "ua-phone.js" in html and html.index("ua-phone.js") < html.index("function initPhoneMask")
    assert client.get("/static/ua-phone.js").status_code == 200
