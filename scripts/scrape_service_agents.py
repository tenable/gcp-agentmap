#!/usr/bin/env python3
"""
Scrape GCP service-agent cross-service permissions from the public IAM docs.

Produces the CSV that build.py consumes:

    Source Service, Role, Permission, Dependency

  - Source Service : the GCP service whose docs page lists the service agent (e.g. "aiplatform")
  - Role           : the service-agent role (e.g. "roles/aiplatform.serviceAgent")
  - Permission     : a single IAM permission the role holds (e.g. "storage.objects.get")
  - Dependency     : the service the permission acts on — the permission's prefix

Only *cross-service* permissions are emitted (Dependency != Source Service), because
that reach-into-other-services surface is what AgentMap visualizes.

Attribution model (deliberate):
  A role's "Source Service" is the service whose role-reference page documents it,
  NOT the role's own name prefix. Some agents are documented under a sibling service
  (e.g. roles/meshconfig.serviceAgent appears on the "anthosservicemesh" page), and
  the app groups the graph by that documenting service.

How it works (two stages):

  1. Discover the list of services to scrape from the index page
         https://cloud.google.com/iam/docs/service-agents
     Every "roles/<service>.<name>" listed there contributes its <service> prefix to
     the set of pages worth visiting.

  2. For each service, fetch its role-reference page
         https://cloud.google.com/iam/docs/roles-permissions/<service>
     and, for every role on the page that looks like a service agent (its description
     cell carries a "service agents" warning box, or its heading says "Service Agent"),
     record that role's cross-service permissions attributed to *this* page's service.

Dependencies: requests + beautifulsoup4.  Install with:

    pip install requests beautifulsoup4

Usage:
    python3 scripts/scrape_service_agents.py                 # -> data/all_agents_df.csv
    python3 scripts/scrape_service_agents.py --out /tmp/x.csv --delay 0.5 --workers 8
    python3 scripts/scrape_service_agents.py --keep-same-service   # don't filter cross-service
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError as e:  # pragma: no cover - guidance only
    sys.exit(
        f"Missing dependency: {e.name}\n"
        "Install with:  pip install requests beautifulsoup4"
    )

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "all_agents_df.csv"

INDEX_URL = "https://cloud.google.com/iam/docs/service-agents"
ROLE_PAGE = "https://cloud.google.com/iam/docs/roles-permissions/{service}"

# A real User-Agent is required or Google serves a block page.
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

ROLE_RE = re.compile(r"roles/[\w.]+")


def fetch(session: requests.Session, url: str, retries: int = 3, timeout: int = 30) -> str:
    """GET with a couple of retries; raises on repeated failure."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            last = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to fetch {url}: {last}")


def discover_services(session: requests.Session) -> list[str]:
    """
    Return the sorted set of service names to scrape.

    The index page names each granted service-agent role; the service whose page we
    should visit is the token between "roles/" and the first dot. (The role may end up
    documented on a *different* service's page — that's resolved per-page in stage 2 —
    but this prefix set is what tells us which pages exist to look at.)
    """
    soup = BeautifulSoup(fetch(session, INDEX_URL), "html.parser")
    services: set[str] = set()

    for table in soup.find_all("table"):
        for row in table.find_all("tr")[1:]:  # skip header
            cols = row.find_all("td")
            if len(cols) < 2:
                continue
            role = None
            for code in cols[1].find_all("code"):
                m = ROLE_RE.fullmatch(code.get_text(strip=True))
                if m:
                    role = m.group(0)
                    break
            if role is None:
                m = ROLE_RE.search(cols[1].get_text(" ", strip=True))
                role = m.group(0) if m else None
            if not role:
                continue
            services.add(role.split("/", 1)[1].split(".", 1)[0])

    return sorted(services)


def is_service_agent(desc_cell) -> bool:
    """
    A role documented on a page is a service agent if its description cell carries a
    "service agents" warning box, or its heading calls it a Service Agent. This is what
    pins the role to *this* page's service.
    """
    warning = desc_cell.find("aside", class_="warning")
    if warning and "service agents" in warning.get_text().lower():
        return True
    title = desc_cell.find("h4")
    if title and "Service Agent" in title.get_text():
        return True
    return False


