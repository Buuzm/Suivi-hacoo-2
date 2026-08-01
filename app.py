from __future__ import annotations

import io
import json
import os
import random
import re
import shutil
import tempfile
import secrets
import sqlite3
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, redirect, render_template, request, send_file, session, url_for
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
RAW_DATA_DIR = (os.environ.get("DATA_DIR") or "").strip()
# Railway peut fournir une variable vide : dans ce cas on force le volume persistant.
DATA_DIR = Path(RAW_DATA_DIR or "/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "commandes.json"  # ancien format, utilisé seulement pour la migration
LEARNING_FILE = DATA_DIR / "apprentissage.json"  # ancien format
ARCHIVE_FILE = DATA_DIR / "archives.json"  # ancien format
DB_FILE = DATA_DIR / "hacoo.db"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
SCHEDULER_TICK_SECONDS = 5 * 60
MAX_CONCURRENT_REFRESHES = max(1, min(10, int(os.environ.get("MAX_CONCURRENT_REFRESHES", "5"))))
REFRESH_JITTER_MIN_SECONDS = max(0, int(os.environ.get("REFRESH_JITTER_MIN_SECONDS", "10")))
REFRESH_JITTER_MAX_SECONDS = max(REFRESH_JITTER_MIN_SECONDS, int(os.environ.get("REFRESH_JITTER_MAX_SECONDS", "30")))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
)
lock = threading.Lock()
refresh_state_lock = threading.Lock()
active_order_ids: set[int] = set()
bulk_refresh_lock = threading.Lock()
bulk_refresh_state: dict[str, Any] = {
    "running": False,
    "total": 0,
    "completed": 0,
    "current_order_id": None,
    "current_order_name": "",
    "started_at": None,
    "finished_at": None,
    "errors": 0,
}
refresh_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_REFRESHES, thread_name_prefix="hacoo-refresh")
APP_USERNAME = os.environ.get("APP_USERNAME", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
APP_VERSION = "8.9"

STATUS_LABELS = {
    "preparing": "En préparation",
    "packed": "Préparé pour l’expédition",
    "transit": "En transit",
    "distribution_center": "Accepté au centre de distribution",
    "delivery": "En cours de livraison",
    "ready": "Prêt à être récupéré",
    "delivered": "Livré / récupéré",
    "problem": "Problème ou retard",
    "unknown": "Erreur : statut non reconnu",
    "error": "Vérification impossible",
}



def _db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_FILE, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def _init_database() -> None:
    with _db_connect() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS archives (
                id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )


def _read_legacy_json(path: Path, expected_type: type, default: Any) -> Any:
    for candidate in (path, path.with_suffix(path.suffix + ".bak")):
        if not candidate.exists():
            continue
        try:
            value = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(value, expected_type):
                return value
        except Exception as exc:
            app.logger.warning("Ancien fichier illisible %s: %s", candidate, exc)
    return default


def _migrate_json_to_sqlite_once() -> None:
    """Importe automatiquement les anciennes données JSON dans SQLite une seule fois."""
    with _db_connect() as connection:
        existing = connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        existing += connection.execute("SELECT COUNT(*) FROM archives").fetchone()[0]
        migrated = connection.execute("SELECT payload FROM app_state WHERE key='json_migration_done'").fetchone()
        if migrated or existing:
            return

        orders = _read_legacy_json(DATA_FILE, list, [])
        archives = _read_legacy_json(ARCHIVE_FILE, list, [])
        learning = _read_legacy_json(LEARNING_FILE, dict, {})
        now = datetime.now().astimezone().isoformat()
        for order in orders:
            if isinstance(order, dict) and order.get("id") is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO orders(id, payload, updated_at) VALUES (?, ?, ?)",
                    (int(order["id"]), json.dumps(order, ensure_ascii=False), now),
                )
        for order in archives:
            if isinstance(order, dict) and order.get("id") is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO archives(id, payload, updated_at) VALUES (?, ?, ?)",
                    (int(order["id"]), json.dumps(order, ensure_ascii=False), now),
                )
        if learning:
            connection.execute(
                "INSERT OR REPLACE INTO app_state(key, payload, updated_at) VALUES ('learning', ?, ?)",
                (json.dumps(learning, ensure_ascii=False), now),
            )
        connection.execute(
            "INSERT OR REPLACE INTO app_state(key, payload, updated_at) VALUES ('json_migration_done', 'true', ?)",
            (now,),
        )
        app.logger.warning("Migration JSON vers SQLite terminée: %s commandes, %s archives", len(orders), len(archives))


