#!/usr/bin/env python3
"""
AgentMap build script.

Reads a GCP service-agent permissions CSV and produces a single, fully
self-contained `dist/index.html` that works offline (D3 + data inlined).

CSV schema (header row required):
    Source Service, Role, Permission, Dependency

  - Source Service : the GCP service that owns the service agent (e.g. "aiplatform")
  - Role           : the service agent role granted to it (e.g. "roles/aiplatform.serviceAgent")
  - Permission     : a single IAM permission held by that role (e.g. "storage.objects.get")
  - Dependency     : the service the permission acts upon (always the permission's prefix)

Graph model produced for the viewer:
    Root -> Service -> Role (service agent) -> Dependency (service it can touch)

Each dependency is attached under exactly one "primary" parent role (the
lexicographically first role that references it) to form a clean spine; every
other role->dependency relationship is emitted as an "extra" link so no edges
are lost.

Usage:
    python3 build.py                         # uses data/all_agents_df.csv -> dist/index.html
    python3 build.py --csv path.csv --out dist/index.html
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REQUIRED_COLS = ["Source Service", "Role", "Permission", "Dependency"]


def role_id(service: str, role: str) -> str:
    return f"role:{service}:{role}"


def svc_id(service: str) -> str:
    return f"svc:{service}"


def dep_id(dep: str) -> str:
    return f"dep:{dep}"


def read_rows(csv_path: Path):
    """Read the CSV using the stdlib so the build has zero dependencies."""
    import csv

    with csv_path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in REQUIRED_COLS if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(
                f"CSV missing required columns: {missing}\n"
                f"Found: {reader.fieldnames}"
            )
        rows = []
        for r in reader:
            svc = (r.get("Source Service") or "").strip()
            role = (r.get("Role") or "").strip()
            perm = (r.get("Permission") or "").strip()
            dep = (r.get("Dependency") or "").strip()
            if svc and role and perm and dep:
                rows.append((svc, role, perm, dep))
    return rows


def build_graph(rows):
    services = set()
    perms_by_role = defaultdict(set)
    perms_by_dep = defaultdict(set)
    deps_by_role = defaultdict(set)

    for svc, role, perm, dep in rows:
        services.add(svc)
        rid = role_id(svc, role)
        did = dep_id(dep)
        perms_by_role[rid].add(perm)
        perms_by_dep[did].add(perm)
        deps_by_role[rid].add(did)

    services = sorted(services)
    all_deps = sorted({d for deps in deps_by_role.values() for d in deps})
    roles_sorted = sorted(deps_by_role.keys())

    # Deterministic primary parent for each dependency: first role (lexical).
    primary_role_for_dep = {}
    for d in all_deps:
        for r in roles_sorted:
            if d in deps_by_role[r]:
                primary_role_for_dep[d] = r
                break

    roles_by_service = defaultdict(list)
    for rid in deps_by_role:
        roles_by_service[rid.split(":", 2)[1]].append(rid)

    tree = {"id": "root:Root", "name": "Root", "children": []}
    for svc in services:
        svc_node = {"id": svc_id(svc), "name": svc, "children": []}
        for rid in sorted(roles_by_service.get(svc, [])):
            role_node = {
                "id": rid,
                "name": rid.split(":", 2)[2],
                "children": [],
            }
            for d in sorted(deps_by_role[rid]):
                if primary_role_for_dep.get(d) == rid:
                    role_node["children"].append({"id": d, "name": d.split(":", 1)[1]})
            svc_node["children"].append(role_node)
        tree["children"].append(svc_node)

    extra = []
    for rid, deps in deps_by_role.items():
        for d in deps:
            if primary_role_for_dep.get(d) != rid:
                extra.append({"source": rid, "target": d})
    extra.sort(key=lambda x: (x["source"], x["target"]))

    perms = {}
    for rid, pset in perms_by_role.items():
        perms[rid] = sorted(pset)
    for did, pset in perms_by_dep.items():
        perms[did] = sorted(pset)

    report = {
        "rows": len(rows),
        "services": len(services),
        "roles": len(deps_by_role),
        "unique_deps": len(all_deps),
        "unique_perms": len({p for _, _, p, _ in rows}),
        "extra_links": len(extra),
    }

    # --- integrity checks -------------------------------------------------
    spine_dep_counts = defaultdict(int)
    for svc_node in tree["children"]:
        for rnode in svc_node["children"]:
            for c in rnode["children"]:
                if c["id"].startswith("dep:"):
                    spine_dep_counts[c["id"]] += 1
    dups = {k: v for k, v in spine_dep_counts.items() if v > 1}
    missing = [d for d in all_deps if spine_dep_counts.get(d, 0) == 0]
    if dups:
        raise SystemExit(f"Integrity error: dependency appears twice in spine: {dups}")
    if missing:
        raise SystemExit(f"Integrity error: dependencies missing from spine: {missing[:10]}")

    return {"tree": tree, "extra": extra, "perms": perms, "report": report}


def inline(template: str, marker: str, payload: str) -> str:
    if marker not in template:
        raise SystemExit(f"Template is missing required marker: {marker}")
    return template.replace(marker, payload)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default=str(ROOT / "data" / "all_agents_df.csv"))
    ap.add_argument("--template", default=str(ROOT / "src" / "template.html"))
    ap.add_argument("--d3", default=str(ROOT / "src" / "d3.v7.min.js"))
    ap.add_argument("--out", default=str(ROOT / "dist" / "index.html"))
    args = ap.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise SystemExit(f"CSV not found: {csv_path}")

    rows = read_rows(csv_path)
    bundle = build_graph(rows)

    template = Path(args.template).read_text(encoding="utf-8")
    d3_src = Path(args.d3).read_text(encoding="utf-8")

    # JSON gets embedded inside a <script type="application/json"> block.
    # Escape "</" so a permission string can never terminate the script tag early.
    data_json = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
    data_json = data_json.replace("</", "<\\/")

    html = template
    html = inline(html, "/*__D3_SOURCE__*/", d3_src)
    html = inline(html, "__DATA_BUNDLE__", data_json)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")

    r = bundle["report"]
    size_kb = out_path.stat().st_size / 1024
    print(f"Built {out_path}  ({size_kb:.0f} KB, self-contained)")
    print(
        f"  {r['services']} services, {r['roles']} roles, "
        f"{r['unique_deps']} dependencies, {r['unique_perms']} unique permissions, "
        f"{r['rows']} rows, {r['extra_links']} cross-links"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
