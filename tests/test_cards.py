"""Offline checks of the exact calculator served to browsers."""

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from bank_rate_radar.api import app


def test_cards_tab_and_script():
    client = TestClient(app)
    home = client.get("/").text
    assert 'aria-controls="panel-cards"' in home
    assert '<script src="/cards.js" defer>' in home
    script = client.get("/cards.js")
    assert script.headers["content-type"].startswith("text/javascript")
    assert "script-src 'self'" in script.headers["content-security-policy"]
    assert "innerHTML" not in script.text


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for browser maths")
def test_card_terms_and_net_values():
    js = TestClient(app).get("/cards.js").text
    checks = """
    const assert = require("node:assert/strict");
    const [hsbc, zero, rewards, basic] = products;
    const value = (card, options = {}) => cardValue(card,
      {mode: "groceries", amount: 80, count: 10, coles: true, tap: true, ...options});
    assert.equal(value(hsbc).net, 192);
    assert.equal(value(hsbc, {amount:99, count:50}).net, 600);
    assert.equal(value(hsbc, {amount:100}).net, 0);
    assert.equal(value(hsbc, {tap:false}).net, 0);
    assert.equal(value(hsbc, {mode:"local"}).net, 0);
    assert.equal(value(rewards).net, -9);
    assert.equal(value(rewards, {coles:false}).points, 9600);
    assert.equal(value(rewards, {amount:3000, count:3}).points, 16000 * 12);
    assert.equal(value(basic, {amount:3000, count:3}).points, 2500 * 12);
    assert.equal(value(basic, {amount:3, count:100}).points, 1200);
    assert.equal(value(basic, {amount:3, count:100}).reward, 0);
    assert.equal(value(basic, {mode:"local", amount:150, count:5}).net, 20);
    assert.deepEqual(value(rewards, {mode:"foreign", amount:120, count:3}),
      {points:4320, reward:20, charges:129.6, net:-208.6});
    assert.equal(value(rewards, {mode:"travel", amount:200, count:20}).net, -199);
    assert.equal(value(zero, {mode:"foreign"}).net, 0);
    for (const amount of [0, -1, 1.5, NaN, Infinity, 100001]) assert.equal(value(zero, {amount}), null);
    for (const key of ["fee", "fx", "cap", "rule"]) assert.equal(value({...rewards, [key]:null}), null);
    const state = {status:"unavailable", verified:"2026-12-25", attempted:"2027-01-23", fee:0, fx:2.5};
    const current = checkedCard(zero, state, "2027-01-23");
    assert(current.warning && !current.paused);
    assert.equal(value(current, {mode:"foreign"}).charges, 240);
    assert(checkedCard(zero, state, "2027-01-24").paused);
    assert(checkedCard(zero, {...state, status:"conflict"}, "2027-01-23").paused);
    assert(checkedCard(zero, undefined, "2027-01-23").paused);
    assert(!checkedCard(hsbc, {...state, verified:"2027-01-23", fx:0}, "2027-01-24").paused);
    assert(currentReview("2026-12-25", "2027-01-23"));
    for (const date of [null, "", "unknown", "2026-12-25", "2027-01-25", "2026-02-30"])
      assert(!currentReview(date, "2027-01-24"));
    """
    subprocess.run(["node", "-e", js + checks], check=True)


@pytest.mark.parametrize("key", ["hsbc", "zero", "basic", "rewards"])
def test_card_art_is_available_locally(key):
    client = TestClient(app)
    assert f'image: "{key}"' in client.get("/cards.js").text
    image = client.get(f"/card-{key}.png")
    assert image.headers["content-type"] == "image/png"
    assert image.content.startswith(b"\x89PNG\r\n\x1a\n")
