#!/usr/bin/env python3
"""
Puslapio lankomumo žurnalas: GoatCounter statistika -> repozitorijos aplankas stats/.

  stats/lankomumas.csv  – visa istorija: data, lankytojai, valandos, kuriomis lankytasi
  stats/README.md       – patogi lentelė GitHub'e (paskutinės 60 dienų)

Reikia: config.yaml -> goatcounter.code ir GitHub secret GOATCOUNTER_TOKEN.
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATS_DIR = ROOT / "stats"
CSV_PATH = STATS_DIR / "lankomumas.csv"
MD_PATH = STATS_DIR / "README.md"
FIELDS = ["data", "lankytojai", "valandos"]


def fetch(code: str, token: str, days: int) -> list[dict]:
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    start = (end - timedelta(days=days)).replace(hour=0)
    r = requests.get(
        f"https://{code}.goatcounter.com/api/v0/stats/total",
        params={"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")},
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=30,
    )
    if r.status_code in (401, 403):
        sys.exit(f"GoatCounter atmetė raktą (HTTP {r.status_code}). Patikrinkite GOATCOUNTER_TOKEN ir jo teises.")
    r.raise_for_status()
    rows = []
    for s in r.json().get("stats", []):
        hourly = s.get("hourly") or []
        hours = [f"{h:02d}" + (f"×{n}" if n > 1 else "") for h, n in enumerate(hourly) if n]
        rows.append({"data": s.get("day", "")[:10], "lankytojai": int(s.get("daily") or 0),
                     "valandos": " ".join(hours)})
    return rows


def load_csv() -> dict[str, dict]:
    if not CSV_PATH.exists():
        return {}
    with CSV_PATH.open(encoding="utf-8") as f:
        return {r["data"]: r for r in csv.DictReader(f)}


def write(all_rows: dict[str, dict], code: str):
    STATS_DIR.mkdir(exist_ok=True)
    days = sorted(all_rows, reverse=True)
    with CSV_PATH.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for d in days:
            w.writerow({k: all_rows[d].get(k, "") for k in FIELDS})

    def total(n):
        return sum(int(all_rows[d]["lankytojai"] or 0) for d in days[:n])

    visited = [d for d in days if int(all_rows[d]["lankytojai"] or 0) > 0]
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Vilnius")).strftime("%Y-%m-%d %H:%M")
    lines = [
        "# Puslapio lankomumas", "",
        f"Atnaujinta: {now} (Vilniaus laiku). Šaltinis: GoatCounter "
        f"([išsamus skydelis](https://{code}.goatcounter.com)).", "",
        "| Laikotarpis | Lankytojai |", "|---|---|",
        f"| Šiandien | {total(1)} |", f"| 7 dienos | {total(7)} |", f"| 30 dienų | {total(30)} |",
        f"| Iš viso žurnale | {total(len(days))} |", "",
        f"Paskutinį kartą atidaryta: **{visited[0] if visited else 'dar nebuvo'}**", "",
        "## Pagal dienas (paskutinės 60)", "",
        "„Valandos“ – kuriomis valandomis puslapis atidarytas (pagal GoatCounter nustatymuose pasirinktą laiko juostą); "
        "×2 – du lankytojai tą valandą.", "",
        "| Data | Lankytojai | Valandos |", "|---|---|---|",
    ]
    for d in days[:60]:
        r = all_rows[d]
        lines.append(f"| {d} | {r['lankytojai']} | {r.get('valandos') or '—'} |")
    lines += ["", "Visa istorija: [lankomumas.csv](lankomumas.csv)", ""]
    MD_PATH.write_text("\n".join(lines), encoding="utf-8")


def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    code = ((cfg.get("goatcounter") or {}).get("code") or "").strip()
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    if not code or not token:
        print("Lankomumo statistika praleista: nenurodytas goatcounter.code arba GOATCOUNTER_TOKEN.")
        return 0
    rows = load_csv()
    for r in fetch(code, token, days=int((cfg.get("goatcounter") or {}).get("days", 35))):
        rows[r["data"]] = r  # naujausi duomenys perrašo tos dienos įrašą
    write(rows, code)
    print(f"Lankomumo žurnalas atnaujintas: {len(rows)} dienų, šiandien {rows.get(max(rows), {}).get('lankytojai')}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
