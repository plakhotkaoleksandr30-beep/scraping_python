"""
Fetch Lithuanian product names from Senukai.lt search by EAN.
Input and output: NameLT_filled.csv (column 1 = EAN, column 2 = Name LT).
Skips rows that already have a Name LT; scrapes only rows with empty name.
Uses SOCKS5 proxy (required for access). Runs a local HTTP proxy bridge so the
browser can use the authenticated SOCKS5 proxy.
"""

import argparse
import csv
import multiprocessing as mp
import re
import socket
import sys
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright
import socks

# SOCKS5 proxy (required for Senukai.lt access)
# Default proxy (also used as first entry in PROXIES list).
PROXY_HOST = "64.137.96.74"
PROXY_PORT = 6641
PROXY_USER = "flzhriue"
PROXY_PASS = "wap96mhlvq7a"

# List of proxies for multiprocessing. Each worker can use a different proxy.
# Fill this list with up to 10 different proxies if you want 10 workers with
# distinct endpoints.
PROXIES: list[dict] = [
    {
        "host": "31.59.20.176",
        "port": 6754,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "45.38.107.97",
        "port": 6014,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "198.105.121.200",
        "port": 6462,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "142.111.67.146",
        "port": 5611,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "23.95.150.145",
        "port": 6114,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "198.23.239.134",
        "port": 6540,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    {
        "host": "107.172.163.27",
        "port": 6543,
        "user": "flzhriue",
        "password": "wap96mhlvq7a",
    },
    # Example additional proxies (replace with your real ones):
    # {
    #     "host": "191.96.254.138",
    #     "port": 6185,
    #     "user": "user2",
    #     "password": "pass2",
    # },
    # ... add up to 10 total entries ...
]

# Local base port for proxy bridges (browser uses this; no auth needed)
LOCAL_PROXY_PORT = 18888

SEARCH_URL = "https://www.senukai.lt/paieska"
CSV_PATH = Path(__file__).parent / "NameLT_filled.csv"
# CSV: column 1 = EAN, column 2 = Name LT (product name)
EAN_COL = "ean"
NAME_COL = "Name LT"
REQUEST_DELAY = 1.0
WAIT_TIMEOUT_MS = 20000
# Short wait after finding link so title/text is in DOM
RENDER_WAIT_MS = 800
# Cookie banner: "Patvirtinti visus" = Accept all
COOKIE_ACCEPT_TIMEOUT_MS = 4000

# Set by proxy bridge thread so main can wait for it to be ready
_proxy_server_ready = threading.Event()


def _run_http_connect_proxy_bridge(listen_port: int, proxy_conf: dict):
    """Run a minimal HTTP CONNECT proxy that forwards via SOCKS5 with auth.

    proxy_conf keys: host, port, user, password
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", listen_port))
    server.listen(32)
    _proxy_server_ready.set()

    def handle_client(client_sock):
        remote = None
        try:
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = client_sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            first_line = buf.split(b"\r\n")[0].decode("ascii", errors="ignore")
            if not first_line.upper().startswith("CONNECT "):
                return
            parts = first_line.split()
            if len(parts) < 2:
                return
            host_port = parts[1]
            if ":" in host_port:
                host, port_str = host_port.rsplit(":", 1)
                port = int(port_str)
            else:
                host, port = host_port, 443
            remote = socks.socksocket(socket.AF_INET, socket.SOCK_STREAM)
            remote.set_proxy(
                socks.SOCKS5,
                proxy_conf["host"],
                proxy_conf["port"],
                username=proxy_conf.get("user") or None,
                password=proxy_conf.get("password") or None,
            )
            remote.settimeout(30)
            remote.connect((host, port))
            client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client_sock.setblocking(False)
            remote.setblocking(False)
            import select
            while True:
                r, _, _ = select.select([client_sock, remote], [], [], 30)
                if not r:
                    break
                for s in r:
                    try:
                        data = s.recv(65536)
                    except (BlockingIOError, socket.error):
                        continue
                    if not data:
                        return
                    other = remote if s is client_sock else client_sock
                    try:
                        other.sendall(data)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
        except Exception:
            pass
        finally:
            try:
                client_sock.close()
            except Exception:
                pass
            if remote:
                try:
                    remote.close()
                except Exception:
                    pass

    while True:
        try:
            client, _ = server.accept()
            t = threading.Thread(target=handle_client, args=(client,), daemon=True)
            t.start()
        except (OSError, socket.error):
            break
    server.close()


def _dismiss_cookie_banner(page) -> None:
    """Click 'Patvirtinti visus' (Accept all) on the cookie consent banner if present."""
    try:
        # Button text: "Patvirtinti visus" or similar accept-all
        btn = page.get_by_role("button", name=re.compile(r"Patvirtinti visus|Accept all", re.I))
        btn.click(timeout=COOKIE_ACCEPT_TIMEOUT_MS)
        page.wait_for_timeout(500)
    except Exception:
        pass


def get_product_name_from_search(ean: str, page) -> str | None:
    """Open Senukai search for EAN and return first product name (Lithuanian).
    Page structure (from DevTools): <p data-test="ksd-typography" title="..." aria-label="...">
      <a data-test="ksd-link" href="/p/...">Product name</a></p>
    """
    url = f"{SEARCH_URL}?q={ean}"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=WAIT_TIMEOUT_MS)
    except Exception as e:
        print(f"  Navigate error for EAN {ean}: {e}")
        return None

    # Dismiss cookie banner so it doesn't cover or affect the product card
    _dismiss_cookie_banner(page)

    # Give the page a short moment to render search results.
    page.wait_for_timeout(RENDER_WAIT_MS)

    # Primary strategy: read the Lithuanian product name directly from the
    # <p> element's aria-label, which already contains the full NameLT.
    #
    # Example:
    # <p class="MuiTypography-root ..."
    #    aria-label="Prožektorius be judesio daviklio, ...">
    #   <a ... href="/p/...">Prožektorius be judesio daviklio, ...</a>
    # </p>
    try:
        p_elems = page.query_selector_all(
            "p[data-test='ksd-typography'][aria-label]"
        )
        for p in p_elems:
            # Make sure this typography element is for a real product link (/p/)
            link = p.query_selector("a[href*='/p/']")
            if not link:
                continue
            aria = (p.get_attribute("aria-label") or "").strip()
            if aria and len(aria) > 2:
                return aria
    except Exception:
        pass

    # Fallback: old behaviour based on product links.
    links = page.query_selector_all("a[href*='/p/']")
    if not links:
        return None

    for link in links:
        href = link.get_attribute("href") or ""
        if "/p/" not in href:
            continue
        try:
            name = link.evaluate("""
                (el) => {
                    const p = el.closest('p');
                    if (p) {
                        const t = p.getAttribute('aria-label') || p.getAttribute('title') || '';
                        if (t) return t.trim();
                    }
                    return (el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent || '').trim();
                }
            """)
            if name and isinstance(name, str) and len(name) > 2:
                return name
        except Exception:
            pass

        text = (link.inner_text() or "").strip()
        if text and len(text) > 2:
            return text

        match = re.search(r"/p/([^/?]+)", href)
        if match:
            slug = match.group(1)
            name = slug.replace("-", " ")
            if len(name) > 2:
                return name

    return None


def _scrape_chunk_worker(args):
    """Worker process: scrape a small chunk of EANs using its own proxy & browser."""
    chunk, local_port, proxy_conf = args  # chunk: list[(row_idx, ean)]
    results: list[tuple[int, str, str | None]] = []

    # Start a local HTTP CONNECT -> SOCKS5 proxy bridge on a worker-specific port
    proxy_thread = threading.Thread(
        target=_run_http_connect_proxy_bridge,
        args=(local_port, proxy_conf),
        daemon=True,
    )
    proxy_thread.start()
    _proxy_server_ready.wait(timeout=5)

    local_proxy_url = f"http://127.0.0.1:{local_port}"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--lang=lt"],
            )
            context = browser.new_context(
                locale="lt-LT",
                proxy={"server": local_proxy_url},
            )
            page = context.new_page()
            page.set_extra_http_headers(
                {"Accept-Language": "lt,en;q=0.9"}
            )

            for row_idx, ean in chunk:
                name = None
                try:
                    name = get_product_name_from_search(ean, page)
                except Exception:
                    name = None
                results.append((row_idx, ean, name))
                time.sleep(REQUEST_DELAY)

            context.close()
            browser.close()
    except Exception:
        # In case of a fatal error in this worker, mark remaining EANs as failed.
        for row_idx, ean in chunk:
            results.append((row_idx, ean, None))

    return results


def main():
    # Avoid Windows console encoding crashes when printing Lithuanian names.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="Fetch Senukai product names by EAN from NameLT_filled.csv"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Process only first N rows with empty name (0 = all).",
    )
    parser.add_argument(
        "--start-line",
        type=int,
        default=2,
        help=(
            "Start from this CSV line number (1 = header, 2 = first data row). "
            "Useful to continue after a known line."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of worker processes for parallel scraping (1 = no multiprocessing).",
    )
    args = parser.parse_args()

    if not CSV_PATH.exists():
        print(f"Input file not found: {CSV_PATH}")
        return

    # Load entire CSV: preserve header and all rows
    rows: list[dict] = []
    with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [EAN_COL, NAME_COL])
        # Name LT column: use exact header if present (e.g. "Name LT")
        name_col = NAME_COL
        if fieldnames and NAME_COL not in fieldnames and len(fieldnames) >= 2:
            name_col = fieldnames[1]
        for row in reader:
            rows.append(row)

    # Index of rows that need scraping (empty Name LT, valid EAN), honoring --start-line
    to_scrape: list[int] = []
    for i, row in enumerate(rows):
        file_line = i + 2  # +1 for 1-based, +1 for header row
        if file_line < args.start_line:
            continue
        ean = (row.get(EAN_COL) or "").strip()
        name = (row.get(name_col) or "").strip()
        if not ean or ean.lower() == "ean":
            continue
        if name:
            continue
        to_scrape.append(i)

    total_missing = len(to_scrape)
    print(f"Loaded {len(rows)} rows from {CSV_PATH.name}; {total_missing} rows need scraping.")

    if total_missing == 0:
        print("Nothing to scrape. Done.")
        return

    if args.limit:
        to_scrape = to_scrape[: args.limit]
        print(f"Processing first {len(to_scrape)} of them (--limit={args.limit}).")
    filled = 0
    failed = 0

    # Sequential mode (default, workers=1): keep original behaviour.
    if args.workers <= 1:
        local_proxy_url = f"http://127.0.0.1:{LOCAL_PROXY_PORT}"
        # Use the first proxy configuration for sequential mode.
        main_proxy = PROXIES[0]
        print(
            "Starting local proxy bridge -> SOCKS5",
            f"{main_proxy['host']}:{main_proxy['port']}",
            "..."
        )
        proxy_thread = threading.Thread(
            target=_run_http_connect_proxy_bridge,
            args=(LOCAL_PROXY_PORT, main_proxy),
            daemon=True,
        )
        proxy_thread.start()
        _proxy_server_ready.wait(timeout=5)
        print("Proxy bridge ready. Using browser via", local_proxy_url)

        proxy = {"server": local_proxy_url}

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--lang=lt"],
            )
            context = browser.new_context(
                locale="lt-LT",
                proxy=proxy,
            )
            page = context.new_page()
            page.set_extra_http_headers(
                {"Accept-Language": "lt,en;q=0.9"}
            )

            for idx, row_idx in enumerate(to_scrape):
                row = rows[row_idx]
                ean = (row.get(EAN_COL) or "").strip()

                name = get_product_name_from_search(ean, page)
                if name:
                    row[name_col] = name
                    filled += 1
                    display = name[:70] + "..." if len(name) > 70 else name
                    print(f"  [{idx + 1}/{len(to_scrape)}] EAN {ean} -> {display}")
                else:
                    failed += 1
                    print(f"  [{idx + 1}/{len(to_scrape)}] EAN {ean} -> (no result)")

                time.sleep(REQUEST_DELAY)

                # Save CSV periodically and at the end
                if (idx + 1) % 50 == 0 or idx + 1 == len(to_scrape):
                    tmp_path = CSV_PATH.with_suffix(".tmp")
                    with tmp_path.open("w", newline="", encoding="utf-8") as f_out:
                        writer = csv.DictWriter(f_out, fieldnames=fieldnames)
                        writer.writeheader()
                        writer.writerows(rows)
                    tmp_path.replace(CSV_PATH)
                    print(f"  Saved {CSV_PATH.name}")
    else:
        # Multiprocessing mode: split EANs into chunks, each handled by a worker process.
        print(f"Running in parallel with {args.workers} worker processes...")

        # Prepare (row_idx, ean) list
        items: list[tuple[int, str]] = []
        for row_idx in to_scrape:
            ean = (rows[row_idx].get(EAN_COL) or "").strip()
            if not ean:
                continue
            items.append((row_idx, ean))

        if not items:
            print("Nothing to scrape after filtering EANs.")
            return

        # Chunk items so each worker gets a small batch to amortize browser startup cost.
        num_workers = max(1, min(args.workers, len(PROXIES)))
        if args.workers > len(PROXIES):
            print(
                f"Requested {args.workers} workers but only {len(PROXIES)} proxies "
                "are configured; limiting workers to number of proxies."
            )
        chunk_size = max(1, len(items) // (num_workers * 4) or 1)
        tasks: list[tuple[list[tuple[int, str]], int, dict]] = []
        base_port = LOCAL_PROXY_PORT
        proxy_cycle = PROXIES[:num_workers] if num_workers > 0 else []
        for idx, start in enumerate(range(0, len(items), chunk_size)):
            chunk = items[start : start + chunk_size]
            # Use a different local port per worker task to avoid bind conflicts.
            local_port = base_port + len(tasks)
            proxy_conf = proxy_cycle[idx % num_workers]
            tasks.append((chunk, local_port, proxy_conf))

        total = len(items)
        processed = 0

        with mp.Pool(processes=num_workers) as pool:
            for results in pool.imap_unordered(_scrape_chunk_worker, tasks):
                for (row_idx, ean, name) in results:
                    processed += 1
                    if name:
                        rows[row_idx][name_col] = name
                        filled += 1
                        display = name[:70] + "..." if len(name) > 70 else name
                        print(f"  [{processed}/{total}] EAN {ean} -> {display}")
                    else:
                        failed += 1
                        print(f"  [{processed}/{total}] EAN {ean} -> (no result)")

        # Save final CSV once after all workers finish.
        tmp_path = CSV_PATH.with_suffix(".tmp")
        with tmp_path.open("w", newline="", encoding="utf-8") as f_out:
            writer = csv.DictWriter(f_out, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        tmp_path.replace(CSV_PATH)
        print(f"  Saved {CSV_PATH.name}")

    print(f"Done. Filled: {filled}, No result: {failed}")


if __name__ == "__main__":
    main()