def scrape_service(
    session: requests.Session,
    service: str,
    keep_same_service: bool,
) -> list[tuple[str, str, str, str]]:
    """
    Read one service's role-reference page and return (service, role, perm, dep) rows
    for every service-agent role documented on it.
    """
    url = ROLE_PAGE.format(service=service)
    try:
        soup = BeautifulSoup(fetch(session, url), "html.parser")
    except RuntimeError as e:
        print(f"  ! {service}: {e}", file=sys.stderr)
        return []

    rows: list[tuple[str, str, str, str]] = []
    for tr in soup.find_all("tr"):
        desc = tr.find("td", class_="role-description")
        perms = tr.find("td", class_="role-permissions")
        if not desc or not perms:
            continue
        if not is_service_agent(desc):
            continue

        code = desc.find("code")
        role_id = code.get_text(strip=True) if code else None
        if not role_id or not ROLE_RE.fullmatch(role_id):
            continue

        for tag in perms.find_all("code"):
            perm = tag.get_text(strip=True)
            if "*" in perm or "." not in perm:  # skip wildcards / malformed
                continue
            dep = perm.split(".", 1)[0]
            if not keep_same_service and dep == service:
                continue
            rows.append((service, role_id, perm, dep))

    return rows


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="output CSV path")
    ap.add_argument("--workers", type=int, default=6, help="concurrent page fetches")
    ap.add_argument("--delay", type=float, default=0.0, help="seconds to sleep between fetches (be polite)")
    ap.add_argument("--keep-same-service", action="store_true",
                    help="also emit permissions that stay within the owning service")
    ap.add_argument("--limit", type=int, default=0, help="scrape only the first N services (debugging)")
    args = ap.parse_args()

    session = requests.Session()

    print(f"Discovering services from {INDEX_URL} …")
    try:
        services = discover_services(session)
    except RuntimeError as e:
        print(f"error: could not fetch the service-agents index: {e}", file=sys.stderr)
        return 1
    if not services:
        print(
            "error: no services found on the index page — its HTML structure may have "
            "changed. Refusing to write an empty CSV.",
            file=sys.stderr,
        )
        return 1
    print(f"  found {len(services)} services to scrape")
    if args.limit:
        services = services[: args.limit]

    all_rows: list[tuple[str, str, str, str]] = []

    def work(service: str) -> list[tuple[str, str, str, str]]:
        if args.delay:
            time.sleep(args.delay)
        return scrape_service(session, service, args.keep_same_service)

    # Concurrency speeds up ~150 page fetches; keep it modest to stay polite.
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(work, s): s for s in services}
        for i, fut in enumerate(as_completed(futures), 1):
            service = futures[fut]
            rows = fut.result()
            all_rows.extend(rows)
            print(f"  [{i}/{len(services)}] {service}: {len(rows)} rows")

    # Deduplicate and sort for a stable, diff-friendly CSV.
    unique = sorted(set(all_rows))

    # Guard against clobbering a good dataset when a docs markup change makes every
    # page parse to nothing.
    if not unique:
        print(
            "error: scraped 0 rows — the docs HTML structure may have changed. "
            f"Leaving {args.out} untouched.",
            file=sys.stderr,
        )
        return 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Explicit LF line terminator so the CSV matches the repo's existing file and
    # stays diff-friendly across platforms (csv defaults to CRLF).
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["Source Service", "Role", "Permission", "Dependency"])
        w.writerows(unique)

    services_out = {r[0] for r in unique}
    roles_out = {r[1] for r in unique}
    deps_out = {r[3] for r in unique}
    perms_out = {r[2] for r in unique}

    print(f"\nWrote {len(unique)} rows to {out_path}")
    print(f"  {len(services_out)} services, {len(roles_out)} agent roles, "
          f"{len(deps_out)} dependencies, {len(perms_out)} unique permissions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