def create_database_backup(reason: str = "automatic") -> Path | None:
    """Crée une copie cohérente de la base dans /data/backups et garde les 20 dernières."""
    try:
        timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        destination = BACKUP_DIR / f"hacoo_{timestamp}_{reason}.db"
        source = _db_connect()
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        backups = sorted(BACKUP_DIR.glob("hacoo_*.db"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in backups[20:]:
            old.unlink(missing_ok=True)
        return destination
    except Exception as exc:
        app.logger.error("Échec de la sauvegarde automatique SQLite: %s", exc)
        return None


def load_learning() -> dict[str, Any]:
    default = {
        "milestones": {
            "transit_start": {"samples_hours": []},
            "accepted_center": {"samples_hours": []},
            "distribution_departure": {"samples_hours": []},
            "out_for_delivery": {"samples_hours": []},
        }
    }
    with _db_connect() as connection:
        row = connection.execute("SELECT payload FROM app_state WHERE key='learning'").fetchone()
    if not row:
        return default
    try:
        data = json.loads(row["payload"])
        return data if isinstance(data, dict) and "milestones" in data else default
    except Exception:
        return default


def save_learning(data: dict[str, Any]) -> None:
    now = datetime.now().astimezone().isoformat()
    with _db_connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO app_state(key, payload, updated_at) VALUES ('learning', ?, ?)",
            (json.dumps(data, ensure_ascii=False), now),
        )

def parse_event_datetime(value: str) -> datetime | None:
    raw = clean_text(value).replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            pass
    return None


def robust_hours(values: list[float], fallback: float) -> tuple[float, int]:
    clean = sorted(v for v in values if isinstance(v, (int, float)) and 0 <= v <= 168)
    if not clean:
        return fallback, 0
    # Médiane : une livraison anormale ne dérègle pas toutes les prévisions.
    mid = len(clean) // 2
    median = clean[mid] if len(clean) % 2 else (clean[mid - 1] + clean[mid]) / 2
    return float(median), len(clean)




def conservative_hours(values: list[float], fallback: float) -> tuple[float, int]:
    """Estimation volontairement prudente : 75e percentile + petite marge.

    Le but est d'éviter d'annoncer un colis trop tôt. Plus l'application apprend,
    plus la marge devient réaliste, sans être optimiste.
    """
    clean = sorted(v for v in values if isinstance(v, (int, float)) and 0 <= v <= 240)
    if not clean:
        return fallback, 0
    index = min(len(clean) - 1, int((len(clean) - 1) * 0.75 + 0.5))
    estimate = float(clean[index])
    safety = 3.0 if len(clean) < 5 else 1.5
    return estimate + safety, len(clean)


def arrival_prediction_for_order(order: dict[str, Any]) -> dict[str, Any] | None:
    """Notre estimation d'arrivée, affichée seulement à partir du transit.

    L'ETA fournie par Hacoo est conservée dans les données brutes mais n'est plus
    utilisée dans l'interface. La prévision se base sur les délais réellement
    observés jusqu'au statut prêt à récupérer.
    """
    if order.get("status") in ("preparing", "packed", "ready", "delivered", "problem", "unknown", "error"):
        return None

    learning = load_learning().get("milestones", {})
    transit_start = parse_event_datetime(order.get("transit_start_date", ""))
    accepted = parse_event_datetime(order.get("accepted_center_date", ""))
    departure = parse_event_datetime(order.get("distribution_departure_date", ""))
    delivery = parse_event_datetime(order.get("out_for_delivery_date", ""))

    count = 0
    if delivery:
        values = learning.get("out_for_delivery", {}).get("samples_hours", [])
        hours, count = conservative_hours(values, 0)
        if count:
            predicted = delivery + timedelta(hours=hours)
            source = "estimation prudente apprise après mise en livraison"
            confidence = min(95, 58 + count * 7)
        else:
            predicted = ((delivery + timedelta(days=1)).replace(hour=11, minute=0, second=0)
                         if delivery.hour >= 16 else delivery + timedelta(hours=5))
            source = "première estimation prudente après mise en livraison"
            confidence = 78
    elif departure:
        values = learning.get("distribution_departure", {}).get("samples_hours", [])
        hours, count = conservative_hours(values, 34)
        predicted = departure + timedelta(hours=hours)
        source = "estimation apprise depuis le départ du centre" if count else "première estimation prudente depuis le départ du centre"
        confidence = min(92, 54 + count * 7) if count else 72
    elif accepted:
        values = learning.get("accepted_center", {}).get("samples_hours", [])
        hours, count = conservative_hours(values, 48)
        predicted = accepted + timedelta(hours=hours)
        source = "estimation apprise depuis l'acceptation au centre" if count else "première estimation prudente depuis l'acceptation au centre"
        confidence = min(89, 50 + count * 6) if count else 66
    elif transit_start:
        values = learning.get("transit_start", {}).get("samples_hours", [])
        hours, count = conservative_hours(values, 72)
        predicted = transit_start + timedelta(hours=hours)
        source = "estimation apprise depuis le début du transit" if count else "première estimation prudente depuis le début du transit"
        confidence = min(86, 46 + count * 6) if count else 60
    else:
        return None

    now = datetime.now()
    # Jamais d'heure passée ou trop proche : on préfère être légèrement en retard
    # plutôt que d'envoyer l'utilisateur au locker avant l'arrivée réelle.
    minimum = now + timedelta(hours=2)
    if predicted < minimum:
        predicted = minimum
        source += " · marge de sécurité appliquée"
        confidence = max(40, confidence - 10)

    return {
        "datetime": predicted.strftime("%Y-%m-%d %H:%M:%S"),
        "confidence": confidence,
        "sample_count": count,
        "source": source,
    }


def prediction_for_order(order: dict[str, Any]) -> dict[str, Any] | None:
    if order.get("status") in ("ready", "delivered"):
        return None

    learning = load_learning().get("milestones", {})
    accepted = parse_event_datetime(order.get("accepted_center_date", ""))
    departure = parse_event_datetime(order.get("distribution_departure_date", ""))
    delivery = parse_event_datetime(order.get("out_for_delivery_date", ""))

    # On utilise toujours l'étape la plus avancée connue.
    if delivery:
        values = learning.get("out_for_delivery", {}).get("samples_hours", [])
        learned_hours, count = robust_hours(values, 0)
        if count:
            predicted = delivery + timedelta(hours=learned_hours)
            source = "apprentissage après mise en livraison"
            confidence = min(95, 55 + count * 8)
        else:
            # Une mise en livraison en soirée ne peut pas raisonnablement rendre le
            # colis disponible le même jour. Le relais ouvre généralement le lendemain.
            if delivery.hour >= 16:
                predicted = (delivery + timedelta(days=1)).replace(hour=11, minute=0, second=0)
            else:
                predicted = delivery + timedelta(hours=4)
            source = "règle horaire de mise en livraison"
            confidence = 80
    elif departure:
        values = learning.get("distribution_departure", {}).get("samples_hours", [])
        learned_hours, count = robust_hours(values, 0)
        if count:
            predicted = departure + timedelta(hours=learned_hours)
            source = "apprentissage depuis le départ du centre"
            confidence = min(93, 55 + count * 7)
        else:
            predicted = (departure + timedelta(days=1)).replace(hour=11, minute=0, second=0)
            source = "règle du lendemain après départ du centre"
            confidence = 82
    elif accepted:
        values = learning.get("accepted_center", {}).get("samples_hours", [])
        learned_hours, count = robust_hours(values, 0)
        if count:
            predicted = accepted + timedelta(hours=learned_hours)
            source = "apprentissage depuis l'acceptation au centre"
            confidence = min(90, 50 + count * 7)
        else:
            predicted = (accepted + timedelta(days=2)).replace(hour=11, minute=0, second=0)
            source = "règle après acceptation au centre"
            confidence = 70
    else:
        return None

    now = datetime.now()
    if predicted < now and order.get("status") != "ready":
        predicted = now + timedelta(hours=3)
        source += " · ajustée car l'heure prévue est dépassée"
        confidence = max(40, confidence - 20)

    return {
        "datetime": predicted.strftime("%Y-%m-%d %H:%M:%S"),
        "confidence": confidence,
        "sample_count": count,
        "source": source,
    }


def learn_from_order(order: dict[str, Any]) -> None:
    ready = parse_event_datetime(order.get("ready_since", ""))
    if not ready:
        return
    milestones = {
        "transit_start": parse_event_datetime(order.get("transit_start_date", "")),
        "accepted_center": parse_event_datetime(order.get("accepted_center_date", "")),
        "distribution_departure": parse_event_datetime(order.get("distribution_departure_date", "")),
        "out_for_delivery": parse_event_datetime(order.get("out_for_delivery_date", "")),
    }
    learning = load_learning()
    sections = learning.setdefault("milestones", {})
    changed = False
    for name, moment in milestones.items():
        if not moment:
            continue
        hours = round((ready - moment).total_seconds() / 3600, 2)
        if hours < 0 or hours > 168:
            continue
        section = sections.setdefault(name, {"samples_hours": [], "samples": []})
        key = f"{order.get('id')}:{name}:{moment.isoformat()}:{ready.isoformat()}"
        samples = section.setdefault("samples", [])
        if any(sample.get("key") == key for sample in samples):
            continue
        samples.append({"key": key, "hours": hours, "milestone": moment.isoformat(), "ready": ready.isoformat()})
        section.setdefault("samples_hours", []).append(hours)
        section["samples"] = samples[-200:]
        section["samples_hours"] = section["samples_hours"][-200:]
        changed = True
    if changed:
        save_learning(learning)


def load_orders() -> list[dict[str, Any]]:
    with _db_connect() as connection:
        rows = connection.execute("SELECT payload FROM orders ORDER BY updated_at DESC, id DESC").fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            value = json.loads(row["payload"])
            if isinstance(value, dict):
                stored_code = clean_text(value.get("pickup_code", ""))
                valid_code = normalize_pickup_code(stored_code)
                if stored_code and not valid_code:
                    value["pickup_code"] = ""
                    value["pickup_code_status"] = "waiting"
                    value["pickup_code_error"] = "Ancien faux code écarté automatiquement. Nouvelle recherche en cours."
                elif valid_code:
                    value["pickup_code"] = valid_code
                result.append(value)
        except Exception as exc:
            app.logger.error("Commande SQLite illisible: %s", exc)
    return result


def save_orders(orders: list[dict[str, Any]]) -> None:
    now = datetime.now().astimezone().isoformat()
    with _db_connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM orders")
        for order in orders:
            if isinstance(order, dict) and order.get("id") is not None:
                connection.execute(
                    "INSERT INTO orders(id, payload, updated_at) VALUES (?, ?, ?)",
                    (int(order["id"]), json.dumps(order, ensure_ascii=False), now),
                )


def load_archives() -> list[dict[str, Any]]:
    with _db_connect() as connection:
        rows = connection.execute("SELECT payload FROM archives ORDER BY updated_at DESC, id DESC").fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            value = json.loads(row["payload"])
            if isinstance(value, dict):
                result.append(value)
        except Exception as exc:
            app.logger.error("Archive SQLite illisible: %s", exc)
    return result


def save_archives(archives: list[dict[str, Any]]) -> None:
    now = datetime.now().astimezone().isoformat()
    with _db_connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM archives")
        for order in archives:
            if isinstance(order, dict) and order.get("id") is not None:
                connection.execute(
                    "INSERT INTO archives(id, payload, updated_at) VALUES (?, ?, ?)",
                    (int(order["id"]), json.dumps(order, ensure_ascii=False), now),
                )


_init_database()
_migrate_json_to_sqlite_once()

def archive_order_locked(orders: list[dict[str, Any]], order: dict[str, Any], reason: str = "manual") -> None:
    """Déplace une commande dans les archives sans effacer les données d'apprentissage."""
    learn_from_order(order)
    archives = load_archives()
    archived = dict(order)
    archived["archived_at"] = datetime.now().astimezone().isoformat()
    archived["archive_reason"] = reason
    archived["recovered_at"] = archived.get("recovered_at") or archived["archived_at"]
    archives = [a for a in archives if a.get("id") != order.get("id")]
    archives.insert(0, archived)
    save_archives(archives)
    orders[:] = [o for o in orders if o.get("id") != order.get("id")]


def clean_text(value: str) -> str:
    return " ".join((value or "").split()).strip()


def detect_status(title: str, detail: str) -> str:
    """Classe le dernier événement Hacoo selon les formulations réellement observées."""
    text = clean_text(f"{title} {detail}").lower()

    # Disponibilité et fin de parcours : priorités absolues.
    if re.search(r"pr[êe]t\s+pour\s+le\s+ramassage\s+par\s+le\s+client", text):
        return "ready"
    if re.search(r"(pr[êe]t|disponible|arriv[ée]).{0,45}(retrait|r[ée]cup|ramassage|locker|point relais|point de collecte)|available.{0,30}(pickup|collection)", text):
        return "ready"
    if re.search(
        r"(colis (?:a [ée]t[ée] )?(?:remis|retir[ée]|r[ée]cup[ée]r[ée])(?: par le client)?|"
        r"retir[ée] par le client|r[ée]cup[ée]r[ée] par le client|livr[ée] au destinataire|"
        r"delivered to (?:the )?(?:recipient|customer)|collected by (?:the )?customer)",
        text,
    ):
        return "delivered"
    if re.search(r"(retard|incident|[ée]chec|exception|impossible|adresse incorrecte|failed|problem)", text):
        return "problem"

    # Dernier kilomètre : les captures montrent cette formulation exacte.
    if re.search(r"(envoi\s+en\s+cours\s+de\s+livraison|en cours de livraison|livraison aujourd|out for delivery|dernier kilom[èe]tre|tourn[ée]e du livreur)", text):
        return "delivery"

    # Accepté au centre est bien EN ROUTE, mais garde son libellé précis.
    if re.search(r"accept[ée]\s+au\s+centre\s+de\s+distribution", text):
        return "distribution_center"

    # Transit observé dans les captures Hacoo.
    if re.search(
        r"(d[ée]part\s+du\s+centre\s+de\s+distribution|presque termin[ée].{0,80}attribution des zones|"
        r"le colis a [ée]t[ée] transf[ée]r[ée] au.{0,35}d[ée]p[ôo]t local|tri termin[ée].{0,45}d[ée]p[ôo]t local|"
        r"arriv[ée] au.{0,35}centre de distribution r[ée]gional|colis transitant par le r[ée]seau de transport principal|"
        r"en transit|votre colis est parti et est en route|exp[ée]di[ée] depuis.{0,45}entrep[ôo]t central|"
        r"pris en charge par (?:le )?transporteur|collect[ée] par (?:le )?transporteur|acheminement|"
        r"exp[ée]di[ée]|quitt[ée].{0,25}entrep[ôo]t|arriv[ée].{0,25}(centre|pays|a[ée]roport)|in transit|shipped|on the way)",
        text,
    ):
        return "transit"

    # Entrepôt / organisation : pas encore en route.
    if re.search(r"(pr[ée]par[ée].{0,35}exp[ée]dition|attente.{0,35}collecte|proc[ée]d[ée] de l.entrep[ôo]t|emballage.{0,30}finalis|conditionnement|mission de messagerie.{0,35}organisation|enl[èe]vement par coursier.{0,35}planification|ramassage en cours.{0,50}collecte)", text):
        return "packed"
    if re.search(r"(achats en cours|pr[ée]paration lanc[ée]e|entrep[ôo]t re[çc]u|re[çc]u et enregistr[ée]|inspection|traitement de l.entrep[ôo]t|en pr[ée]paration|tri a commenc[ée]|num[ée]risation et de tri|cat[ée]gorisation|file d.attente.{0,45}d[ée]p[ôo]t de retrait)", text):
        return "preparing"
    return "unknown"


def progress_for_status(status: str, title: str = "", detail: str = "") -> int:
    """Pourcentage indicatif, fondé sur l'étape logistique la plus avancée."""
    text = clean_text(f"{title} {detail}").lower()
    if status in ("ready", "delivered"):
        return 100
    if status == "delivery":
        return 90
    if status == "distribution_center":
        return 72
    if status == "transit":
        rules = [
            (r"transf[ée]r[ée].{0,35}d[ée]p[ôo]t local", 82),
            (r"tri termin[ée].{0,45}d[ée]p[ôo]t local", 76),
            (r"presque termin[ée].{0,80}attribution des zones", 74),
            (r"d[ée]part\s+du\s+centre\s+de\s+distribution", 70),
            (r"centre de distribution r[ée]gional", 58),
            (r"r[ée]seau de transport principal|votre colis est parti", 48),
            (r"exp[ée]di[ée] depuis.{0,45}entrep[ôo]t central", 35),
        ]
        for pattern, value in rules:
            if re.search(pattern, text):
                return value
        return 45
    if status == "packed":
        return 18
    if status == "preparing":
        return 8
    if status == "problem":
        return 0
    return 0


def parse_page(page) -> dict[str, Any]:
    """Lit les informations visibles de la page Hacoo comme Chrome."""
    data = page.evaluate(r'''() => {
      const clean = s => (s || '').replace(/\s+/g, ' ').trim();
      const visible = el => {
        const r = el.getBoundingClientRect();
        const st = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
      };
      const all = [...document.querySelectorAll('body *')].filter(visible);
      const bodyText = clean(document.body?.innerText || '');
      const dateRx = /\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\b/;

      const textOf = el => clean(el?.innerText || '');
      const findText = rx => {
        const el = all.find(x => rx.test(textOf(x)) && textOf(x).length < 300);
        return textOf(el);
      };

      let eta = '';
      const etaText = findText(/heure d.arriv[ée]e estim[ée]e/i);
      if (etaText) {
        const m = etaText.match(/heure d.arriv[ée]e estim[ée]e\s*:?\s*(.+)$/i);
        eta = clean(m ? m[1] : etaText);
      }

      let locker = '';
      const deliveryLabel = all.find(x => /^livraison\s+[àa]$/i.test(textOf(x)) || /^livraison\s+[àa]\b/i.test(textOf(x)));
      if (deliveryLabel) {
        let node = deliveryLabel.parentElement;
        for (let i=0; i<4 && node; i++, node=node.parentElement) {
          const t = textOf(node);
          const lines = (node.innerText || '').split(/\n+/).map(clean).filter(Boolean);
          const candidate = lines.find(line => /locker|point relais|carrefour|market|33710|gironde/i.test(line) && !/^livraison à$/i.test(line));
          if (candidate) { locker = candidate; break; }
          if (t.length > 700) break;
        }
      }

      // Candidats d'événements : blocs courts contenant une date complète.
      const candidates = [];
      const seen = new Set();
      for (const el of all) {
        const text = textOf(el);
        if (text.length < 20 || text.length > 650 || !dateRx.test(text) || seen.has(text)) continue;
        // Évite les grands conteneurs qui concatènent tout l'historique.
        const datedDesc = [...el.querySelectorAll('*')].filter(x => dateRx.test(textOf(x))).length;
        if (datedDesc > 2) continue;
        seen.add(text);
        const rect = el.getBoundingClientRect();
        candidates.push({text, top: rect.top + window.scrollY, cls: clean(String(el.className || ''))});
      }

      // Début de la section « détail » afin de privilégier le premier événement dessous.
      let detailTop = 0;
      const detailHeading = all.find(x => /^d[ée]tail$/i.test(textOf(x)));
      if (detailHeading) detailTop = detailHeading.getBoundingClientRect().top + window.scrollY;

      let event = null;
      const below = candidates.filter(x => !detailTop || x.top > detailTop - 10).sort((a,b) => a.top-b.top);
      if (below.length) event = below[0];
      else if (candidates.length) event = candidates.sort((a,b) => a.top-b.top)[0];

      let eventTitle = '', eventDetail = '', eventDate = '';
      if (event) {
        const dm = event.text.match(/\b(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)\b/);
        eventDate = dm ? dm[1] : '';
        let before = clean(dm ? event.text.slice(0, dm.index) : event.text);
        const parts = before.split(/(?<=[.!?])\s+/).map(clean).filter(Boolean);
        // Le titre est généralement le premier libellé court en gras.
        const titleEl = all.find(x => {
          const t = textOf(x);
          if (!t || t.length > 90 || !before.startsWith(t)) return false;
          const fw = parseInt(getComputedStyle(x).fontWeight || '400', 10);
          return fw >= 600 || /title|status|head/i.test(String(x.className || ''));
        });
        eventTitle = titleEl ? textOf(titleEl) : (parts[0] && parts[0].length < 90 ? parts.shift() : 'Dernière étape');
        eventDetail = clean(before.replace(eventTitle, '').trim());
        if (!eventDetail && parts.length) eventDetail = clean(parts.join(' '));
      }

      return {bodyText, eta, locker, eventTitle, eventDetail, eventDate, candidates};
    }''')

    # Secours robuste à partir du texte brut si le DOM varie.
    if not data.get("eventDate"):
        body = data.get("bodyText", "")
        matches = list(re.finditer(r"(.{0,260}?)(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)", body))
        if matches:
            # Le journal est affiché du plus récent au plus ancien : premier bloc après « détail ».
            detail_pos = max(body.lower().find("détail"), body.lower().find("detail"), 0)
            match = next((m for m in matches if m.start() >= detail_pos), matches[0])
            prefix = clean_text(match.group(1))
            data["eventDate"] = match.group(2)
            data["eventTitle"] = "Dernière étape"
            data["eventDetail"] = prefix[-240:]

    return data


def fetch_tracking(url: str) -> dict[str, Any]:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(
                viewport={"width": 1440, "height": 1200},
                locale="fr-FR",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0 Safari/537.36"
                ),
            )
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(7000)
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
            # Certaines pages chargent le journal plus bas après un léger défilement.
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1500)
            page.evaluate("window.scrollTo(0, 0)")
            parsed = parse_page(page)
            final_url = page.url
            browser.close()

        title = clean_text(parsed.get("eventTitle", ""))
        detail = clean_text(parsed.get("eventDetail", ""))
        event_date = clean_text(parsed.get("eventDate", ""))
        status = detect_status(title, detail)
        if not title and not detail:
            status = "unknown"
            detail = "Dernière étape introuvable dans la rubrique détail."

        # Le délai de 5 jours ne démarre pas sur n'importe quelle occurrence de
        # « Prêt pour le ramassage ». Hacoo peut afficher des occurrences erronées
        # AVANT la vraie mise en livraison. On exige donc la combinaison suivante :
        #   1) « Envoi en cours de livraison »
        #   2) puis le PREMIER « Prêt pour le ramassage par le client » qui suit.
        timeline: list[tuple[datetime, str]] = []
        for candidate in parsed.get("candidates", []) or []:
            candidate_text = clean_text(candidate.get("text", ""))
            match = re.search(r"(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)", candidate_text)
            if not match:
                continue
            raw = match.group(1).replace("/", "-").replace(".", "-")
            parsed_dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    parsed_dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    pass
            if parsed_dt:
                timeline.append((parsed_dt, candidate_text))

        timeline.sort(key=lambda item: item[0])
        delivery_seen = False
        ready_start: datetime | None = None
        for item_date, item_text in timeline:
            normalized = item_text.lower()
            if re.search(r"envoi\s+en\s+cours\s+de\s+livraison", normalized, re.I):
                delivery_seen = True
                continue
            if delivery_seen and re.search(
                r"pr[êe]t\s+pour\s+le\s+ramassage\s+par\s+le\s+client",
                normalized,
                re.I,
            ):
                ready_start = item_date
                break

        transit_start: datetime | None = None
        accepted_center: datetime | None = None
        distribution_departure: datetime | None = None
        out_for_delivery: datetime | None = None
        for item_date, item_text in timeline:
            if transit_start is None and re.search(
                r"pris en charge par (?:le )?transporteur|collect[ée] par (?:le )?transporteur|en transit|acheminement|exp[ée]di[ée]|quitt[ée].{0,25}entrep[ôo]t|arriv[ée].{0,25}(centre|pays|a[ée]roport)|in transit|shipped|on the way",
                item_text,
                re.I,
            ):
                transit_start = item_date
            if re.search(r"accept[ée]\s+au\s+centre\s+de\s+distribution", item_text, re.I):
                accepted_center = item_date
            if re.search(r"d[ée]part\s+du\s+centre\s+de\s+distribution", item_text, re.I):
                distribution_departure = item_date
            if re.search(r"envoi\s+en\s+cours\s+de\s+livraison", item_text, re.I):
                out_for_delivery = item_date

        ready_since = ready_start.strftime("%Y-%m-%d %H:%M:%S") if ready_start else ""
        transit_start_date = transit_start.strftime("%Y-%m-%d %H:%M:%S") if transit_start else ""
        accepted_center_date = accepted_center.strftime("%Y-%m-%d %H:%M:%S") if accepted_center else ""
        distribution_departure_date = distribution_departure.strftime("%Y-%m-%d %H:%M:%S") if distribution_departure else ""
        out_for_delivery_date = out_for_delivery.strftime("%Y-%m-%d %H:%M:%S") if out_for_delivery else ""

        # Secours uniquement si la page ne fournit pas assez d'historique : on garde
        # le colis classé « prêt », mais sans inventer une date de départ antérieure.
        if status == "ready" and not ready_since and event_date:
            ready_since = event_date

        return {
            "status": status,
            "status_label": STATUS_LABELS[status],
            "progress": progress_for_status(status, title, detail),
            "event_title": title or "Dernière étape",
            "event_detail": detail,
            "event_date": event_date,
            "ready_since": ready_since,
            "transit_start_date": transit_start_date,
            "accepted_center_date": accepted_center_date,
            "distribution_departure_date": distribution_departure_date,
            "out_for_delivery_date": out_for_delivery_date,
            "eta": clean_text(parsed.get("eta", "")),
            "locker": clean_text(parsed.get("locker", "")),
            "final_url": final_url,
        }
    except Exception as exc:
        return {
            "status": "error",
            "status_label": STATUS_LABELS["error"],
            "event_title": "Vérification impossible",
            "event_detail": str(exc)[:300],
            "event_date": "",
            "ready_since": "",
            "transit_start_date": "",
            "accepted_center_date": "",
            "distribution_departure_date": "",
            "out_for_delivery_date": "",
            "eta": "",
            "locker": "",
            "final_url": url,
        }



