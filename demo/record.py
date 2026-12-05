"""Record a short demo video of the web page, for pull requests.

    uv run --group demo python demo/record.py --db /path/to/radar.db   # starts a local server on that data
    uv run --group demo python demo/record.py --url http://localhost:8000

Writes demo/out/web-ui.webm. Each click target is outlined for a moment first,
so a reviewer can follow what happens without sound or narration.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from playwright.sync_api import Locator, Page, sync_playwright

OUT = Path(__file__).parent / "out"
PAUSE_MS = 1100


@contextmanager
def local_server(db: Path):
    if not db.is_file():  # SQLite would quietly create an empty database and the demo would hang
        raise FileNotFoundError(db)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "RADAR_DATABASE_URL": f"sqlite:///{db.resolve()}"}
    # Fixed arguments only (this Python, a fixed module, a free port): no outside input.
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "uvicorn", "bank_rate_radar.api:app", "--port", str(port), "--log-level", "warning"],
        env=env,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(f"server exited with code {proc.returncode}")
            try:
                if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def point(page: Page, target: Locator) -> None:
    """Outline the element about to be used, so the viewer sees where to look."""
    target.scroll_into_view_if_needed()
    target.evaluate("e => { e.style.outline = '3px solid #f59e0b'; e.style.outlineOffset = '3px'; }")
    page.wait_for_timeout(700)
    target.evaluate("e => { e.style.outline = ''; }")


def click(page: Page, target: Locator) -> None:
    point(page, target)
    target.click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(PAUSE_MS)


def choose(page: Page, name: str, value: str, form: str = "#loan-filters") -> None:
    select = page.locator(f"{form} select[name={name}]")
    point(page, select)
    select.select_option(value)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(PAUSE_MS)


def walkthrough(page: Page, url: str) -> None:
    page.goto(url)
    page.wait_for_selector("#loans details")
    page.wait_for_timeout(1800)

    # Home loans: change LVR, then look at 2-year fixed, then who the top offer is for.
    choose(page, "lvr", "0.6")
    choose(page, "rate_type", "FIXED")
    choose(page, "term", "P2Y")
    click(page, page.locator("#loans details summary").first)
    page.wait_for_timeout(800)

    click(page, page.get_by_role("tab", name="Savings"))
    click(page, page.locator("#savings details summary").first)

    click(page, page.get_by_role("tab", name="Term deposits"))
    choose(page, "term", "P6M", form="#deposit-filters")

    click(page, page.get_by_role("tab", name="Rate changes"))
    page.mouse.wheel(0, 500)
    page.wait_for_timeout(PAUSE_MS)
    page.mouse.wheel(0, -500)
    page.wait_for_timeout(800)


def record(url: str) -> Path:
    OUT.mkdir(exist_ok=True)
    target = OUT / "web-ui.webm"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        size = {"width": 1100, "height": 760}
        context = browser.new_context(viewport=size, record_video_dir=str(OUT), record_video_size=size)
        page = context.new_page()
        try:
            walkthrough(page, url)
        finally:
            context.close()  # finishes writing the video
            browser.close()
        Path(page.video.path()).replace(target)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--db", type=Path, help="SQLite database to serve locally")
    where.add_argument("--url", help="An already running server")
    args = parser.parse_args()
    if args.url:
        path = record(args.url)
    else:
        with local_server(args.db) as url:
            path = record(url)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
