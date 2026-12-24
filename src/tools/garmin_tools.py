"""Tools MCP garmin_* (spec section 7.1 à 7.10)."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Callable

from src.analysis.series import ANALYSIS_TYPES, analyse, downsample, moving_time, pauses
from src.analysis.swim import analyse_swim
from src.analysis.swim import annotate as annotate_swim
from src.garmin_client import GarminAuthenticationError, GarminClient, GarminUnavailableError, classify_error
from src.models import monday_of_week, now_paris, today_paris
from src.workout_builder import build_workout

logger = logging.getLogger(__name__)

CACHE_FRESHNESS = timedelta(hours=1)
# Type de cache des séries d'activité. Suffixe de version : les séries mises en cache avant
# l'ajout de `power_w` / `cadence_rpm` (type "activity_details") sont relues une fois chez
# Garmin ; une activité terminée ne change plus, le cache reste sans expiration.
_DETAILS_CACHE_TYPE = "activity_details_v2"
_RECOVERY_CACHE_TYPES = (
    "hrv",
    "training_readiness",
    "health_status",
    "stress",
    "respiration",
    "skin_temperature",
    "recovery_trends",
)


def _get_cached(
    conn: sqlite3.Connection, type_: str, date_key: str, *, ignore_freshness: bool = False
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload_json, fetched_at FROM garmin_cache WHERE type = ? AND date = ? "
        "ORDER BY fetched_at DESC LIMIT 1",
        (type_, date_key),
    ).fetchone()
    if row is None:
        return None
    if not ignore_freshness:
        fetched_at = datetime.fromisoformat(row["fetched_at"])
        if now_paris() - fetched_at > CACHE_FRESHNESS:
            return None
    return json.loads(row["payload_json"])


def _store_cache(conn: sqlite3.Connection, type_: str, date_key: str, payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO garmin_cache (date, type, payload_json, fetched_at) VALUES (?, ?, ?, ?)",
        (date_key, type_, json.dumps(payload), now_paris().isoformat()),
    )
    conn.commit()


def _parse_date(date_str: str | None) -> date:
    if date_str is None:
        return today_paris()
    return date.fromisoformat(date_str)


def _error(message: str, error_type: str = "invalid_input") -> dict[str, Any]:
    """Réponse d'erreur commune à tous les tools : `status` "error", `error` (booléen
    historique, conservé), `message` (message exact) et `error_type` : "auth" | "network" |
    "rate_limit" | "unknown" pour un échec d'accès à Garmin, "invalid_input" pour un paramètre
    refusé avant tout appel. `error_detail` regroupe {type, message}."""
    return {
        "error": True,
        "status": "error",
        "message": message,
        "error_type": error_type,
        "error_detail": {"type": error_type, "message": message},
    }


def _availability(block: dict[str, Any]) -> str:
    """Disponibilité d'un bloc : celle calculée par le client (sommeil, Body Battery, FC de
    repos distinguent "zero" de "empty"), sinon déduite de `status`."""
    if block.get("availability") in ("ok", "zero", "empty", "error"):
        return block["availability"]
    return {"ok": "ok", "no_data": "empty"}.get(block.get("status"), "error")


def _cacheable(payload: dict[str, Any]) -> bool:
    """Ni une absence de donnée, ni une réponse amputée par une panne partielle : les deux
    doivent être relues chez Garmin dès l'appel suivant."""
    return (
        payload.get("status") != "no_data"
        and payload.get("durations_status") != "error"
        and not payload.get("metrics_in_error")
    )


def _garmin_error(exc: Exception) -> dict[str, Any]:
    """Réponse d'erreur pour un échec d'accès à Garmin, typée d'après l'exception."""
    return _error(_garmin_error_message(exc), classify_error(exc))


def _garmin_error_message(exc: Exception) -> str:
    if isinstance(exc, GarminAuthenticationError):
        return f"Identifiants Garmin invalides : {exc}"
    if isinstance(exc, GarminUnavailableError):
        return f"Garmin Connect injoignable : {exc}"
    return f"Erreur inattendue lors de l'appel à Garmin Connect : {exc}"


# Forme de `get_scheduled_workouts` non validée contre un vrai compte (cf. README "Limites
# connues") : parsing défensif tolérant plusieurs clés plausibles plutôt qu'une hypothèse
# unique non vérifiée.
def _iter_scheduled_entries(raw: Any) -> list[dict[str, Any]]:
    # "calendarItems" confirmé sur un vrai compte (cf. README) — plus besoin de deviner
    # d'autres clés jamais observées en pratique.
    if isinstance(raw, list):
        return [e for e in raw if isinstance(e, dict)]
    if isinstance(raw, dict):
        value = raw.get("calendarItems")
        if isinstance(value, list):
            return [e for e in value if isinstance(e, dict)]
    return []


# Valeurs d'`itemType` confirmées sur un vrai compte (cf. README "Limites connues") :
# "workout" = séance structurée programmée (créée via garmin_push_workout, seule qui nous
# intéresse ici) ; "activity" = activité déjà réalisée ; "event" = échéance/course objectif
# (ex. "Odyssea") ; "nap" = repère de calendrier sans rapport (sommeil). Liste blanche plutôt
# que liste noire ("!= activity" uniquement, comme avant) : plus sûr si Garmin ajoute d'autres
# itemType à l'avenir, et corrige au passage un faux négatif potentiel de anti-doublon contre
# "event"/"nap" (jamais déclenché en pratique, mais latent).
_SCHEDULED_WORKOUT_ITEM_TYPE = "workout"


def _iter_pushed_workout_entries(raw: Any) -> list[dict[str, Any]]:
    return [e for e in _iter_scheduled_entries(raw) if e.get("itemType") == _SCHEDULED_WORKOUT_ITEM_TYPE]


def _extract_workout_id(raw: Any) -> int | None:
    # "workoutId" avant "id" : confirmé sur un vrai compte que ce sont deux identifiants
    # différents sur une entrée de calendrier — "id" est l'occurrence programmée, "workoutId"
    # le template (celui attendu par garmin_delete_workout/schedule_workout). Sur la réponse
    # d'upload_workout (pas une entrée de calendrier), seul "workoutId" existe.
    if isinstance(raw, dict):
        value = raw.get("workoutId") or raw.get("id")
        if isinstance(value, (int, str)):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _find_duplicate_scheduled_workout(raw: Any, *, name: str, date_str: str) -> dict[str, Any] | None:
    for entry in _iter_pushed_workout_entries(raw):
        entry_name = entry.get("title") or entry.get("workoutName") or entry.get("name")
        entry_date = entry.get("date") or entry.get("calendarDate")
        if entry_name == name and entry_date == date_str:
            return {"workout_id": _extract_workout_id(entry), "scheduled_date": entry_date}
    return None


# sportTypeKey observé sur les entrées de calendrier itemType="workout" (confirmé sur un vrai
# compte) : reprend exactement les clés que build_workout écrit lui-même (cf. _SPORT_TYPE dans
# src/workout_builder.py) — une clé absente de cette table est retournée telle quelle plutôt
# que de lever une erreur (même tolérance que ACTIVITY_TYPE_MAP dans src/garmin_client.py).
_SPORT_TYPE_KEY_TO_DISCIPLINE = {"running": "course", "cycling": "velo", "swimming": "nage"}


def _scheduled_workout_summary(entry: dict[str, Any]) -> dict[str, Any]:
    sport_type_key = entry.get("sportTypeKey")
    return {
        "workout_id": _extract_workout_id(entry),
        "name": entry.get("title") or entry.get("workoutName") or entry.get("name"),
        "date": entry.get("date") or entry.get("calendarDate"),
        "discipline": _SPORT_TYPE_KEY_TO_DISCIPLINE.get(sport_type_key, sport_type_key),
    }


def _month_range(start: date, end: date) -> list[tuple[int, int]]:
    """Liste des (year, month) couvrant [start, end] inclus — get_scheduled_workouts
    n'interroge Garmin que mois par mois, pas de plage de dates directe côté API."""
    months = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return months