YOPMAIL_DEFAULT_DOMAINS = {
    "yopmail.com", "yopmail.fr", "yopmail.net",
    "cool.fr.nf", "jetable.fr.nf", "nospam.ze.tc",
    "nomail.xl.cx", "mega.zik.dj", "speed.1s.fr",
    "courriel.fr.nf", "moncourrier.fr.nf", "monemail.fr.nf",
}


def is_yopmail_address(email: str) -> bool:
    """Détermine si l'adresse peut être consultée dans une boîte YOPmail."""
    value = clean_text(email).lower()
    if "@" not in value:
        return False
    domain = value.rsplit("@", 1)[1]
    extra = {
        item.strip().lower()
        for item in os.environ.get("YOPMAIL_DOMAINS", "").split(",")
        if item.strip()
    }
    return domain in (YOPMAIL_DEFAULT_DOMAINS | extra) or "yopmail" in domain


def normalize_pickup_code(value: str) -> str:
    """Valide un code déjà enregistré et élimine les faux positifs textuels."""
    code = re.sub(r"[^A-Z0-9]", "", clean_text(value).upper())
    if not 4 <= len(code) <= 8:
        return ""
    # Un code de retrait doit contenir au moins un chiffre. Cela exclut notamment
    # PARTAGEZ, RETRAIT, LOCKER, CLIENT, etc.
    if not re.search(r"\d", code):
        return ""
    if code in {
        "PARTAGEZ", "RETRAIT", "LOCKER", "CLIENT", "COLIS", "LIVRAISON",
        "DISPONIBLE", "RAMASSAGE", "SECURITE", "OUVERTURE", "PERSONNEL",
    }:
        return ""
    if re.fullmatch(r"20\d{2}", code):
        return ""
    return code


