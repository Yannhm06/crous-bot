"""
CROUS Bot - Surveille les logements CROUS disponibles (trouverunlogement.lescrous.fr,
accessible depuis messervices.etudiant.gouv.fr) et envoie une notification Discord
pour chaque nouveau logement qui apparait dans les zones configurees.

Usage :
    python crous_bot.py            # boucle infinie (verifie toutes les N secondes)
    python crous_bot.py --once     # une seule verification puis quitte
    python crous_bot.py --test     # envoie un message de test sur Discord
"""

from __future__ import annotations

import argparse
import json
import re
import logging
import os
import sys
import time
from pathlib import Path

import requests

BASE_URL = "https://trouverunlogement.lescrous.fr"
MEDIA_URL = "https://trouverunlogement.lescrous.fr/media/cache/resolve/preview/"
HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"
DEFAULT_CONFIG_FILE = HERE / "config.example.json"
# DATA_DIR : dossier persistant (volume) pour l'historique et les logs quand le bot est heberge.
DATA_DIR = Path(os.environ.get("DATA_DIR", HERE))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SEEN_FILE = DATA_DIR / "seen.json"

OCCUPATION_LABELS = {"alone": "Seul", "couple": "Couple", "house_sharing": "Colocation"}

log = logging.getLogger("crous")
session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
})


# --------------------------------------------------------------------------- config
def load_config() -> dict:
    """config.json (ou config.example.json), puis surcharge par variables d'environnement
    pour l'hebergement en ligne (aucun secret a mettre dans le code)."""
    path = CONFIG_FILE if CONFIG_FILE.exists() else DEFAULT_CONFIG_FILE
    cfg = json.loads(path.read_text(encoding="utf-8"))

    env = os.environ
    if env.get("DISCORD_WEBHOOK_URL"):
        cfg["discord_webhook_url"] = env["DISCORD_WEBHOOK_URL"].strip()
    if env.get("INTERVAL_SECONDS"):
        cfg["interval_seconds"] = int(env["INTERVAL_SECONDS"])
    if "MENTION" in env:
        cfg["mention"] = env["MENTION"]
    if env.get("MAX_RENT_EUR"):
        cfg["max_rent_eur"] = float(env["MAX_RENT_EUR"])
    if env.get("ZONES"):  # ex : "Paris,Petite couronne (92, 93, 94)" -> zones activees par nom
        wanted = {z.strip().lower() for z in env["ZONES"].split(";") if z.strip()} \
            if ";" in env["ZONES"] else {z.strip().lower() for z in env["ZONES"].split(",")}
        for z in cfg["zones"]:
            z["enabled"] = any(w in z["name"].lower() for w in wanted)

    if "discord.com/api/webhooks" not in cfg.get("discord_webhook_url", "") \
            or "XXXXXXXX" in cfg["discord_webhook_url"]:
        sys.exit("Webhook Discord manquant : renseigne DISCORD_WEBHOOK_URL ou config.json (voir README.md).")
    return cfg


def load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("seen.json corrompu, reinitialisation.")
    return {}


def save_seen(seen: dict) -> None:
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SEEN_FILE)


# --------------------------------------------------------------------------- scraping
def get_tool_id() -> int:
    """L'identifiant de l'outil change chaque annee universitaire : on le recupere dynamiquement."""
    r = session.get(f"{BASE_URL}/api/global/context", timeout=20)
    r.raise_for_status()
    return int(r.json()["tools"]["currentSchoolYear"]["id"])


def search_zone(tool_id: int, zone: dict) -> list[dict]:
    """Retourne tous les logements disponibles dans le rectangle geographique de la zone."""
    b = zone["bounds"]
    items, page = [], 1
    while True:
        payload = {
            "idTool": tool_id,
            "need_aggregation": False,
            "page": page,
            "pageSize": 100,
            "sector": None,
            "occupationModes": [],
            "location": [
                {"lon": b["west"], "lat": b["north"]},
                {"lon": b["east"], "lat": b["south"]},
            ],
            "residence": None,
            "precision": 6,
            "equipment": [],
            "price": {"max": 10000000},
            "area": {"min": 0},
            "adaptedPmr": False,
            "toolMechanism": "flow",
        }
        r = session.post(f"{BASE_URL}/api/fr/search/{tool_id}", json=payload, timeout=30)
        r.raise_for_status()
        res = r.json()["results"]
        batch = res.get("items", [])
        items.extend(batch)
        total = res.get("total", {}).get("value", 0)
        if not batch or len(items) >= total or page >= 20:
            break
        page += 1

    prefixes = tuple(zone.get("postal_code_prefixes") or ())
    result = []
    for it in items:
        if it.get("available") is False:
            continue
        if prefixes and not _postal_code(it).startswith(prefixes):
            continue
        result.append(it)
    return result