def build_garmin_tools(client: GarminClient, conn: sqlite3.Connection) -> dict[str, Callable[..., Any]]:
    """Construit les tools garmin_* liés à un `GarminClient` et une connexion DB donnés."""

    def _last_sync() -> dict[str, Any]:
        """Dernière synchro montre -> Garmin Connect, jamais bloquante : en cas d'échec
        d'accès, `status` "error" + `error_type` / `message`, `at` null."""
        empty = {"at": None, "age_minutes": None, "source": None, "device": None}
        try:
            sync = client.get_last_sync()
        except Exception as exc:
            return {**empty, "status": "error", "error_type": classify_error(exc), "message": _garmin_error_message(exc)}
        return {**empty, **sync} if isinstance(sync, dict) else {**empty, "status": "no_data"}

    async def garmin_sync() -> dict[str, Any]:
        """Force le rafraîchissement de toutes les données du jour (statut et charge
        d'entraînement, Body Battery, VO2max, FC repos, sommeil, activités des 7 derniers
        jours, seuil lactique, minutes d'intensité) et les écrit en cache — sauf les blocs
        `no_data`.

        Sortie : `status` "ok", `synced_at` (heure de CET appel, ISO Europe/Paris) et
        `last_sync` = heure de la dernière synchro de la MONTRE vers Garmin Connect
        (`at` ISO Europe/Paris, `age_minutes`, `source`, `device`) : si `at` est antérieur à
        une séance, celle-ci n'est pas encore arrivée chez Garmin. En cas d'échec :
        `status` "error", `error_type` ("auth" | "network" | "rate_limit" | "unknown"),
        `message` exact."""
        try:
            today = today_paris()
            week_start = monday_of_week(today)
            payloads = client.sync_all(today)
        except Exception as exc:
            logger.warning("garmin_sync failed: %s", exc)
            return _error(f"Impossible de se connecter à Garmin Connect: {exc}", classify_error(exc))

        date_keys = {
            "training_status": today.isoformat(),
            "body_battery": today.isoformat(),
            "vo2max": today.isoformat(),
            "resting_hr": today.isoformat(),
            "sleep": today.isoformat(),
            "recent_activities": f"{today.isoformat()}:days=7",
            "training_load": today.isoformat(),
            "training_load_balance": today.isoformat(),
            "lactate_threshold": today.isoformat(),
            "intensity_minutes": week_start.isoformat(),
        }
        for type_, payload in payloads.items():
            # Pas de mise en cache d'une absence de donnée (cf. _fetch_cached).
            if isinstance(payload, dict) and payload.get("status") == "no_data":
                continue
            _store_cache(conn, type_, date_keys[type_], payload)

        # Les données de récupération ne sont pas relues ici : leur cache du jour est vidé pour
        # que le prochain appel de leur tool aille chercher les valeurs d'après la synchro.
        conn.executemany(
            "DELETE FROM garmin_cache WHERE type = ? AND date LIKE ?",
            [(type_, f"{today.isoformat()}%") for type_ in _RECOVERY_CACHE_TYPES],
        )
        conn.commit()

        synced_at = now_paris().isoformat()
        return {"status": "ok", "synced_at": synced_at, "last_sync": _last_sync()}

    def _fetch_cached(
        type_: str,
        key: str,
        fetch: Callable[[], dict[str, Any]],
        *,
        ignore_freshness: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Lecture cache -> sinon appel Garmin, avec le champ `status` commun (P3).

        Une réponse `no_data` n'est PAS mise en cache : une donnée qui arrive en retard
        (synchro tardive de la montre) doit apparaître dès l'appel suivant, pas une heure
        plus tard. Les payloads mis en cache avant l'ajout de `status` reçoivent "ok".
        """
        cached = None if force_refresh else _get_cached(conn, type_, key, ignore_freshness=ignore_freshness)
        if cached is None:
            try:
                cached = fetch()
            except Exception as exc:
                return _garmin_error(exc)
            if _cacheable(cached):
                _store_cache(conn, type_, key, cached)
        return {"status": "ok", **cached}

    async def garmin_get_training_status(force_refresh: bool = False) -> dict[str, Any]:
        """Statut d'entraînement Garmin : `training_status` (libellé Garmin, ex.
        "PRODUCTIVE_1"), `acute_load`, `chronic_load`, `date` (date réelle des données, jusqu'à
        7 jours en arrière). `status` : "ok" | "no_data" | erreur."""
        today = today_paris()
        return _fetch_cached(
            "training_status", today.isoformat(), lambda: client.get_training_status(today), force_refresh=force_refresh
        )

    async def garmin_get_body_battery(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Body Battery du jour (`date` YYYY-MM-DD, défaut aujourd'hui) : `at_wake` (niveau
        au réveil), `min` / `max` (niveaux extrêmes de la journée), `latest` + `latest_at`
        (dernier niveau mesuré et son horodatage), `charged` / `drained` (cumuls de points
        rechargés / consommés sur la journée, pas des niveaux), `value` (= `latest`, conservé
        pour compatibilité). Niveaux sur 0-100. Heures (ISO Europe/Paris) : `min_at`,
        `max_at`, `latest_at`, `at_wake_at` (fin de la nuit ; null si la nuit n'a pas été
        enregistrée). `availability` : "ok" | "zero" (points tous à 0) | "empty".
        `status` : "ok" | "no_data" (aucun point exploitable, valeurs null) | erreur
        (`error_type`, `message`)."""
        try:
            target_date = _parse_date(date)
        except ValueError:
            return _error(f"Date invalide : {date}")
        iso = target_date.isoformat()
        result = _fetch_cached("body_battery", iso, lambda: client.get_body_battery(iso), force_refresh=force_refresh)
        return result if result.get("error") else {"date": iso, **result}

    async def garmin_get_vo2max(force_refresh: bool = False) -> dict[str, Any]:
        """VO2max course (`running_vo2max`) et vélo (`cycling_vo2max`), `date` réelle de la
        dernière valeur (jusqu'à 7 jours en arrière). `status` : "ok" | "no_data" | erreur."""
        today = today_paris()
        return _fetch_cached("vo2max", today.isoformat(), lambda: client.get_vo2max(today), force_refresh=force_refresh)

    async def garmin_get_resting_hr(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """FC de repos (bpm) du jour (`date` YYYY-MM-DD, défaut aujourd'hui), avec
        `measured_on` (jour de la mesure), `last_sync_at` (dernière synchro montre prise en
        compte, ISO Europe/Paris) et `provisoire` (true pour le jour en cours : valeur encore
        susceptible d'être recalculée). Garmin ne date la FC de repos qu'au jour, sans heure :
        `measured_on` + `last_sync_at` constituent l'horodatage disponible. `availability` :
        "ok" | "zero" (valeur 0 renvoyée : non exploitable) | "empty". `status` : "ok" |
        "no_data" (`resting_hr` null) | erreur (`error_type`, `message`)."""
        try:
            target_date = _parse_date(date)
        except ValueError:
            return _error(f"Date invalide : {date}")
        iso = target_date.isoformat()
        result = _fetch_cached("resting_hr", iso, lambda: client.get_resting_hr(iso), force_refresh=force_refresh)
        if result.get("error"):
            return result
        # La FC repos du jour en cours est recalculée par Garmin au fil des synchros : une
        # valeur lue le matin peut encore changer (cf. `last_sync_at`).
        return {"date": iso, "provisoire": target_date == today_paris(), **result}

    async def garmin_get_sleep(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Nuit se terminant le jour `date` (YYYY-MM-DD, défaut aujourd'hui) : durées en
        minutes (totale, profond, léger, paradoxal, éveillé) et `score`. `status` : "ok" |
        "no_data" (nuit non synchronisée : toutes les valeurs null, jamais 0) | erreur
        (`error_type`, `message`). `availability` : "ok" | "zero" (durée 0 renvoyée) |
        "empty" (aucune nuit enregistrée)."""
        try:
            target_date = _parse_date(date)
        except ValueError:
            return _error(f"Date invalide : {date}")
        iso = target_date.isoformat()
        result = _fetch_cached("sleep", iso, lambda: client.get_sleep(iso), force_refresh=force_refresh)
        return result if result.get("error") else {"date": iso, **result}

    def _daily_recovery(
        type_: str, date_str: str | None, fetch: Callable[[str], dict[str, Any]], force_refresh: bool
    ) -> dict[str, Any]:
        """Corps commun des tools de récupération : date, cache 1h, `provisoire`."""
        try:
            target_date = _parse_date(date_str)
        except ValueError:
            return _error(f"Date invalide : {date_str}")
        iso = target_date.isoformat()
        result = _fetch_cached(type_, iso, lambda: fetch(iso), force_refresh=force_refresh)
        if result.get("error"):
            return result
        return {"date": iso, "provisoire": target_date == today_paris(), **result}

    async def garmin_get_hrv(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """VFC (variabilité de la fréquence cardiaque, en ms) de la nuit se terminant le jour
        `date` (YYYY-MM-DD, défaut aujourd'hui) : `last_night_avg_ms` (moyenne de la nuit),
        `last_night_5min_high_ms`, `weekly_avg_ms` (moyenne 7 jours Garmin),
        `baseline_low_ms` / `baseline_high_ms` (plage de référence personnelle),
        `baseline_low_upper_ms` (seuil sous lequel Garmin juge la VFC basse), `garmin_status`
        et `garmin_feedback` (libellés bruts). Pendant la calibration (environ 3 semaines de
        port la nuit), moyenne 7 jours et plage valent null, `garmin_status` "NONE" et
        `garmin_feedback` "ONBOARDING_…". `measured_on` : jour de la mesure ;
        `sleep_start_at`, `sleep_end_at`, `calculated_at` en ISO Europe/Paris. `status` :
        "ok" | "no_data" (nuit absente : null, jamais 0) | erreur (`error_type`, `message`).
        `availability` : "ok" | "zero" | "empty"."""
        return _daily_recovery("hrv", date, client.get_hrv, force_refresh)

    async def garmin_get_training_readiness(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Préparation à l'entraînement Garmin du jour `date` (YYYY-MM-DD, défaut
        aujourd'hui). `morning` : score calculé au réveil (null si Garmin n'en a pas calculé
        avant 14h) ; `latest` : dernier score de la journée ; tous deux sur l'appareil
        principal. `latest_other_device` : dernier score d'une autre montre du compte, null
        sinon (peut différer de `latest`). Chaque bloc : `score` (0-100), `level`,
        `calculated_at` (ISO Europe/Paris), `context` (cause du recalcul), `feedback`,
        `recovery_time_minutes` (temps de récupération restant en MINUTES, à l'heure
        `calculated_at`), `sleep_score`, `acute_load`, `factors` (`sleep`, `recovery_time`,
        `acute_load`, `hrv`, `sleep_history`, `stress_history` : `percent` 0-100 et
        `feedback`, null si Garmin n'a pas évalué le facteur), `device_id`. `status` :
        "ok" | "no_data" | erreur (`error_type`, `message`). `availability` : "ok" | "zero" |
        "empty"."""
        return _daily_recovery("training_readiness", date, client.get_training_readiness, force_refresh)

    async def garmin_get_health_status(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Health Status Garmin de la nuit se terminant le jour `date` (YYYY-MM-DD, défaut
        aujourd'hui). `metrics` : `hrv` (ms), `sleep_heart_rate` (FC moyenne de la nuit en
        bpm, pas la FC de repos), `respiration` (respirations/min), `spo2` (%),
        `skin_temp_deviation` (écart à la normale en °C). Chaque mesure : `value`, `unit`,
        `usual_low` / `usual_high` (plage habituelle), `vs_usual_range` ("below" | "within" |
        "above"), `garmin_status` et `garmin_percentage` (valeurs brutes Garmin). Tant que la
        plage n'est pas établie (`garmin_status` "ONBOARDING" ou "UNKNOWN"), bornes et écart
        valent null. `outliers_count` : nombre de mesures hors plage selon Garmin ;
        `measured_on`, `updated_at` (ISO Europe/Paris). `status` : "ok" | "no_data" | erreur
        (`error_type`, `message`). `availability` : "ok" | "zero" | "empty"."""
        return _daily_recovery("health_status", date, client.get_health_status, force_refresh)

    async def garmin_get_stress(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Stress Garmin (0-100) de la journée `date` (YYYY-MM-DD, défaut aujourd'hui) :
        `average`, `max`, `latest` + `latest_at` (dernier point mesuré, ISO Europe/Paris),
        durées en minutes `rest_minutes` (repos), `low_minutes`, `medium_minutes`,
        `high_minutes`, plus `activity_minutes` et `uncategorized_minutes` (temps sans niveau
        de stress). Les codes négatifs de Garmin sont exclus. `durations_status` : "ok" |
        "no_data" | "error" (durées illisibles, cause dans `durations_error` : ne pas les
        lire comme absentes). `provisoire` : true pour le jour en cours. `status` : "ok" |
        "no_data" (valeurs null) | erreur (`error_type`, `message`). `availability` : "ok" |
        "zero" | "empty"."""
        return _daily_recovery("stress", date, client.get_stress, force_refresh)

    async def garmin_get_respiration(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Fréquence respiratoire (respirations/min) du jour `date` (YYYY-MM-DD, défaut
        aujourd'hui) : `avg_sleep` (nuit se terminant ce jour), `avg_waking` (éveil), `min` /
        `max` (journée entière, nuit comprise), `latest` + `latest_at`, `sleep_start_at`,
        `sleep_end_at` (ISO Europe/Paris). `provisoire` : true pour le jour en cours.
        `status` : "ok" | "no_data" (valeurs null) | erreur (`error_type`, `message`).
        `availability` : "ok" | "zero" | "empty"."""
        return _daily_recovery("respiration", date, client.get_respiration, force_refresh)

    async def garmin_get_skin_temperature(date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        """Température cutanée de la nuit se terminant le jour `date` (YYYY-MM-DD, défaut
        aujourd'hui) : `deviation_c`, écart en °C à la normale personnelle (négatif = plus
        froid ; 0.0 est une vraie mesure). Garmin ne fournit pas de température absolue.
        `calibration_days` : compteur de calibration Garmin (brut) ; l'écart est null les
        premières nuits. `measured_on`, `sleep_start_at`, `sleep_end_at` (ISO Europe/Paris).
        `status` : "ok" | "no_data" | erreur (`error_type`, `message`). `availability` :
        "ok" | "empty"."""
        return _daily_recovery("skin_temperature", date, client.get_skin_temperature, force_refresh)

    async def garmin_get_recovery_trends(
        end_date: str | None = None, days: int = 28, force_refresh: bool = False
    ) -> dict[str, Any]:
        """Tendances de récupération sur les `days` jours (1 à 90, défaut 28) se terminant à
        `end_date` inclus (YYYY-MM-DD, défaut aujourd'hui). `daily` : une ligne par jour avec
        `date`, `hrv_ms`, `resting_hr` (bpm), `sleep_minutes`, `sleep_score` (null si absent).
        `averages` : pour chaque mesure, `avg_7d` et `avg_28d` = {`value`, `valid_days`},
        sur les 7 et 28 derniers jours calendaires ; les jours sans donnée n'entrent pas dans
        la moyenne et `valid_days` dit combien de jours ont servi (toujours sur 28 jours, même
        si `days` est plus petit). `metrics_in_error` : mesures illisibles ({`type`,
        `message`}), dont la moyenne vaut null : panne, pas absence de données. `status` :
        "ok" | "no_data" | erreur (`error_type`, `message`). `availability` : "ok" | "zero" |
        "empty"."""
        try:
            end = _parse_date(end_date)
        except ValueError:
            return _error(f"Date invalide : {end_date}")
        if not 1 <= days <= 90:
            return _error(f"days doit être compris entre 1 et 90 : {days}")
        key = f"{end.isoformat()}:days={days}"
        return _fetch_cached(
            "recovery_trends", key, lambda: client.get_recovery_trends(end, days), force_refresh=force_refresh
        )

    async def garmin_get_recent_activities(days: int = 7, force_refresh: bool = False) -> dict[str, Any]:
        """Activités des `days` derniers jours (plus récentes en premier).

        `status` : "ok" | "no_data" (appel réussi, aucune activité sur la période ; jamais mis
        en cache) | "error" (échec d'accès : `error_type` + `message`, jamais une liste vide).
        `force_refresh=true` contourne le cache serveur et relit Garmin (à utiliser pour
        relire après une synchro tardive). `last_sync` : dernière synchro de la montre vers
        Garmin Connect (`at`, `age_minutes`, `source`) — une liste vide avec un `last_sync.at`
        antérieur à la séance prévue signifie « pas encore synchronisé », pas « repos ».
        Allures : `allure_*_min_km` (minutes décimales) + `allure_*_mmss` ("4:26")."""
        today = today_paris()

        def fetch() -> dict[str, Any]:
            activities = client.get_recent_activities(today - timedelta(days=days), fetch_limit=days * 4)
            return {"status": "ok" if activities else "no_data", "activities": activities}

        result = _fetch_cached(
            "recent_activities", f"{today.isoformat()}:days={days}", fetch, force_refresh=force_refresh
        )
        return result if result.get("error") else {**result, "last_sync": _last_sync()}

    async def garmin_get_training_load(force_refresh: bool = False) -> dict[str, Any]:
        """Charge aiguë/chronique, ratio (null si pas de charge chronique), `load_status`
        ("optimal" | "high" | "low" | "no_status"), cibles et ACWR. `status` : "ok" |
        "no_data" | erreur."""
        today = today_paris()
        return _fetch_cached(
            "training_load", today.isoformat(), lambda: client.get_training_load(today), force_refresh=force_refresh
        )

    async def garmin_get_training_load_balance(force_refresh: bool = False) -> dict[str, Any]:
        """Charge mensuelle par filière (aérobie faible / élevée / anaérobie) et cibles.
        `status` : "ok" | "no_data" | erreur."""
        today = today_paris()
        return _fetch_cached(
            "training_load_balance",
            today.isoformat(),
            lambda: client.get_training_load_balance(today),
            force_refresh=force_refresh,
        )

    async def garmin_get_lactate_threshold(force_refresh: bool = False) -> dict[str, Any]:
        """Seuil lactique : course (FC, allure min/km, puissance) et FTP vélo. `status` :
        "ok" | "no_data" | erreur. `cycling` : `ftp_watts` (FTP vélo la plus récente enregistrée
        dans Garmin Connect), `ftp_date` (AAAA-MM-JJ), `ftp_source` (origine brute Garmin :
        saisie manuelle, détection automatique…) et son propre `status` : "ok", "no_data"
        (aucune FTP vélo chez Garmin — rien n'est estimé) ou "error" (+ `error {type,
        message}`, échec d'accès sur ce seul champ, le seuil course reste valable)."""
        today = today_paris()
        result = _fetch_cached(
            "lactate_threshold", today.isoformat(), client.get_lactate_threshold, force_refresh=force_refresh
        )
        return result if result.get("error") else {"date": today.isoformat(), **result}

    async def garmin_get_intensity_minutes(
        week_start_date: str | None = None, force_refresh: bool = False
    ) -> dict[str, Any]:
        """Minutes d'intensité modérées/vigoureuses de la semaine (lundi de `week_start_date`,
        défaut semaine courante) et objectif. `status` : "ok" | "no_data" | erreur."""
        try:
            week_start = monday_of_week(_parse_date(week_start_date)) if week_start_date else monday_of_week(today_paris())
        except ValueError:
            return _error(f"Date invalide : {week_start_date}")
        result = _fetch_cached(
            "intensity_minutes",
            week_start.isoformat(),
            lambda: client.get_intensity_minutes(week_start),
            force_refresh=force_refresh,
        )
        return result if result.get("error") else {"week_start_date": week_start.isoformat(), **result}

    async def garmin_get_activity_feedback(activity_id: str) -> dict[str, Any]:
        """Auto-évaluation de l'athlète saisie sur la montre en fin d'activité :
        `sensations` ("Très faible" | "Faible" | "Normal" | "Fort" | "Très fort", valeur brute
        Garmin 0/25/50/75/100 dans `sensations_brut`) et `effort_percu_sur_10` (RPE 1 à 10,
        10 = effort maximal) avec son libellé Garmin `effort_percu_libelle` ("Très léger",
        "Léger", "Modéré", "Difficile", "Très difficile", "Maximal").

        `status` : "ok" | "no_data" (rien saisi pour cette activité : valeurs null ; jamais mis
        en cache, pour voir une saisie faite plus tard dans l'app) | erreur. Cache 1h.
        """
        return _fetch_cached(
            "activity_feedback", str(activity_id), lambda: client.get_activity_feedback(activity_id)
        )

    async def garmin_get_activity_weather(activity_id: str) -> dict[str, Any]:
        """Météo d'une activité : températures en °C, `humidity_percent`, vent
        `wind_speed_kmh` / `wind_gust_kmh` (unité explicite dans `wind_speed_unit` = "km/h",
        unité native Garmin ; rafale null = aucune rafale signalée), `wind_direction_compass`,
        `condition`, station (`station_name`, `station_id`, `station_distance_km` entre la
        station et le départ, `station_far` true au-delà de 15 km : mesure peu
        représentative). Les champs `*_raw` historiques sont conservés. Cache sans
        expiration. `status` : "ok" | erreur."""
        key = str(activity_id)
        # Clé versionnée : les payloads v1 (sans km/h ni distance station) restent en base
        # mais ne sont plus servis.
        return _fetch_cached(
            "activity_weather_v2", key, lambda: client.get_activity_weather(activity_id), ignore_freshness=True
        )

    async def garmin_get_daily_snapshot(date: str | None = None) -> dict[str, Any]:
        """Vue quotidienne en un seul appel, pour l'analyse du jour (`date` YYYY-MM-DD,
        défaut aujourd'hui). Blocs, mêmes formats que les tools unitaires :
        `sleep`, `body_battery`, `resting_hr`, `training_status` (libellé, charges),
        `training_load` (aiguë/chronique, ratio, statut), `training_load_balance` (charge par
        filière), `lactate_threshold`, `vo2max`, `hrv` (VFC de la nuit),
        `training_readiness` (score du matin et dernier score), `health_status` (mesures de la
        nuit et plages habituelles, dont l'écart de température cutanée), `stress`,
        `respiration`.

        Chaque bloc porte son `status` ("ok" | "no_data" | "error" + `message`, `error_type`) et son
        `availability` : "ok" | "zero" (valeur présente mais à 0, non exploitable) | "empty"
        (pas de donnée) | "error" — récapitulé dans `data_availability`. `status` global :
        "error" seulement si tous les blocs sont en erreur, sinon "ok" — `blocks_in_error` /
        `blocks_no_data` disent lesquels manquent. `last_sync` : dernière synchro de la montre
        vers Garmin Connect (`at`, `age_minutes`, `source`). Le seuil lactique est
        toujours la dernière valeur connue (pas datée) ; statut d'entraînement, charge et
        VO2max remontent jusqu'à 7 jours en arrière (champ `date` de chaque bloc).
        """
        try:
            target_date = _parse_date(date)
        except ValueError:
            return _error(f"Date invalide : {date}")
        try:
            blocks = client.get_daily_snapshot(target_date)
        except Exception as exc:
            return _garmin_error(exc)

        # Les blocs "ok" du jour alimentent le cache des tools unitaires (mêmes clés).
        if target_date == today_paris():
            for type_, payload in blocks.items():
                if payload.get("status") == "ok" and _cacheable(payload):
                    _store_cache(conn, type_, target_date.isoformat(), payload)

        in_error = [name for name, b in blocks.items() if b.get("status") == "error"]
        no_data = [name for name, b in blocks.items() if b.get("status") == "no_data"]
        blocks = {name: {**b, "availability": _availability(b)} for name, b in blocks.items()}
        return {
            "status": "error" if len(in_error) == len(blocks) else "ok",
            "date": target_date.isoformat(),
            "generated_at": now_paris().isoformat(),
            "last_sync": _last_sync(),
            "data_availability": {name: b["availability"] for name, b in blocks.items()},
            "blocks_in_error": in_error,
            "blocks_no_data": no_data,
            **blocks,
        }

    async def garmin_health_check() -> dict[str, Any]:
        """Contrôle de la chaîne d'accès Garmin, à appeler AVANT toute analyse (aucun
        argument, jamais mis en cache, ne lève jamais d'exception).

        Fait de vrais appels authentifiés à Garmin. Sortie :
        - `status` : "ok" | "error" ; `error` : null ou {`type`: "auth" | "network" |
          "rate_limit" | "unknown", `message`: message exact de Garmin} (jeton expiré, compte
          verrouillé, limite d'appels, réseau coupé) ;
        - `checked_at` : heure du contrôle (ISO 8601, Europe/Paris) ;
        - `last_sync` : dernière synchro de la MONTRE vers Garmin Connect (pas l'heure de
          l'appel) — `at` (ISO Europe/Paris ou null), `age_minutes`, `source`
          ("device_last_used" | "user_summary"), `device` ;
        - `latest_activity` : {`id`, `start` (ISO), `type`} ou null ;
        - `data_availability` : `activities` ("ok" | "empty" | "error"), `sleep`,
          `body_battery`, `resting_hr` ("ok" | "zero" | "empty" | "error") — "zero" = valeur
          présente mais à 0 (montre non portée : ne pas la lire comme une vraie mesure),
          "empty" = aucune donnée.
        Clés historiques conservées : `connection`, `last_activity`, `freshness`."""
        checked_at = now_paris().isoformat()
        try:
            health = client.get_health(today_paris())
        except Exception as exc:  # get_health ne lève pas ; filet de sécurité
            err = {"type": classify_error(exc), "message": _garmin_error_message(exc)}
            return {
                "status": "error",
                "error": err,
                "checked_at": checked_at,
                "connection": {"status": "error", "message": err["message"]},
                "last_sync": {"status": "error", "at": None, "age_minutes": None, "source": None, "device": None},
                "latest_activity": None,
                "data_availability": {k: "error" for k in ("activities", "sleep", "body_battery", "resting_hr")},
            }
        return {"checked_at": checked_at, **health}

    def _activity_details(activity_id: str) -> dict[str, Any]:
        """Séries de l'activité (cache sans expiration : une activité passée ne change plus).
        Lève l'exception Garmin telle quelle, à mapper par l'appelant."""
        key = str(activity_id)
        cached = _get_cached(conn, _DETAILS_CACHE_TYPE, key, ignore_freshness=True)
        if cached is None:
            cached = client.get_activity_details(activity_id)
            _store_cache(conn, _DETAILS_CACHE_TYPE, key, cached)
        return cached

    def _activity_summary(activity_id: str) -> dict[str, Any] | None:
        """Résumé officiel (sport, distance, durées, vitesses), cache sans expiration. Jamais
        bloquant : None si Garmin ne répond pas (l'analyse retombe alors sur le comportement
        historique, `sport` null)."""
        key = str(activity_id)
        cached = _get_cached(conn, "activity_summary", key, ignore_freshness=True)
        if cached is not None:
            return cached
        try:
            summary = client.get_activity_summary(activity_id)
        except Exception as exc:
            logger.info("résumé d'activité %s indisponible : %s", activity_id, exc)
            return None
        if not isinstance(summary, dict):
            return None
        if summary.get("status") == "ok":
            _store_cache(conn, "activity_summary", key, summary)
        return summary

    async def garmin_get_activity_details(activity_id: str, resolution_s: int | None = None) -> dict[str, Any]:
        """Séries temporelles d'une activité : `time_s` (temps écoulé, s), `heart_rate_bpm`,
        `pace_min_per_km` (minutes décimales), `elevation_m`, `distance_m` (cumulée), plus
        `elapsed_s`, `moving_s` et `pauses`.

        `sport` ("course" | "velo" | "nage" | "renfo" | type Garmin brut, null si le résumé
        Garmin est indisponible). Pour le **vélo**, série supplémentaire `speed_kmh` (vitesse
        en km/h, même échantillonnage) : c'est elle qu'il faut lire ; `pace_min_per_km` est
        conservée pour compatibilité mais n'a pas de sens à vélo.

        `power_w` (W) et `cadence_rpm` (tr/min), même échantillonnage et même `resolution_s` :
        présentes seulement si l'activité en contient (capteur de puissance, home trainer,
        sortie MyWhoosh importée) ; absentes sinon, jamais une série de 0. Sur un home
        trainer, `speed_kmh` est une vitesse virtuelle : l'intensité se lit en puissance.

        `resolution_s` (optionnel) : sous-échantillonne à 1 point par tranche de N secondes
        (médiane), ex. 5 -> ~5x moins de tokens. Sans ce paramètre : séries complètes
        (~30 000 tokens pour 1 h). Pour une analyse chiffrée, préférer
        `garmin_analyse_activity`, qui calcule côté serveur sans renvoyer les séries.
        """
        if resolution_s is not None and resolution_s < 1:
            return _error(f"resolution_s doit être >= 1 (reçu : {resolution_s})")
        try:
            details = _activity_details(activity_id)
        except Exception as exc:
            return _garmin_error(exc)
        # Pauses et temps en mouvement calculés sur la série complète (avant
        # sous-échantillonnage) : un trou de plus de 15 s entre deux points = pause montre.
        t = [x for x in details.get("time_s") or [] if x is not None]
        timing = {
            "elapsed_s": t[-1] - t[0] if t else None,
            "moving_s": moving_time(t) if t else None,
            "pauses": pauses(t),
        }
        if resolution_s is not None and resolution_s > 1:
            details = downsample(details, resolution_s)
        sport = (_activity_summary(activity_id) or {}).get("sport")
        extra: dict[str, Any] = {"sport": sport}
        if sport == "velo":
            extra["speed_kmh"] = [
                round(60 / p, 1) if isinstance(p, (int, float)) and p > 0 else None
                for p in details.get("pace_min_per_km") or []
            ]
        return {"status": "ok" if t else "no_data", **timing, **details, **extra}

    async def garmin_analyse_activity(
        activity_id: str,
        fc_seuil: float,
        allure_cible: float | None = None,
        type: str = "auto",
        pause_merge_s: float | None = None,
        vitesse_cible_kmh: float | None = None,
        ftp_w: float | None = None,
        puissance_cible_w: float | None = None,
    ) -> dict[str, Any]:
        """Analyse chiffrée d'une activité (course ou vélo) calculée côté serveur, sans
        renvoyer les séries brutes. Le sport est déduit du type Garmin de l'activité (champ
        `sport` : "course" | "velo" | ...).

        Entrée :
        - `fc_seuil` (bpm, obligatoire, jamais inventé par le serveur ; renvoyé dans
          `fc_seuil_utilisee`) : FC au seuil de la discipline. **Pour le vélo, passer la FC de
          seuil vélo**, distincte de celle de la course (plus basse en général) : avec la FC
          seuil course, les zones vélo sont surestimées.
        - `allure_cible` (course, optionnelle) : allure prévue des blocs en min/km décimales.
        - `vitesse_cible_kmh` (vélo, optionnelle) : vitesse prévue des blocs ; chaque bloc
          reçoit `ecart_cible_kmh` et `verdict` (≤ 1 km/h conforme, ≤ 2,5 dérive, au-delà
          hors cible).
        - `type` : "auto" | "fractionne" | "seuil" | "endurance". Il ne règle QUE la détection
          des blocs d'effort : "endurance" = aucun bloc ; "fractionne"/"seuil" = détection
          forcée ; "auto" = blocs seulement si la vitesse/allure est nettement bimodale et la
          FC plus haute dans les blocs. Sur une sortie régulière, "auto" et "endurance"
          donnent donc le même résultat. Ce qui a été réellement appliqué est décrit dans
          `type_applique` (`detection_blocs`, `allure_bimodale`, `effet`).
        - `pause_merge_s` (optionnel) : pour le découplage cardiaque, fusionne les segments
          séparés par une pause ≤ ce seuil (en s). Valeur explicite : appliquée telle quelle.
          Vélo sans valeur = mode « auto » : pauses ≤ 120 s fusionnées (feux, carrefours),
          puis, si la fenêtre obtenue couvre moins des 2/3 du temps en mouvement d'une sortie
          de plus de 60 min, élargissement par paliers (300 s puis 600 s, plafond). Course
          sans valeur : aucune fusion (comportement historique inchangé).

        Vélo (sans capteur de puissance ni cadence) : tout est exprimé en km/h, la distance
        des moyennes est la distance officielle Garmin. `vue_ensemble` : `vitesse_moy_kmh`
        (= distance officielle / temps chronométré Garmin, pauses exclues), `vitesse_max_kmh`
        (résumé Garmin), `distance_km` (officielle), `distance_officielle_km`,
        `distance_integree_km` (traçabilité), `duree_chrono_garmin_s`,
        `centre_rapide_kmh` / `centre_lent_kmh` / `bascule_effort_recup_kmh` ; aucun champ en
        min/km. Blocs : `vitesse_kmh`, sans allure « à plat » (la correction de pente propre à
        la course n'est pas appliquée au vélo).

        Découplage cardiaque vélo (`derive_cardiaque`) : rapport FC / vitesse (km/h), 1re vs
        2e moitié du temps en mouvement du plus long effort continu (≥ 40 min) après fusion
        des pauses, SANS correction de pente (aucune n'est inventée : sans capteur de
        puissance, le relief et le vent biaisent la mesure). Clés :
        - fenêtre : `debut_s`, `fin_s`, `duree_s`, `duree_mouvement_s`, `couverture_pct`
          (temps en mouvement de la fenêtre / temps en mouvement total, en %) ;
        - fusion : `pause_merge_s` réellement appliqué, `pause_merge_mode` ("auto" |
          "explicite"), `fusion_elargie` (true si le mode auto a dépassé 120 s : fusion jamais
          silencieuse), `pauses_fusionnees` [{`debut_s`, `duree_s`}] ;
        - `moities` : pour chaque moitié, `duree_mouvement_s`, `vitesse_moy_kmh`, `dplus_m`,
          `altitude_moy_m` ;
        - `decouplage_pct` (toujours renvoyé), `fiable`, `raisons_fiabilite` (vide si fiable)
          et `lecture` ("stable", "derive moderee", "derive marquee", "negatif marque ..." si
          fiable ; "non interprétable" sinon). Non fiable si : |découplage| > 10 % ; vitesse
          moyenne différente de plus de 15 % entre les moitiés ; profil asymétrique (D+ d'une
          moitié > 2 × l'autre ET écart ≥ 50 m, le minimum évitant les faux positifs sur
          terrain plat) ; fenêtre couvrant moins des 2/3 (66,7 %) du temps en mouvement.

        **Vélo AVEC puissance** (capteur, home trainer, sortie MyWhoosh importée : série
        `power_w`) — sur home trainer la vitesse est virtuelle, l'intensité se lit en watts :
        - entrées optionnelles `ftp_w` (FTP en W, jamais devinée : sans elle, ni % FTP, ni IF,
          ni TSS, ni zones de puissance, et `vue_ensemble.message_ftp` le dit) et
          `puissance_cible_w` (puissance prévue des blocs) ;
        - `vue_ensemble` en plus : `puissance_moy_w`, `puissance_normalisee_w` (NP, moyenne
          glissante 30 s), `vi`, `puissance_max_w`, `cadence_moy_rpm`, `travail_kj`,
          `ftp_utilisee_w`, `if`, `tss`, `puissance_moy_pct_ftp`, `fc_disponible`
          (+ `message_fc` si la FC est absente : un 0 Garmin est une absence) ;
        - `zones_puissance` (avec `ftp_w`) : % du temps en mouvement par zone, Z1 <= 55 %,
          Z2 56-75, Z3 76-90, Z4 91-105, Z5 106-120, Z6 121-150, Z7 > 150 % FTP ;
        - `meilleurs_efforts_w` : `1min`, `5min`, `10min`, `20min` (null si plus court) ;
        - blocs détectés sur la PUISSANCE lissée (± 15 s), pas sur la vitesse
          (`type_applique.base_detection` = "puissance") ; chaque bloc ajoute
          `puissance_moy_w`, `puissance_max_w`, `pct_ftp`, `cadence_moy_rpm` et, avec
          `puissance_cible_w`, `ecart_cible_w`, `ecart_cible_pct`, `verdict_puissance`
          (<= 5 % conforme, <= 10 % derive, au-delà hors cible) ;
        - `derive_cardiaque` = découplage **Pw:FC** (puissance / FC, 1re vs 2e moitié du plus
          long effort continu >= 40 min), mêmes champs et même fusion des pauses que ci-dessus ;
          `moities` donne `puissance_moy_w`, `fc_moy`, `rapport_w_par_bpm`. Non fiable si
          |découplage| > 10 %, puissance moyenne différente de plus de 15 % entre les moitiés,
          ou couverture < 2/3 (pas de règle de dénivelé : le relief n'affecte pas la mesure en
          watts). Null avec `derive_cardiaque_raison` (FC absente, effort < 40 min…) ;
        - `puissance_disponible` : true. Sans puissance : sortie vélo historique inchangée.

        Course : sortie historique inchangée, plus `distance_officielle_km` dans
        `vue_ensemble` quand le résumé Garmin est disponible.

        Sortie (JSON compact, quelques centaines de tokens, jamais de séries brutes) :
        - `elapsed_s` (temps écoulé, pauses comprises), `moving_s` (temps en mouvement),
          `pauses` [{`start_s`, `end_s`, `duration_s`}] ;
        - `vue_ensemble` : distance et allure moyenne calculées sur le temps en mouvement
          (`pace_min_per_km` + `pace_mmss`), FC, bascule effort/récup ;
        - `zones_fc` (% du temps par zone Friel) ;
        - `blocs` (début, durée, distance, allure brute et corrigée de la pente, FC, D+, écart
          à la cible) ;
        - `recuperations` entre blocs : FC fin de bloc, FC à +60 s,
          `variation_fc_60s_bpm` (signée : négative = redescente) et `variation_fc_60s`
          formatée ("−12 bpm", "+3 bpm"), `baisse_60s_bpm` historique (positive = baisse) ;
        - `derive_cardiaque` (découplage FC/allure sur l'effort continu le plus long s'il
          dépasse 40 min, sinon null).
        Allures en minutes décimales doublées d'un champ "M:SS" (`*_mmss`, `pace_mmss`).

        `status` : "ok", "no_data" (série sans allure, ex. natation en piscine -> utiliser
        garmin_get_swim_splits) ou erreur (`error: true`, `error_type`, `message`).
        """
        if type not in ANALYSIS_TYPES:
            return _error(f"type invalide : {type} (attendu : {', '.join(ANALYSIS_TYPES)})")
        if not fc_seuil or fc_seuil <= 0:
            return _error(f"fc_seuil invalide : {fc_seuil}")
        if pause_merge_s is not None and pause_merge_s < 0:
            return _error(f"pause_merge_s invalide : {pause_merge_s}")
        if vitesse_cible_kmh is not None and vitesse_cible_kmh <= 0:
            return _error(f"vitesse_cible_kmh invalide : {vitesse_cible_kmh}")
        if ftp_w is not None and not 50 <= ftp_w <= 600:
            return _error(f"ftp_w invalide : {ftp_w} (attendu entre 50 et 600 W)")
        if puissance_cible_w is not None and not 20 <= puissance_cible_w <= 2000:
            return _error(f"puissance_cible_w invalide : {puissance_cible_w}")
        try:
            details = _activity_details(activity_id)
        except Exception as exc:
            return _garmin_error(exc)
        summary = _activity_summary(activity_id)
        result = analyse(
            details,
            fc_seuil,
            allure_cible,
            type,
            sport=(summary or {}).get("sport"),
            summary=summary,
            pause_merge_s=pause_merge_s,
            vitesse_cible_kmh=vitesse_cible_kmh,
            ftp_w=ftp_w,
            puissance_cible_w=puissance_cible_w,
        )
        return {"activity_id": str(activity_id), **result}

    async def garmin_get_swim_splits(activity_id: str) -> dict[str, Any]:
        """Longueurs d'une séance de nage en piscine, regroupées en blocs.

        `splits` : une entrée par longueur — `length_idx`, `start_s` (depuis la 1re
        longueur), `duration_s`, `distance_m`, `avg_hr`, `swolf`, `stroke`,
        `pace_min_per_100m` + `pace_min_sec_per_100m` ("M:SS"), `block` (n° de bloc),
        `suspect` (true si la durée s'écarte de plus de -20 % / +40 % de la médiane de
        référence : virage mal détecté probable — la longueur est conservée),
        `suspect_reason` ("too_fast" | "too_slow" | null), `ecart_reference_pct`.

        `blocks` : longueurs consécutives séparées par un repos de plus de 10 s — numéros
        de première/dernière longueur, `nb_longueurs`, `distance_m`, `duree_nage_s`,
        `allure_min_100m` + `allure_mmss` (alias `pace_min_per_100m` + `pace_mmss`), `fc_moy`,
        `swolf_moy`, `nages`, `nb_suspectes`, `repos_avant_s`, `repos_apres_s`, `role`
        ("echauffement" = 1er bloc, "retour_au_calme" = dernier, "serie" entre les deux ;
        tout est "serie" s'il y a moins de 3 blocs).

        Noms normalisés partagés avec `garmin_analyse_swim` : `swim_time_s` (temps nagé hors
        repos), `rest_after_s`, `first_half_pace_mmss` / `second_half_pace_mmss` (null sous 4
        longueurs).

        `totaux` : `temps_nage_s` (hors repos), `temps_repos_s`, `temps_total_s`,
        `distance_m`.

        Pour analyser une séance (allures par bloc, dérive, CSS, longueurs aberrantes),
        utiliser `garmin_analyse_swim` plutôt que de lire ces longueurs à la main.

        `status` : "ok" | "no_data" (aucune longueur : eau libre, activité non nage) |
        erreur. Cache sans expiration (longueurs brutes ; blocs recalculés à chaque appel).
        """
        key = str(activity_id)

        def fetch() -> dict[str, Any]:
            splits = client.get_swim_splits(activity_id)
            return {"status": "ok" if splits else "no_data", "splits": splits}

        result = _fetch_cached("swim_splits", key, fetch, ignore_freshness=True)
        if result.get("error"):
            return result
        return {**result, **annotate_swim(result.get("splits") or [])}

    def _swim_error(base: dict[str, Any]) -> dict[str, Any]:
        """Erreur au format de garmin_analyse_swim : `error` = {type, message} (outil créé
        avec ce format ; les outils historiques gardent `error: true`)."""
        return {
            **base,
            "status": "error",
            "error": {"type": base["error_type"], "message": base["message"]},
        }

    async def garmin_analyse_swim(
        activity_id: str,
        css_blocks: list[int] | None = None,
        target_css_min_per_100m: float | None = None,
    ) -> dict[str, Any]:
        """Analyse chiffrée d'une séance de natation en piscine, calculée par le serveur. À
        utiliser pour toute analyse de natation, en remplacement de la lecture manuelle des
        splits (`garmin_get_swim_splits`). Renvoie uniquement des agrégats, jamais la liste
        des longueurs.

        Entrée : `activity_id` ; `css_blocks` (optionnel) = [n° du bloc long, n° du bloc
        court] pour imposer les deux chronos du test de vitesse critique ;
        `target_css_min_per_100m` (optionnel) = CSS visée en minutes décimales /100 m
        (1.6667 = 1:40).

        Règles : toutes les allures sont calculées sur le temps nagé (somme des longueurs),
        jamais sur le temps écoulé. La FC (capteur optique peu fiable dans l'eau) est
        renvoyée à titre informatif et n'entre dans aucun calcul.

        Sortie :
        - `overview` : `distance_m`, `nb_longueurs`, `swim_time_s` (temps nagé), `elapsed_s`
          (de la première longueur au dernier mur), `rest_s` (= elapsed − swim),
          `pace_min_per_100m` + `pace_mmss` (sur le temps nagé), `nb_blocks` ;
        - `blocks[]` (séries délimitées par un repos > 10 s) : `n`, `first_length`,
          `last_length`, `nb_lengths`, `distance_m`, `swim_time_s` (+ `swim_time_mmss`),
          `pace_min_per_100m` + `pace_mmss`, `first_half_pace_mmss`, `second_half_pace_mmss`,
          `drift_pct` ((2e moitié − 1re) / 1re × 100, null sous 4 longueurs), `hr_avg`,
          `hr_max`, `swolf_avg`, `rest_after_s` (null pour le dernier bloc), `suspect_count` ;
        - `suspect_lengths[]` : longueurs dont la durée s'écarte de la médiane de leur bloc de
          plus de max(3 × 1,4826 × MAD, 30 % de la médiane) — `length_idx`, `duration_s`,
          `block_median_s`, `reason` ("too_fast" | "too_slow") ; blocs de moins de 4 longueurs
          non testés ;
        - `css` : null (avec la raison dans `css_null_reason`) sauf si deux chronos sont
          identifiés — par défaut le premier bloc de 400 m puis le premier bloc de 200 m qui le
          suit. Contient `t_long_s`, `t_short_s` (+ "M:SS"), `css_s_per_100m`, `css_mmss`
          (= (t_long − t_court) / (d_long − d_court) × 100), `sensitivity_short_minus_5s_mmss`
          (CSS si le court avait été nagé 5 s plus vite), si une cible est donnée
          `gap_s_per_100m` et `gap_s_over_1900m`, et `control` : `short_vs_first_half_s`
          (chrono court − même distance au début du chrono long) et `short_not_faster` (vrai si
          l'écart est supérieur à −3 s : le court n'a pas été nagé plus vite, CSS probablement
          optimiste).

        `status` : "ok" | "no_data" (aucune longueur : eau libre, activité non nage) | "error"
        avec `error` = {`type` ("auth" | "network" | "rate_limit" | "unknown" |
        "invalid_input"), `message`}.
        """
        if css_blocks is not None and (
            not isinstance(css_blocks, list) or len(css_blocks) != 2 or not all(isinstance(n, int) for n in css_blocks)
        ):
            return _swim_error(_error(f"css_blocks invalide : {css_blocks} (attendu [n° bloc long, n° bloc court])"))
        if target_css_min_per_100m is not None and target_css_min_per_100m <= 0:
            return _swim_error(_error(f"target_css_min_per_100m invalide : {target_css_min_per_100m}"))

        def fetch() -> dict[str, Any]:
            splits = client.get_swim_splits(activity_id)
            return {"status": "ok" if splits else "no_data", "splits": splits}

        result = _fetch_cached("swim_splits", str(activity_id), fetch, ignore_freshness=True)
        if result.get("error"):
            return _swim_error(result)
        analysis = analyse_swim(result.get("splits") or [], css_blocks, target_css_min_per_100m)
        # Numéros de blocs imposés hors de la séance : erreur d'appel, pas une simple CSS absente.
        if (analysis.get("css_null_reason") or "").startswith("css_blocks invalide"):
            return _swim_error(_error(analysis["css_null_reason"]))
        return {"activity_id": str(activity_id), **analysis}

    async def garmin_push_workout(
        date: str, name: str, structure: dict[str, Any], dry_run: bool = True
    ) -> dict[str, Any]:
        """Construit et programme une séance structurée (course, vélo ou natation) sur la montre Garmin.

        `structure` (clés reconnues au niveau racine : `discipline`, `warmup`, `blocks`,
        `cooldown` — toute autre clé, ex. `intervals`/`repeats`/`repeat`/`steps`/`main`,
        renvoie une erreur explicite plutôt que d'être silencieusement ignorée) :

            {
              "discipline": "course" | "velo",
              "warmup":   {"duration_sec": <float>, "target": <target|absent>},   # optionnel
              "blocks": [                                                          # optionnel
                {
                  "repeat": <int, defaut 1>,
                  "steps": [
                    {
                      "type": "interval" | "recovery",
                      "duration_sec": <float>,   # exactement l'un des deux :
                      "distance_m": <float>,     # duration_sec OU distance_m, pas les deux
                      "target": <target|absent>,
                    },
                    ...
                  ],
                },
                ...
              ],
              "cooldown": {"duration_sec": <float>, "target": <target|absent>},   # optionnel
            }

        `target` (optionnel, sur warmup/cooldown/n'importe quel step de bloc) :
            {"type": "pace_min_per_km" | "power_watts" | "hr_bpm", "low": <float>, "high": <float>}

        Exemple — fractionné course 8x400m à 3:55-4:00/km, récup 200m trot, warmup 15min,
        cooldown 10min :

            {
              "discipline": "course",
              "warmup": {"duration_sec": 900},
              "blocks": [
                {
                  "repeat": 8,
                  "steps": [
                    {"type": "interval", "distance_m": 400,
                     "target": {"type": "pace_min_per_km", "low": 3.917, "high": 4.0}},
                    {"type": "recovery", "distance_m": 200}
                  ]
                }
              ],
              "cooldown": {"duration_sec": 600}
            }

        `warmup`/`cooldown` sont toujours bornés en temps (`duration_sec` obligatoire). Les
        steps `interval`/`recovery` à l'intérieur d'un bloc peuvent être bornés en temps OU en
        distance.

        NATATION (`"discipline": "nage"`, piscine) — schéma propre :

            {
              "discipline": "nage",
              "pool_length_m": 25,                  # optionnel, défaut 25 (50 en grand bassin)
              "warmup":   <step nage>,              # optionnel, sans "type"
              "blocks": [                           # optionnel
                {"repeat": <int, défaut 1>, "skip_last_rest": <bool, défaut false>,
                 "steps": [<step nage>, ...]},
              ],
              "cooldown": <step nage>,              # optionnel, sans "type"
            }

        `<step nage>` :
            {
              "type": "interval" | "recovery" | "rest",   # défaut "interval" dans un bloc
              "distance_m": <float>,     # multiple de pool_length_m — exactement l'un des deux
              "duration_sec": <float>,   # (sauf "rest")
              "stroke": "free" | "backstroke" | "breaststroke" | "fly" | "individual_medley" |
                        "mixed" | "drill" | "any_stroke",            # défaut "free"
              "equipment": "pull_buoy" | "paddles" | "fins" | "kickboard" | "snorkel",
              "drill": "kick" | "pull" | "drill",        # jambes / bras / éducatif
              "intensity": "recovery" | "very_easy" | "easy" | "moderate" | "hard" |
                           "very_hard" | "all_out" | "fast" | "ascend" | "descend",
              "target": {"type": "pace_min_per_100m" | "hr_bpm", "low": <float>, "high": <float>},
              "description": "<texte affiché sur la montre, ex. consigne d'éducatif>",
            }
        Un step `"rest"` n'accepte que `duration_sec` (repos fixe, en secondes) et
        `description` ; sans `duration_sec`, repos libre jusqu'à l'appui sur Lap.
        Allure en min/100m décimales (1:45/100m -> 1.75).

        Exemple — 300 échauffement, 4x50 éducatifs r15", 8x100 à 1:50-1:55 r20", 200 retour
        au calme pull-buoy :

            {
              "discipline": "nage",
              "pool_length_m": 25,
              "warmup": {"distance_m": 300, "intensity": "easy"},
              "blocks": [
                {"repeat": 4, "steps": [
                  {"distance_m": 50, "drill": "drill", "description": "Rattrapé"},
                  {"type": "rest", "duration_sec": 15}]},
                {"repeat": 8, "skip_last_rest": true, "steps": [
                  {"distance_m": 100,
                   "target": {"type": "pace_min_per_100m", "low": 1.833, "high": 1.917}},
                  {"type": "rest", "duration_sec": 20}]}
              ],
              "cooldown": {"distance_m": 200, "stroke": "any_stroke", "equipment": "pull_buoy",
                           "intensity": "easy"}
            }

        `dry_run=True` (défaut) : construit le payload sans appel d'écriture réel, à inspecter
        avant tout envoi réel avec `dry_run=False`.
        """
        try:
            payload = build_workout(structure)
        except (KeyError, ValueError) as exc:
            return _error(f"Structure de séance invalide : {exc}")
        payload["workoutName"] = name

        if dry_run:
            return {"status": "dry_run", "payload": payload}

        try:
            target_date = _parse_date(date)
        except ValueError:
            return _error(f"Date invalide : {date}")

        try:
            existing = client.get_scheduled_workouts(target_date.year, target_date.month)
        except Exception as exc:
            return _garmin_error(exc)

        duplicate = _find_duplicate_scheduled_workout(existing, name=name, date_str=date)
        if duplicate is not None:
            return {"status": "already_scheduled", **duplicate}

        try:
            upload_result = client.upload_workout(payload)
        except Exception as exc:
            return _garmin_error(exc)

        workout_id = _extract_workout_id(upload_result)
        if workout_id is None:
            return {
                "error": True,
                "status": "error",
                "message": f"Réponse d'upload inattendue, impossible d'y trouver un workout_id : {upload_result}",
            }

        last_exc: Exception | None = None
        for _attempt in range(3):
            try:
                client.schedule_workout(workout_id, date)
                return {"status": "ok", "workout_id": workout_id, "scheduled_date": date}
            except Exception as exc:
                last_exc = exc

        return {
            "error": True,
            "status": "error",
            "message": (
                f"Séance créée (workout_id={workout_id}) mais échec de la programmation "
                f"après 3 tentatives : {last_exc}"
            ),
            "workout_id": workout_id,
        }

    async def garmin_list_workouts(start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
        """Liste les séances structurées actuellement programmées sur le calendrier Garmin
        (celles créées via `garmin_push_workout`) — pas la bibliothèque d'exercices Garmin en
        général.

        Chaque entrée : `workout_id` (utilisable tel quel avec `garmin_delete_workout`),
        `name`, `date` (YYYY-MM-DD), `discipline` (`course`/`velo`/`nage`/clé Garmin brute si
        inconnue).

        Précision Garmin "workout" vs "scheduled workout" : un `workout` est le
        template/définition de la séance (identifié par `workoutId`) ; un `scheduled workout`
        est son occurrence sur le calendrier à une date donnée (identifiée par un `id` de
        calendrier différent). `garmin_delete_workout` supprime le *template* — ce qui retire
        aussi son occurrence programmée. `workout_id` ci-dessous est bien le `workoutId` du
        template, pas l'`id` de l'occurrence de calendrier.

        `start_date`/`end_date` (YYYY-MM-DD, optionnels) filtrent sur la date programmée. Sans
        filtre : fenêtre par défaut de J-30 à J+60 (l'API Garmin n'expose le calendrier que
        mois par mois — un historique complet illimité n'est pas interrogeable en un seul
        appel).
        """
        try:
            start = _parse_date(start_date) if start_date else today_paris() - timedelta(days=30)
            end = _parse_date(end_date) if end_date else today_paris() + timedelta(days=60)
        except ValueError:
            return _error(f"Date invalide : {start_date or end_date}")

        if start > end:
            return _error(f"start_date ({start}) postérieure à end_date ({end})")

        workouts: dict[int, dict[str, Any]] = {}
        for year, month in _month_range(start, end):
            try:
                raw = client.get_scheduled_workouts(year, month)
            except Exception as exc:
                return _garmin_error(exc)
            for entry in _iter_pushed_workout_entries(raw):
                entry_date_str = entry.get("date") or entry.get("calendarDate")
                try:
                    entry_date = date.fromisoformat(entry_date_str) if entry_date_str else None
                except ValueError:
                    entry_date = None
                if entry_date is None or not (start <= entry_date <= end):
                    continue
                summary = _scheduled_workout_summary(entry)
                if summary["workout_id"] is not None:
                    workouts[summary["workout_id"]] = summary

        return {"status": "ok", "workouts": sorted(workouts.values(), key=lambda w: w["date"] or "")}

    async def garmin_delete_workout(workout_id: int) -> dict[str, Any]:
        """Supprime une séance structurée (le template Garmin, ce qui retire aussi son
        occurrence programmée). `workout_id` : champ `workout_id` de `garmin_list_workouts`
        ou de `garmin_push_workout`. Sortie : `status` "ok" + `workout_id`, ou erreur."""
        try:
            client.delete_workout(workout_id)
        except Exception as exc:
            return _garmin_error(exc)
        return {"status": "ok", "workout_id": workout_id}

    return {
        "garmin_sync": garmin_sync,
        "garmin_get_training_status": garmin_get_training_status,
        "garmin_get_body_battery": garmin_get_body_battery,
        "garmin_get_vo2max": garmin_get_vo2max,
        "garmin_get_resting_hr": garmin_get_resting_hr,
        "garmin_get_sleep": garmin_get_sleep,
        "garmin_get_hrv": garmin_get_hrv,
        "garmin_get_training_readiness": garmin_get_training_readiness,
        "garmin_get_health_status": garmin_get_health_status,
        "garmin_get_stress": garmin_get_stress,
        "garmin_get_respiration": garmin_get_respiration,
        "garmin_get_skin_temperature": garmin_get_skin_temperature,
        "garmin_get_recovery_trends": garmin_get_recovery_trends,
        "garmin_get_recent_activities": garmin_get_recent_activities,
        "garmin_get_training_load": garmin_get_training_load,
        "garmin_get_training_load_balance": garmin_get_training_load_balance,
        "garmin_get_lactate_threshold": garmin_get_lactate_threshold,
        "garmin_get_intensity_minutes": garmin_get_intensity_minutes,
        "garmin_get_activity_weather": garmin_get_activity_weather,
        "garmin_get_activity_feedback": garmin_get_activity_feedback,
        "garmin_get_activity_details": garmin_get_activity_details,
        "garmin_analyse_activity": garmin_analyse_activity,
        "garmin_get_swim_splits": garmin_get_swim_splits,
        "garmin_analyse_swim": garmin_analyse_swim,
        "garmin_push_workout": garmin_push_workout,
        "garmin_list_workouts": garmin_list_workouts,
        "garmin_delete_workout": garmin_delete_workout,
        "garmin_health_check": garmin_health_check,
        "garmin_get_daily_snapshot": garmin_get_daily_snapshot,
    }