def extract_pickup_code(text: str) -> str:
    """Extrait le vrai code placé près d'un libellé de retrait.

    La priorité est donnée aux codes numériques (notamment les codes Mondial
    Relay à 6 chiffres). Un mot purement alphabétique comme « PARTAGEZ » ne peut
    jamais être considéré comme un code.
    """
    source = clean_text(text)
    label = (
        r"(?:code\s+(?:de|du|pour|d')?\s*(?:retrait|collecte|ramassage|récupération|ouverture|sécurité|accès|locker|casier|colis|personnel)"
        r"|(?:pickup|collection|locker)\s*(?:code|pin)"
        r"|pin(?:\s+(?:de|du|pour))?\s*(?:retrait|collecte|locker|casier|colis)?"
        r"|mot\s+de\s+passe(?:\s+(?:de|du|pour))?\s*(?:retrait|locker|casier|colis)?)"
    )

    # 1) Cas principal : libellé explicite puis code numérique. On autorise un
    # peu de texte/HTML entre les deux, mais pas un autre grand bloc de contenu.
    numeric_patterns = (
        rf"{label}[^0-9]{{0,100}}\b(\d{{4,8}})\b",
        rf"\b(\d{{4,8}})\b[^0-9]{{0,60}}{label}",
        r"(?:pour\s+(?:retirer|récupérer|ouvrir)\s+(?:votre\s+)?(?:colis|casier|locker))[^0-9]{0,80}\b(\d{4,8})\b",
    )
    for pattern in numeric_patterns:
        for match in re.finditer(pattern, source, re.IGNORECASE | re.DOTALL):
            code = normalize_pickup_code(match.group(1))
            if code:
                return code

    # 2) Codes alphanumériques : uniquement s'ils contiennent à la fois une
    # lettre et un chiffre et sont immédiatement associés au libellé.
    alpha_pattern = rf"{label}\s*(?:est|is|correspond\s+à|:|=|-|–|—)?\s*([A-Z0-9-]{{4,8}})\b"
    for match in re.finditer(alpha_pattern, source, re.IGNORECASE):
        code = normalize_pickup_code(match.group(1))
        if code and re.search(r"[A-Z]", code) and re.search(r"\d", code):
            return code

    return ""