def _postal_code(item: dict) -> str:

    m = re.search(r"\b(\d{5})\b", (item.get("residence") or {}).get("address") or "")
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- discord
def _rent(item: dict) -> tuple[str, float]:
    parts, lowest = [], float("inf")
    for mode in item.get("occupationModes") or []:
        rent = mode.get("rent") or {}
        lo, hi = (rent.get("min") or 0) / 100, (rent.get("max") or 0) / 100
        lowest = min(lowest, lo)
        price = f"{lo:.0f} €" if lo == hi else f"{lo:.0f}-{hi:.0f} €"
        parts.append(f"{OCCUPATION_LABELS.get(mode.get('type'), mode.get('type'))} : {price}")
    return ("\n".join(parts) or "?"), lowest


def build_embed(item: dict, tool_id: int, zone_name: str) -> dict:
    res = item.get("residence") or {}
    area = item.get("area") or {}
    rent_txt, _ = _rent(item)
    surface = f"{area.get('min', '?')} m²" if area.get("min") == area.get("max") \
        else f"{area.get('min')}-{area.get('max')} m²"
    embed = {
        "title": f"🏠 {item.get('label', 'Logement')} — {res.get('label', '')}"[:256],
        "url": f"{BASE_URL}/tools/{tool_id}/accommodations/{item['id']}",
        "color": 0x000091,
        "fields": [
            {"name": "📍 Adresse", "value": res.get("address") or "?", "inline": False},
            {"name": "💶 Loyer / mois", "value": rent_txt, "inline": True},
            {"name": "📐 Surface", "value": surface, "inline": True},
            {"name": "🗺️ Zone", "value": zone_name, "inline": True},
        ],
        "footer": {"text": f"CROUS {(res.get('entity') or {}).get('name', '')}"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    medias = res.get("medias") or item.get("medias") or []
    if medias and medias[0].get("src"):
        embed["thumbnail"] = {"url": MEDIA_URL + requests.utils.quote(medias[0]["src"])}
    return embed


def send_discord(webhook: str, content: str | None = None, embeds: list | None = None) -> None:
    payload = {"username": "CROUS Bot"}
    if content:
        payload["content"] = content
    if embeds:
        payload["embeds"] = embeds
    for _ in range(5):
        r = requests.post(webhook, json=payload, timeout=20)
        if r.status_code == 429:  # rate limit Discord
            wait = float(r.json().get("retry_after", 2))
            time.sleep(wait)
            continue
        r.raise_for_status()
        return
    log.error("Impossible d'envoyer le message Discord (rate limit).")


# --------------------------------------------------------------------------- main loop
def check_once(cfg: dict, seen: dict) -> None:
    tool_id = get_tool_id()
    webhook = cfg["discord_webhook_url"]
    mention = cfg.get("mention", "").strip()
    max_rent = cfg.get("max_rent_eur")

    current: dict[str, dict] = {}
    for zone in cfg["zones"]:
        if not zone.get("enabled", True):
            continue
        for item in search_zone(tool_id, zone):
            current[str(item["id"])] = {"item": item, "zone": zone["name"]}
        log.info("Zone %s : %d logement(s) dispo", zone["name"],
                 sum(1 for v in current.values() if v["zone"] == zone["name"]))

    new = [v for k, v in current.items() if k not in seen]
    if max_rent:
        new = [v for v in new if _rent(v["item"])[1] <= max_rent]

    if new:
        log.info("%d nouveau(x) logement(s) !", len(new))
        header = f"{mention} **{len(new)} nouveau(x) logement(s) CROUS disponible(s) !**".strip()
        embeds = [build_embed(v["item"], tool_id, v["zone"]) for v in new]
        for i in range(0, len(embeds), 10):  # Discord : 10 embeds max par message
            send_discord(webhook, header if i == 0 else None, embeds[i:i + 10])
            time.sleep(1)

    # On ne garde que les logements encore en ligne : s'il disparait puis revient, on re-notifie.
    seen.clear()
    seen.update({k: time.time() for k in current})
    save_seen(seen)


def main() -> None:
    parser = argparse.ArgumentParser(description="Notifications Discord des logements CROUS")
    parser.add_argument("--once", action="store_true", help="une seule verification")
    parser.add_argument("--test", action="store_true", help="envoie un message de test Discord")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(DATA_DIR / "crous_bot.log", encoding="utf-8")])
    cfg = load_config()

    if args.test:
        send_discord(cfg["discord_webhook_url"], "✅ CROUS Bot connecté ! Les nouveaux logements arriveront ici.")
        log.info("Message de test envoye.")
        return

    seen = load_seen()
    interval = max(30, int(cfg.get("interval_seconds", 120)))
    log.info("Demarrage - verification toutes les %ds", interval)
    while True:
        try:
            check_once(cfg, seen)
        except Exception as e:  # on ne plante jamais la boucle
            log.exception("Erreur pendant la verification : %s", e)
            if args.once:
                sys.exit(1)
        if args.once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
