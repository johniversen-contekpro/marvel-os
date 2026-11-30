#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Marvel OS - connecteur source #5 : meetings HubSpot (AI Notetaker) -> Neon.

Le HubSpot AI Notetaker pousse ses summaries dans hs_ai_summary sur l'objet
meetings (distinct des calls). Ce connecteur tire ces meetings et les ingere
dans documents (source=hubspot_meeting) avec la meme logique que les calls :
  - forward-only : cutoff = MAX(date) des fiches Chorus
  - garde-fou : rattache a un deal OU une company (pas les internes)
  - marque : deduite du titre + summary (Mobile/Modular Culinaire)
  - idempotent (upsert sur source_id = id du meeting HubSpot)
  - themes : laisses vides -> tag_themes.py les pose apres

Usage : python ingest_hubspot_meetings.py
        DRY_RUN=1 python ingest_hubspot_meetings.py
"""
import os
import re
import json
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_env_local():
    f = HERE / ".env.local"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
        if m:
            os.environ.setdefault(m.group(1), m.group(2).strip().strip('"').strip("'"))


_load_env_local()
if os.environ.get("DATABASE_URL_UNPOOLED"):
    os.environ["DATABASE_URL"] = os.environ["DATABASE_URL_UNPOOLED"]

TOKEN = os.environ.get("HUBSPOT_ACCESS_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("[!] HUBSPOT_ACCESS_TOKEN manquant (.env.local)")

import db  # noqa: E402

if not db.IS_POSTGRES:
    raise SystemExit("[!] DATABASE_URL (Neon/Postgres) requis pour ce connecteur")

HDR = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")


def _get(url):
    req = urllib.request.Request(url, headers=HDR)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=HDR, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _assoc_first(meeting_id, target):
    try:
        res = _get(f"https://api.hubapi.com/crm/v3/objects/meetings/{meeting_id}/associations/{target}")
        r = res.get("results", [])
        return r[0]["id"] if r else None
    except urllib.error.HTTPError:
        return None


def _owners_map():
    out = {}
    for o in _get("https://api.hubapi.com/crm/v3/owners?limit=100").get("results", []):
        out[str(o.get("id"))] = f"{o.get('firstName', '')} {o.get('lastName', '')}".strip()
    return out


def clean_summary(raw):
    """hs_ai_summary est deja du texte brut — juste normaliser."""
    if not raw or len(raw.strip()) < 80:
        return None
    t = re.sub(r"[ \t]+", " ", raw.strip())
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t


COLS = ["source", "source_id", "doc_type", "title", "date", "entity",
        "brand", "status", "themes", "body", "raw_meta", "updated_at"]


def upsert(conn, vals):
    ph = ", ".join(["%s"] * len(COLS))
    keep = ("source", "source_id", "themes")
    sql = (f"INSERT INTO documents ({', '.join(COLS)}) VALUES ({ph}) "
           f"ON CONFLICT (source, source_id) DO UPDATE SET "
           + ", ".join(f"{c}=EXCLUDED.{c}" for c in COLS if c not in keep))
    cur = conn.cursor()
    cur.execute(sql, vals)


def main():
    conn = db.get_conn()
    cur = conn.cursor()

    # cutoff = derniere fiche Chorus (meme logique que ingest_hubspot_calls)
    cur.execute("SELECT MAX(date) FROM documents WHERE source='chorus'")
    cutoff = cur.fetchone()[0] or "2026-09-18"
    cutoff_ms = int(datetime.strptime(str(cutoff)[:10], "%Y-%m-%d")
                    .replace(tzinfo=timezone.utc).timestamp() * 1000)
    print(f"[INFO] cutoff = {cutoff} ; on ingere les meetings AI summary APRES.")

    owners = _owners_map()
    cur.execute("SELECT hs_id, brand, dealname FROM deals")
    deals = {r[0]: {"brand": r[1], "dealname": r[2]} for r in cur.fetchall()}

    # Pull meetings avec hs_ai_summary non vide
    props = ["hs_timestamp", "hs_meeting_title", "hs_ai_summary",
             "hs_meeting_outcome", "hs_attendee_owner_ids", "hs_meeting_source"]
    body = {
        "limit": 100,
        "sorts": [{"propertyName": "hs_timestamp", "direction": "ASCENDING"}],
        "properties": props,
        "filterGroups": [{"filters": [
            {"propertyName": "hs_ai_summary", "operator": "HAS_PROPERTY"},
            {"propertyName": "hs_timestamp", "operator": "GT", "value": str(cutoff_ms)},
        ]}],
    }
    results, after = [], None
    while True:
        if after:
            body["after"] = after
        data = _post("https://api.hubapi.com/crm/v3/objects/meetings/search", body)
        results.extend(data.get("results", []))
        after = data.get("paging", {}).get("next", {}).get("after")
        if not after:
            break
        time.sleep(0.12)

    print(f"[INFO] {len(results)} meeting(s) candidat(s) (AI summary + apres cutoff).")
    now = datetime.now(timezone.utc).isoformat()
    kept = unlinked = 0

    for m in results:
        p = m.get("properties", {})
        summ = clean_summary(p.get("hs_ai_summary"))
        if not summ:
            continue
        mid = m["id"]
        ts = p.get("hs_timestamp", "")
        date = ts[:10] if ts else ""

        deal_id = _assoc_first(mid, "deals")
        comp_id = _assoc_first(mid, "companies")
        if not deal_id and not comp_id:
            unlinked += 1
            continue

        dmeta = deals.get(deal_id, {})
        entity = ""
        if comp_id:
            try:
                entity = _get(f"https://api.hubapi.com/crm/v3/objects/companies/{comp_id}"
                              f"?properties=name")["properties"].get("name") or ""
            except urllib.error.HTTPError:
                entity = ""
        if not entity:
            entity = dmeta.get("dealname") or ""

        raw_title = (p.get("hs_meeting_title") or "").strip()
        title = raw_title or f"Meeting {date} — {entity or mid}"

        blob = f"{title} {summ}".lower()
        mob = "mobile culinaire" in blob or "mobile kitchen" in blob or "trailer kitchen" in blob
        mod = "modular culinaire" in blob or "modular kitchen" in blob or "modular container" in blob
        brand = "mobile" if mob and not mod else "modular" if mod and not mob \
            else ("multi" if mob and mod else "")

        owner_ids = p.get("hs_attendee_owner_ids") or ""
        raw_meta = json.dumps({
            "hs_meeting_id": mid,
            "owner": owners.get(str(owner_ids).split(";")[0].strip(), ""),
            "deal_id": deal_id,
            "outcome": p.get("hs_meeting_outcome"),
            "source": "hubspot_meeting_ai_notetaker",
        }, ensure_ascii=False)

        vals = ["hubspot_meeting", mid, "call_sheet", title, date, entity,
                brand, "fait", "", summ, raw_meta, now]
        kept += 1
        if DRY_RUN:
            print(f"  [{date}] brand={brand or '?':7} | {entity[:28]:28} | {title[:45]}")
            print(f"           {summ[:160].replace(chr(10), ' ')}...")
        else:
            upsert(conn, vals)

    if not DRY_RUN:
        conn.commit()
    conn.close()
    verb = "simule" if DRY_RUN else "ingere"
    print(f"\n[FAIT] {kept} meeting(s) HubSpot {verb} (source=hubspot_meeting) | "
          f"{unlinked} non rattache(s) ecarte(s).")


if __name__ == "__main__":
    main()