def fetch_yopmail_pickup_code(email: str) -> dict[str, str]:
    """Consulte la boîte YOPmail publique et cherche un code de retrait récent."""
    address = clean_text(email).lower()
    if not is_yopmail_address(address):
        return {
            "status": "unsupported",
            "code": "",
            "subject": "",
            "error": "Adresse non compatible YOPmail.",
        }

    inbox_name = address.split("@", 1)[0]
    if not re.fullmatch(r"[a-z0-9._-]{1,64}", inbox_name, re.IGNORECASE):
        return {"status": "error", "code": "", "subject": "", "error": "Adresse YOPmail invalide."}

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            page = browser.new_page(locale="fr-FR")
            page.set_default_timeout(15000)
            page.goto("https://yopmail.com/fr/", wait_until="domcontentloaded", timeout=30000)

            login = page.locator("#login")
            if not login.count():
                login = page.locator('input[name="login"], input[type="text"]').first
            login.fill(inbox_name)
            login.press("Enter")
            page.wait_for_timeout(2500)

            inbox = page.frame(name="ifinbox")
            if inbox is None:
                page.wait_for_timeout(2500)
                inbox = page.frame(name="ifinbox")
            if inbox is None:
                browser.close()
                return {"status": "error", "code": "", "subject": "", "error": "Boîte YOPmail inaccessible."}

            rows = inbox.locator("div.m")
            row_count = rows.count()
            if row_count == 0:
                rows = inbox.locator("a, button, [role='button']")
                row_count = rows.count()

            candidates: list[tuple[int, int, str]] = []
            for index in range(min(row_count, 20)):
                try:
                    text = clean_text(rows.nth(index).inner_text(timeout=2500))
                except Exception:
                    continue
                lower = text.lower()
                score = 0
                if re.search(r"hacoo|saramart|colis|locker|casier|retrait|ramassage|récup|pickup|livraison|mondial relay|chronopost|colissimo|relais colis", lower):
                    score += 5
                if re.search(r"code|pin|mot de passe|sécurité|ouverture|disponible|prêt", lower):
                    score += 4
                candidates.append((score, index, text))

            candidates.sort(key=lambda item: (item[0], -item[1]), reverse=True)
            if not candidates:
                browser.close()
                return {"status": "empty", "code": "", "subject": "", "error": "Aucun e-mail reçu."}

            for _score, index, subject in candidates[:10]:
                try:
                    rows.nth(index).click(timeout=5000)
                    page.wait_for_timeout(900)
                    mail_frame = page.frame(name="ifmail")
                    if mail_frame is None:
                        continue
                    
                    try:
                        body = clean_text(mail_frame.locator("body").inner_text(timeout=6000))
                    except Exception:
                        body = ""
                    # Certains e-mails placent le code dans un bouton, un tableau ou un attribut HTML.
                    try:
                        html = clean_text(mail_frame.locator("body").inner_html(timeout=6000))
                    except Exception:
                        html = ""
                    body = clean_text(f"{body} {html}")
                    combined = f"{subject}\n{body}"
                    if not re.search(r"colis|locker|retrait|ramassage|pickup|hacoo|livraison", combined, re.IGNORECASE):
                        continue
                    code = extract_pickup_code(combined)
                    if code:
                        browser.close()
                        return {
                            "status": "found",
                            "code": code,
                            "subject": subject[:200],
                            "error": "",
                        }
                except Exception:
                    continue

            browser.close()
            return {
                "status": "not_found",
                "code": "",
                "subject": candidates[0][2][:200] if candidates else "",
                "error": "E-mails consultés, mais aucun code de retrait reconnu. Vérifie que l’e-mail du transporteur est bien arrivé dans cette boîte.",
            }
    except Exception as exc:
        return {"status": "error", "code": "", "subject": "", "error": clean_text(str(exc))[:300]}


def mail_check_due(order: dict[str, Any], minimum_minutes: int = 25) -> bool:
    if normalize_pickup_code(str(order.get("pickup_code", ""))):
        return False
    raw = order.get("last_mail_check_iso")
    if not raw:
        return True
    try:
        checked = datetime.fromisoformat(str(raw))
        if checked.tzinfo is None:
            checked = checked.astimezone()
        return datetime.now().astimezone() - checked >= timedelta(minutes=minimum_minutes)
    except (TypeError, ValueError):
        return True


def update_one(order_id: int) -> dict[str, Any] | None:
    with lock:
        orders = load_orders()
        order = next((o for o in orders if o.get("id") == order_id), None)
    if not order:
        return None

    tracking = fetch_tracking(order["url"])
    now_dt = datetime.now().astimezone()
    now = now_dt.strftime("%d/%m/%Y à %H:%M")
    now_iso = now_dt.isoformat()
    # Une étape inconnue n'est jamais considérée comme une lecture fiable.
    # On préfère afficher une erreur plutôt que d'inventer ou mal classer le colis.
    check_ok = tracking.get("status") not in ("error", "unknown")

    mail_result: dict[str, str] | None = None
    if check_ok and tracking.get("status") == "ready" and mail_check_due(order):
        mail_result = fetch_yopmail_pickup_code(str(order.get("email", "")))

    with lock:
        orders = load_orders()
        for item in orders:
            if item.get("id") == order_id:
                item["last_check"] = now
                item["last_check_iso"] = now_iso
                item["last_check_ok"] = check_ok

                if check_ok:
                    # On ne remplace le statut affiché que lorsqu'une lecture complète
                    # a réussi. Ainsi, une panne temporaire de Hacoo ne détruit pas le
                    # dernier statut fiable connu.
                    previous_signature = clean_text(
                        f"{item.get('event_title', '')}|{item.get('event_detail', '')}|{item.get('event_date', '')}"
                    )
                    item.update(tracking)
                    if mail_result is not None:
                        item["last_mail_check_iso"] = now_iso
                        item["pickup_code_status"] = mail_result.get("status", "")
                        item["pickup_code_error"] = mail_result.get("error", "")
                        item["pickup_email_subject"] = mail_result.get("subject", "")
                        if mail_result.get("code"):
                            item["pickup_code"] = mail_result["code"]
                            item["pickup_code_found_at"] = now_iso
                            item["pickup_code_source"] = "yopmail"
                    detected_place = clean_text(tracking.get("locker", ""))
                    if detected_place and not clean_text(item.get("delivery_place", "")):
                        item["delivery_place"] = detected_place
                        item["delivery_place_source"] = "hacoo"
                    item["last_success_iso"] = now_iso
                    item["refresh_error"] = ""
                    item["detail"] = clean_text(
                        f"{tracking['event_title']} — {tracking['event_detail']}"
                    )
                    current_signature = clean_text(
                        f"{item.get('event_title', '')}|{item.get('event_detail', '')}|{item.get('event_date', '')}"
                    )
                    history = item.setdefault("event_history", [])
                    if current_signature and current_signature != previous_signature:
                        history.append({
                            "status": item.get("status"),
                            "title": item.get("event_title"),
                            "detail": item.get("event_detail"),
                            "event_date": item.get("event_date"),
                            "observed_at": now_iso,
                        })
                        item["event_history"] = history[-100:]
                else:
                    if tracking.get("status") == "unknown":
                        unknown_text = clean_text(
                            f"{tracking.get('event_title', '')} — {tracking.get('event_detail', '')}"
                        ).strip(" —")
                        item["refresh_error"] = (
                            "Étape Hacoo non reconnue : " + unknown_text
                            if unknown_text else
                            "La dernière étape Hacoo ne correspond à aucun statut connu."
                        )
                    else:
                        item["refresh_error"] = clean_text(
                            tracking.get("event_detail") or "Hacoo n'a pas répondu correctement."
                        )

                    # Si un statut fiable existe déjà, on le conserve. Sinon, la ligne
                    # passe clairement en erreur rouge, sans supposer un statut.
                    if not item.get("last_success_iso"):
                        item["status"] = "error"
                        item["status_label"] = (
                            "Erreur : statut non reconnu"
                            if tracking.get("status") == "unknown"
                            else STATUS_LABELS["error"]
                        )
                        item["event_title"] = tracking.get("event_title") or "Aucun statut fiable reçu"
                        item["event_detail"] = tracking.get("event_detail") or "Cliquez sur Actualiser pour réessayer."
                        item["event_date"] = tracking.get("event_date", "")
                break
        updated = next((o for o in orders if o.get("id") == order_id), None)
        auto_archived = False

        # V8.5 : archivage automatique uniquement quand la DERNIÈRE étape Hacoo
        # confirme explicitement une remise au destinataire / un retrait client.
        # Un colis simplement « prêt pour le ramassage » reste dans À récupérer.
        if updated and check_ok and tracking.get("status") == "delivered":
            updated["recovered_at"] = (
                tracking.get("event_date")
                or updated.get("recovered_at")
                or now_iso
            )
            archive_order_locked(
                orders,
                updated,
                reason="automatic_confirmed_recovered",
            )
            auto_archived = True

        save_orders(orders)

    if updated and mail_result and mail_result.get("code"):
        create_database_backup("code_retrait_trouve")
    if updated and not auto_archived:
        learn_from_order(updated)
    if auto_archived:
        create_database_backup("commande_recuperee_automatiquement")
        archived = next((o for o in load_archives() if o.get("id") == order_id), None)
        return archived or updated
    return updated


def refresh_interval_seconds(order: dict[str, Any]) -> int:
    """Fréquence automatique adaptée à l'étape du colis."""
    status = order.get("status", "unknown")

    if status == "delivered":
        return 365 * 24 * 60 * 60  # jamais en pratique
    if status == "ready":
        # Recherche automatiquement le code toutes les 30 min tant qu'il manque.
        return 12 * 60 * 60 if order.get("pickup_code") else 30 * 60
    if status == "delivery":
        return 45 * 60
    if order.get("distribution_departure_date"):
        return 60 * 60
    if status == "distribution_center":
        return 2 * 60 * 60
    if status == "transit":
        return 6 * 60 * 60
    if status in ("preparing", "packed"):
        return 12 * 60 * 60
    if status == "problem":
        return 6 * 60 * 60
    return 3 * 60 * 60


def refresh_priority(order: dict[str, Any]) -> tuple[int, str]:
    """Les étapes proches de l'arrivée passent en premier dans la file."""
    status = order.get("status", "unknown")
    if status == "delivery":
        rank = 0
    elif order.get("distribution_departure_date"):
        rank = 1
    elif status == "distribution_center":
        rank = 2
    elif status == "transit":
        rank = 3
    elif status in ("preparing", "packed"):
        rank = 4
    elif status == "problem":
        rank = 5
    elif status in ("unknown", "error"):
        rank = 6
    elif status == "ready":
        rank = 7
    else:
        rank = 8
    return rank, str(order.get("last_check_iso") or "")


def order_is_due(order: dict[str, Any], now: datetime | None = None) -> bool:
    if order.get("status") == "delivered":
        return False
    now = now or datetime.now().astimezone()
    raw = order.get("last_check_iso") or order.get("last_success_iso")
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(raw)
        if last.tzinfo is None:
            last = last.astimezone()
    except (TypeError, ValueError):
        return True
    return (now - last).total_seconds() >= refresh_interval_seconds(order)


def queued_update(order_id: int, use_jitter: bool = True) -> dict[str, Any] | None:
    """Exécute une lecture sans jamais dépasser la limite globale de workers."""
    try:
        if use_jitter and REFRESH_JITTER_MAX_SECONDS:
            time.sleep(random.uniform(REFRESH_JITTER_MIN_SECONDS, REFRESH_JITTER_MAX_SECONDS))
        return update_one(order_id)
    finally:
        with refresh_state_lock:
            active_order_ids.discard(order_id)


def enqueue_refresh(order_id: int, use_jitter: bool = True) -> bool:
    """Ajoute une commande à la file, sauf si elle y est déjà ou est en cours."""
    with refresh_state_lock:
        if order_id in active_order_ids:
            return False
        active_order_ids.add(order_id)
    try:
        refresh_executor.submit(queued_update, order_id, use_jitter)
        return True
    except Exception:
        with refresh_state_lock:
            active_order_ids.discard(order_id)
        raise


def bulk_refresh_worker(order_ids: list[int]) -> None:
    """Actualise toutes les commandes une par une, avec une pause variable."""
    global bulk_refresh_state
    try:
        for index, order_id in enumerate(order_ids):
            with lock:
                order = next((o for o in load_orders() if int(o.get("id", -1)) == order_id), None)
            if not order:
                with bulk_refresh_lock:
                    bulk_refresh_state["completed"] = index + 1
                continue

            with bulk_refresh_lock:
                bulk_refresh_state["current_order_id"] = order_id
                bulk_refresh_state["current_order_name"] = str(order.get("name") or f"Commande {order_id}")

            try:
                # On réutilise directement la lecture unitaire afin de garantir
                # qu'une seule navigation Playwright est lancée à la fois.
                update_one(order_id)
            except Exception as exc:
                app.logger.exception("Échec de l'actualisation globale pour %s: %s", order_id, exc)
                with bulk_refresh_lock:
                    bulk_refresh_state["errors"] += 1
            finally:
                with bulk_refresh_lock:
                    bulk_refresh_state["completed"] = index + 1

            # Pas de pause après la dernière commande.
            if index < len(order_ids) - 1:
                time.sleep(random.uniform(REFRESH_JITTER_MIN_SECONDS, REFRESH_JITTER_MAX_SECONDS))
    finally:
        with bulk_refresh_lock:
            bulk_refresh_state.update({
                "running": False,
                "current_order_id": None,
                "current_order_name": "",
                "finished_at": datetime.now().astimezone().isoformat(),
            })


def start_bulk_refresh() -> tuple[bool, dict[str, Any]]:
    """Démarre une actualisation forcée de toutes les commandes actives."""
    global bulk_refresh_state
    with bulk_refresh_lock:
        if bulk_refresh_state.get("running"):
            return False, dict(bulk_refresh_state)

        orders = [o for o in load_orders() if o.get("status") != "delivered"]
        orders.sort(key=lambda o: (refresh_priority(o), -int(o.get("progress") or 0)))
        order_ids = [int(o["id"]) for o in orders]
        now = datetime.now().astimezone().isoformat()
        bulk_refresh_state = {
            "running": bool(order_ids),
            "total": len(order_ids),
            "completed": 0,
            "current_order_id": None,
            "current_order_name": "",
            "started_at": now,
            "finished_at": now if not order_ids else None,
            "errors": 0,
        }
        snapshot = dict(bulk_refresh_state)

    if order_ids:
        threading.Thread(target=bulk_refresh_worker, args=(order_ids,), daemon=True, name="hacoo-bulk-refresh").start()
    return True, snapshot


def enqueue_due_orders() -> int:
    """Place toutes les commandes arrivées à échéance dans la file prioritaire."""
    now = datetime.now().astimezone()
    due = [o for o in load_orders() if order_is_due(o, now)]
    due.sort(key=refresh_priority)
    queued = 0
    for order in due:
        if enqueue_refresh(int(order["id"]), use_jitter=True):
            queued += 1
    return queued


def background_checker() -> None:
    # Premier passage rapide après le démarrage, puis réveil toutes les cinq minutes.
    time.sleep(15)
    while True:
        enqueue_due_orders()
        time.sleep(SCHEDULER_TICK_SECONDS)


@app.before_request
def require_login():
    if request.endpoint in {"login", "health", "static"}:
        return None
    if not APP_PASSWORD:
        return None
    if not session.get("authenticated"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Authentification requise."}), 401
        return redirect(url_for("login", next=request.path))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if secrets.compare_digest(username, APP_USERNAME) and secrets.compare_digest(password, APP_PASSWORD):
            session.clear()
            session["authenticated"] = True
            return redirect(request.args.get("next") or url_for("home"))
        error = "Identifiant ou mot de passe incorrect."
    return render_template("login.html", error=error, username=APP_USERNAME)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/health")
def health():
    return jsonify({"ok": True, "version": APP_VERSION})


@app.get("/api/backup")
def download_backup():
    """Export manuel conservé pour dépannage, sans bouton dans l'interface."""
    backup = create_database_backup("export")
    if not backup:
        return jsonify({"error": "Sauvegarde impossible."}), 500
    return send_file(
        backup,
        mimetype="application/vnd.sqlite3",
        as_attachment=True,
        download_name=f"hacoo_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db",
        max_age=0,
    )


@app.get("/api/storage-diagnostic")
def storage_diagnostic():
    backups = sorted(BACKUP_DIR.glob("hacoo_*.db"), key=lambda path: path.stat().st_mtime, reverse=True)
    return jsonify({
        "version": APP_VERSION,
        "storage_engine": "SQLite",
        "data_dir_env_raw": RAW_DATA_DIR,
        "data_dir": str(DATA_DIR),
        "data_dir_resolved": str(DATA_DIR.resolve()),
        "data_dir": str(DATA_DIR),
        "database_path": str(DB_FILE),
        "database_exists": DB_FILE.exists(),
        "database_size": DB_FILE.stat().st_size if DB_FILE.exists() else 0,
        "writable": os.access(DATA_DIR, os.W_OK),
        "orders_count": len(load_orders()),
        "archives_count": len(load_archives()),
        "automatic_backups_count": len(backups),
        "latest_backup": backups[0].name if backups else None,
    })


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/api/orders")
def get_orders():
    orders = load_orders()
    now = datetime.now().astimezone()
    for order in orders:
        order["availability_prediction"] = prediction_for_order(order)
        order["arrival_prediction"] = arrival_prediction_for_order(order)
        interval = refresh_interval_seconds(order)
        order["refresh_interval_minutes"] = interval // 60
        raw = order.get("last_check_iso") or order.get("last_success_iso")
        next_refresh = now
        if raw:
            try:
                last = datetime.fromisoformat(raw)
                if last.tzinfo is None:
                    last = last.astimezone()
                next_refresh = last + timedelta(seconds=interval)
            except (TypeError, ValueError):
                pass
        order["next_automatic_refresh"] = next_refresh.isoformat()
    return jsonify(orders)


@app.post("/api/orders")
def add_order():
    data = request.get_json(force=True)
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip()
    url = str(data.get("url", "")).strip()
    delivery_place = ""
    if not name or not email or not url.startswith(("http://", "https://")):
        return jsonify({"error": "Nom, e-mail et lien valides obligatoires."}), 400

    with lock:
        orders = load_orders()
        order = {
            "id": int(time.time() * 1000),
            "name": name,
            "email": email,
            "url": url,
            "status": "preparing",
            "status_label": STATUS_LABELS["preparing"],
            "event_title": "Première vérification en cours…",
            "event_detail": "",
            "event_date": "",
            "ready_since": "",
            "transit_start_date": "",
            "accepted_center_date": "",
            "distribution_departure_date": "",
            "out_for_delivery_date": "",
            "eta": "",
            "locker": "",
            "delivery_place": delivery_place,
            "delivery_place_source": "",
            "event_history": [],
            "last_check": "Jamais",
            "last_check_iso": "",
            "last_success_iso": "",
            "last_check_ok": False,
            "refresh_error": "",
            "pickup_code": "",
            "pickup_code_status": "waiting",
            "pickup_code_error": "",
            "pickup_code_found_at": "",
            "pickup_code_source": "",
            "pickup_email_subject": "",
            "last_mail_check_iso": "",
            "created": datetime.now().strftime("%d/%m/%Y à %H:%M"),
        }
        orders.insert(0, order)
        save_orders(orders)
        create_database_backup("commande_ajoutee")

    enqueue_refresh(order["id"], use_jitter=False)
    return jsonify(order), 201


@app.patch("/api/orders/<int:order_id>")
def edit_order(order_id: int):
    data = request.get_json(force=True)
    delivery_place = str(data.get("delivery_place", "")).strip()
    with lock:
        orders = load_orders()
        order = next((o for o in orders if o.get("id") == order_id), None)
        if not order:
            return jsonify({"error": "Commande introuvable."}), 404
        order["delivery_place"] = delivery_place
        order["delivery_place_source"] = "manual" if delivery_place else ""
        save_orders(orders)
        create_database_backup("commande_modifiee")
    return jsonify(order)



@app.post("/api/orders/<int:order_id>/pickup-code")
def refresh_pickup_code(order_id: int):
    with lock:
        order = next((item for item in load_orders() if item.get("id") == order_id), None)
    if not order:
        return jsonify({"error": "Commande introuvable."}), 404
    if order.get("status") != "ready":
        return jsonify({"error": "Le colis n'est pas encore prêt au retrait."}), 409

    result = fetch_yopmail_pickup_code(str(order.get("email", "")))
    now_iso = datetime.now().astimezone().isoformat()
    with lock:
        orders = load_orders()
        current = next((item for item in orders if item.get("id") == order_id), None)
        if not current:
            return jsonify({"error": "Commande introuvable."}), 404
        current["last_mail_check_iso"] = now_iso
        current["pickup_code_status"] = result.get("status", "")
        current["pickup_code_error"] = result.get("error", "")
        current["pickup_email_subject"] = result.get("subject", "")
        if result.get("code"):
            current["pickup_code"] = result["code"]
            current["pickup_code_found_at"] = now_iso
            current["pickup_code_source"] = "yopmail"
        save_orders(orders)
    if result.get("code"):
        create_database_backup("code_retrait_trouve")
    return jsonify(current)


@app.get("/api/archives")
def get_archives():
    archives = load_archives()
    archives.sort(key=lambda o: str(o.get("archived_at", "")), reverse=True)
    return jsonify(archives)


@app.post("/api/orders/<int:order_id>/archive")
def archive_order(order_id: int):
    with lock:
        orders = load_orders()
        order = next((o for o in orders if o.get("id") == order_id), None)
        if not order:
            return jsonify({"error": "Commande introuvable."}), 404
        order["status"] = "delivered"
        order["status_label"] = STATUS_LABELS["delivered"]
        order["recovered_at"] = datetime.now().astimezone().isoformat()
        archive_order_locked(orders, order, reason="manual_recovered")
        save_orders(orders)
        create_database_backup("commande_archivee")
    return jsonify({"ok": True})


@app.post("/api/archives/<int:order_id>/restore")
def restore_order(order_id: int):
    with lock:
        archives = load_archives()
        order = next((o for o in archives if o.get("id") == order_id), None)
        if not order:
            return jsonify({"error": "Archive introuvable."}), 404
        restored = dict(order)
        restored.pop("archived_at", None)
        restored.pop("archive_reason", None)
        restored.pop("recovered_at", None)
        if restored.get("status") == "delivered":
            restored["status"] = "ready" if restored.get("ready_since") else "unknown"
            restored["status_label"] = STATUS_LABELS[restored["status"]]
        orders = [o for o in load_orders() if o.get("id") != order_id]
        orders.insert(0, restored)
        save_orders(orders)
        save_archives([a for a in archives if a.get("id") != order_id])
        create_database_backup("archive_restauree")
    return jsonify(restored)


@app.delete("/api/archives/<int:order_id>")
def delete_archive(order_id: int):
    with lock:
        archives = load_archives()
        found = any(a.get("id") == order_id for a in archives)
        if not found:
            return jsonify({"error": "Archive introuvable."}), 404
        save_archives([a for a in archives if a.get("id") != order_id])
        create_database_backup("archive_supprimee")
    return jsonify({"ok": True, "learning_preserved": True})


@app.get("/api/learning-stats")
def learning_stats():
    learning = load_learning().get("milestones", {})
    order_ids: set[str] = set()
    sample_count = 0
    for section in learning.values():
        samples = section.get("samples", []) if isinstance(section, dict) else []
        sample_count += len(samples)
        for sample in samples:
            key = str(sample.get("key", ""))
            if key:
                order_ids.add(key.split(":", 1)[0])
    return jsonify({"deliveries_analyzed": len(order_ids), "milestone_samples": sample_count})


@app.post("/api/orders/<int:order_id>/refresh")
def refresh_order(order_id: int):
    # Le bouton individuel force une lecture immédiate, mais passe par la même
    # file limitée à cinq connexions simultanées.
    with lock:
        exists = any(o.get("id") == order_id for o in load_orders())
    if not exists:
        return jsonify({"error": "Commande introuvable."}), 404
    queued = enqueue_refresh(order_id, use_jitter=False)
    return jsonify({"queued": queued, "already_running": not queued}), 202


@app.post("/api/orders/refresh-due")
def refresh_due_orders():
    # Le bouton force toutes les commandes actives, strictement une par une.
    started, state = start_bulk_refresh()
    return jsonify({"started": started, **state}), 202


@app.get("/api/orders/refresh-all-status")
def refresh_all_status():
    with bulk_refresh_lock:
        return jsonify(dict(bulk_refresh_state))


@app.delete("/api/orders/<int:order_id>")
def delete_order(order_id: int):
    with lock:
        orders = [o for o in load_orders() if o.get("id") != order_id]
        save_orders(orders)
        create_database_backup("commande_supprimee")
    return jsonify({"ok": True})


def start_background_checker() -> None:
    if os.environ.get("DISABLE_BACKGROUND_CHECKER", "0") == "1":
        return
    thread = threading.Thread(target=background_checker, daemon=True, name="hacoo-background-checker")
    thread.start()


start_background_checker()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="0.0.0.0", port=port, debug=False)
