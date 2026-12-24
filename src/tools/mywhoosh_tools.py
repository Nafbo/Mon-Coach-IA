"""Tool MCP `mywhoosh_sync` : importe les sorties MyWhoosh dans Garmin Connect.

MyWhoosh n'a pas de synchro Garmin officielle. Pour chaque sortie : téléchargement du FIT,
contrôle de chevauchement avec les activités Garmin existantes, réécriture de l'appareil en
Edge 840 (pour que Garmin la compte dans la charge d'entraînement), puis import.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.fit_device import FitFormatError, _parse, best_mean_power, heart_rate_series, power_series, inject_heart_rate, rewrite_as_edge_840, summarize
from src.garmin_client import ACTIVITY_TYPE_MAP, GarminClient, classify_error
from src.models import PARIS_TZ
from src.mywhoosh_client import MyWhooshClient, MyWhooshError
from src.mywhoosh_workout import SPORT_BIKE, WorkoutError, build_workout
from src.mywhoosh_workout import summarize as summarize_workout
from src.tools.garmin_tools import _error, _garmin_error

logger = logging.getLogger(__name__)

# Marge autour de la sortie MyWhoosh : une activité Garmin qui la chevauche (à cette marge
# près) est considérée comme la même séance — typiquement « Vélo d'intérieur » lancé sur la
# montre en parallèle. On ne se fie pas au nom, qui diffère toujours.
_OVERLAP_MARGIN = timedelta(minutes=5)
_MAX_COUNT = 10
# Sorties MyWhoosh téléchargées au plus pour trouver celle qui chevauche l'activité montre.
_MERGE_SCAN = 5
# Sorties MyWhoosh lues pour savoir quelles séances perso ont été roulées (≈ 2 mois).
_RIDDEN_SCAN = 50
# Ramp Test : FTP = 75 % de la meilleure minute (protocole standard, repris par MyWhoosh).
_RAMP_TEST = "ramp test"
# Auteur écrit dans les séances créées par mywhoosh_push_workout (src/mywhoosh_workout.py) :
# seules celles-ci peuvent être supprimées automatiquement pour libérer un slot.
COACH_AUTHOR = "Mon Coach'IA"


_RIDE_PREFIX = "mywhoosh - "


def _name_key(name: str | None) -> str:
    """Clé de comparaison entre le nom d'une séance et le titre de la sortie roulée : MyWhoosh
    titre la sortie « MyWhoosh - <nom> » en SUPPRIMANT les caractères non ASCII
    (« 02/12 - Vélo HT Z2 60min » → « MyWhoosh - 02/12 - Vlo HT Z2 60min », constaté le
    13/12/2026). On retire donc les non-ASCII des deux côtés, la casse et les espaces."""
    text = "".join(ch for ch in (name or "") if ord(ch) < 128).lower()
    if text.startswith(_RIDE_PREFIX):
        text = text[len(_RIDE_PREFIX):]
    return " ".join(text.split())


def _completed(workout: dict[str, Any], ridden: set[str]) -> bool:
    """Séance déjà roulée : une sortie MyWhoosh porte son nom. `CompletedCount` est aussi
    accepté, mais il reste à 0 même après réalisation (constaté le 13/12/2026)."""
    count = workout.get("CompletedCount")
    if isinstance(count, (int, float)) and count > 0:
        return True
    key = _name_key(workout.get("Name"))
    return bool(key) and key in ridden
_RAMP_FTP_RATIO = 0.75
# Garmin met quelques secondes à traiter un import avant de le lister.
_ID_LOOKUP_ATTEMPTS = 4
_ID_LOOKUP_DELAY_S = 3


def _garmin_interval(act: dict[str, Any]) -> tuple[datetime, datetime] | None:
    start_raw = act.get("startTimeGMT")
    duration = act.get("duration") or act.get("elapsedDuration")
    if not isinstance(start_raw, str) or not isinstance(duration, (int, float)):
        return None
    try:
        start = datetime.fromisoformat(start_raw.replace(" ", "T")).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return start, start + timedelta(seconds=duration)


def find_overlapping(
    activities: list[dict[str, Any]], start: datetime, end: datetime, *, exclude_id: int | None = None
) -> dict[str, Any] | None:
    for act in activities:
        if exclude_id is not None and act.get("activityId") == exclude_id:
            continue
        interval = _garmin_interval(act)
        if interval is None:
            continue
        a_start, a_end = interval
        if a_start <= end + _OVERLAP_MARGIN and start - _OVERLAP_MARGIN <= a_end:
            type_key = (act.get("activityType") or {}).get("typeKey") or "unknown"
            return {
                "activity_id": act.get("activityId"),
                "nom": act.get("activityName"),
                "type": ACTIVITY_TYPE_MAP.get(type_key, type_key),
                "debut": a_start.astimezone(PARIS_TZ).isoformat(timespec="minutes"),
            }
    return None


def _imported_activity_id(response: Any) -> int | None:
    result = response.get("detailedImportResult") if isinstance(response, dict) else None
    successes = result.get("successes") if isinstance(result, dict) else None
    if isinstance(successes, list) and successes and isinstance(successes[0], dict):
        value = successes[0].get("internalId")
        return value if isinstance(value, int) else None
    return None


def _ride_label(ride: dict[str, Any]) -> str | None:
    for key in ("name", "title", "routeName", "worldName"):
        if isinstance(ride.get(key), str) and ride[key].strip():
            return ride[key].strip()
    return None


def build_mywhoosh_tools(
    garmin: GarminClient, mywhoosh: MyWhooshClient | None
) -> dict[str, Callable[..., Any]]:
    def _sync_one(ride: dict[str, Any], *, dry_run: bool, force: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"nom": _ride_label(ride)}
        try:
            fit = mywhoosh.download_fit(ride)  # type: ignore[union-attr]
            summary = summarize(fit)
        except MyWhooshError as exc:
            return {**out, "statut": "erreur", "message": str(exc)}
        except FitFormatError as exc:
            return {**out, "statut": "erreur", "message": f"FIT MyWhoosh illisible : {exc}"}
        if summary.start_utc is None:
            return {**out, "statut": "erreur", "message": "heure de départ absente du FIT"}

        start = summary.start_utc
        end = start + timedelta(seconds=summary.elapsed_s or 0)
        out["debut"] = start.astimezone(PARIS_TZ).isoformat(timespec="minutes")
        out["duree_minutes"] = round(summary.elapsed_s / 60) if summary.elapsed_s else None

        try:
            day = start.astimezone(PARIS_TZ).date()
            existing = garmin.get_activities_by_date(day - timedelta(days=1), day + timedelta(days=1))
        except Exception as exc:
            return {**out, "statut": "erreur", "message": _garmin_error(exc)["message"]}
        overlap = find_overlapping(existing, start, end)
        if overlap and not force:
            return {**out, "statut": "deja_present", "activite_garmin": overlap}
        if dry_run:
            return {**out, "statut": "a_importer", "chevauche": overlap}

        return {**out, **_upload(fit, start, end)}

    def _upload(
        fit: bytes, start: datetime, end: datetime, *, exclude_id: int | None = None
    ) -> dict[str, Any]:
        """Réécrit en Edge 840, importe, puis renvoie {statut, activity_id | message}."""
        try:
            patched = rewrite_as_edge_840(fit)
        except FitFormatError as exc:
            return {"statut": "erreur", "message": f"réécriture du FIT impossible : {exc}"}

        fd, path = tempfile.mkstemp(prefix="mywhoosh_", suffix=".fit")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(patched)
            response = garmin.upload_activity_file(path)
        except Exception as exc:
            if "409" in str(exc):
                return {"statut": "deja_present", "message": "Garmin a déjà ce fichier (409)"}
            return {"statut": "erreur", "message": _garmin_error(exc)["message"]}
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        activity_id = _imported_activity_id(response)
        if activity_id is None:
            # Garmin traite souvent l'import en différé et ne renvoie pas encore l'id :
            # on le retrouve par chevauchement horaire, comme pour la détection de doublons.
            day = start.astimezone(PARIS_TZ).date()
            for attempt in range(_ID_LOOKUP_ATTEMPTS):
                if attempt:
                    time.sleep(_ID_LOOKUP_DELAY_S)
                try:
                    found = find_overlapping(
                        garmin.get_activities_by_date(day - timedelta(days=1), day + timedelta(days=1)),
                        start,
                        end,
                        exclude_id=exclude_id,
                    )
                except Exception:
                    break
                if found:
                    activity_id = found["activity_id"]
                    break
        return {"statut": "importe", "activity_id": activity_id}

    async def mywhoosh_sync(count: int = 1, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """Importe dans Garmin Connect les `count` dernières sorties MyWhoosh (1 à 10, la
        plus récente d'abord), présentées comme enregistrées par un Edge 840 pour compter
        dans la charge d'entraînement. Une sortie déjà couverte par une activité Garmin qui
        la chevauche dans le temps (ex. « Vélo d'intérieur » lancé sur la montre en même
        temps) est sautée (`deja_present`), sauf `force=true`. `dry_run=true` : ne fait que
        lister ce qui serait importé. Statut par sortie : "importe" (+ `activity_id`
        Garmin, à passer à garmin_analyse_activity), "deja_present", "a_importer" (dry_run)
        ou "erreur" (+ `message`)."""
        if mywhoosh is None:
            return _error(
                "MyWhoosh non configuré : renseigner MYWHOOSH_EMAIL et MYWHOOSH_PASSWORD dans le .env",
                "auth",
            )
        if not 1 <= count <= _MAX_COUNT:
            return _error(f"count doit être entre 1 et {_MAX_COUNT}")
        try:
            rides = mywhoosh.list_activities(limit=count)
        except MyWhooshError as exc:
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        if not rides:
            return {"status": "no_data", "sorties": []}
        results = [_sync_one(r, dry_run=dry_run, force=force) for r in rides[:count]]
        failed = all(r["statut"] == "erreur" for r in results)
        return {"status": "error" if failed else "ok", "dry_run": dry_run, "sorties": results}

    def _read_feedback(activity_id: int) -> dict[str, Any]:
        try:
            fb = garmin.get_activity_feedback(activity_id)
        except Exception as exc:
            return {"status": "error", "error_type": classify_error(exc), "message": _garmin_error(exc)["message"]}
        return {k: fb.get(k) for k in ("status", "sensations", "sensations_brut", "effort_percu_sur_10", "effort_percu_libelle")}

    def _copy_feedback(feedback: dict[str, Any], new_id: int | None) -> dict[str, Any]:
        if feedback.get("status") != "ok":
            return {"statut": "rien_a_copier"}
        if new_id is None:
            return {"statut": "activite_introuvable"}
        feel = feedback.get("sensations_brut")
        effort = feedback.get("effort_percu_sur_10")
        try:
            garmin.set_activity_feedback(new_id, feel=feel, rpe=effort * 10 if effort else None)
            check = garmin.get_activity_feedback(new_id)
        except Exception as exc:
            return {"statut": "echec", "message": _garmin_error(exc)["message"]}
        same = check.get("sensations_brut") == feel and check.get("effort_percu_sur_10") == effort
        return {"statut": "copie" if same else "non_persiste"}

    async def mywhoosh_merge_hr(garmin_activity_id: int, delete_original: bool = False) -> dict[str, Any]:
        """Fusionne une séance enregistrée en double : la FC de l'activité montre
        `garmin_activity_id` (ex. « Vélo d'intérieur ») est injectée dans le FIT de la sortie
        MyWhoosh qui la chevauche (puissance, cadence, distance), puis le tout est importé
        comme une seule activité Edge 840 — Garmin calcule alors charge et effet
        d'entraînement avec puissance ET FC. `delete_original=true` supprime ensuite
        DÉFINITIVEMENT l'activité montre (sinon la séance compte deux fois dans la charge) :
        ne le passer qu'après accord explicite de l'utilisateur. Sortie : `activity_id` de
        la nouvelle activité, `records_avec_fc` / `records_total`, `original_supprime`,
        `ressenti_original` (sensations et effort perçu de l'activité montre, lus avant toute
        suppression : `status` "ok" | "no_data" | "error") et `copie_ressenti` : "copie"
        (recopié et relu sur la nouvelle activité), "non_persiste" (Garmin a accepté l'écriture
        mais ne l'a pas gardée), "echec" (+ `message`), "rien_a_copier" ou
        "activite_introuvable" (id de la nouvelle activité inconnu)."""
        if mywhoosh is None:
            return _error(
                "MyWhoosh non configuré : renseigner MYWHOOSH_EMAIL et MYWHOOSH_PASSWORD dans le .env",
                "auth",
            )
        try:
            watch_fit = garmin.download_activity_fit(garmin_activity_id)
        except Exception as exc:
            return _garmin_error(exc)
        try:
            hr = heart_rate_series(watch_fit)
            watch = summarize(watch_fit)
        except FitFormatError as exc:
            return _error(f"FIT de la montre illisible : {exc}", "unknown")
        if not hr or watch.start_utc is None:
            return _error("l'activité Garmin ne contient pas de fréquence cardiaque exploitable")
        w_start = watch.start_utc
        w_end = w_start + timedelta(seconds=watch.elapsed_s or 0)

        try:
            rides = mywhoosh.list_activities(limit=_MAX_COUNT)
        except MyWhooshError as exc:
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        match = None
        for ride in rides[:_MERGE_SCAN]:
            try:
                fit = mywhoosh.download_fit(ride)
                summary = summarize(fit)
            except (MyWhooshError, FitFormatError):
                continue
            if summary.start_utc is None:
                continue
            r_end = summary.start_utc + timedelta(seconds=summary.elapsed_s or 0)
            if summary.start_utc <= w_end + _OVERLAP_MARGIN and w_start - _OVERLAP_MARGIN <= r_end:
                match = (ride, fit, summary.start_utc, r_end)
                break
        if match is None:
            return _error("aucune sortie MyWhoosh récente ne chevauche cette activité", "invalid_input")
        ride, fit, r_start, r_end = match

        try:
            merged, filled = inject_heart_rate(fit, hr)
        except FitFormatError as exc:
            return _error(f"fusion impossible : {exc}", "unknown")
        total = sum(1 for m in _parse(merged)[2] if m.global_num == 20)
        result: dict[str, Any] = {
            "nom": _ride_label(ride),
            "debut": r_start.astimezone(PARIS_TZ).isoformat(timespec="minutes"),
            "records_avec_fc": filled,
            "records_total": total,
            **_upload(merged, r_start, r_end, exclude_id=garmin_activity_id),
            "original_supprime": False,
        }
        # Ressenti saisi sur la montre : lu AVANT toute suppression (il disparaîtrait avec
        # l'activité montre), renvoyé, puis recopié sur l'activité fusionnée si possible.
        result["ressenti_original"] = _read_feedback(garmin_activity_id)
        if result["statut"] != "importe":
            return {"status": "error", **result}
        result["copie_ressenti"] = _copy_feedback(result["ressenti_original"], result.get("activity_id"))
        if delete_original:
            try:
                garmin.delete_activity(garmin_activity_id)
                result["original_supprime"] = True
            except Exception as exc:
                result["message"] = f"activité fusionnée importée, mais suppression de l'originale échouée : {_garmin_error(exc)['message']}"
        return {"status": "ok", **result}

    async def mywhoosh_push_workout(
        name: str,
        blocks: list[dict[str, Any]],
        description: str | None = None,
        ftp_w: int | None = None,
        dry_run: bool = True,
        liberer_credit: bool = False,
    ) -> dict[str, Any]:
        """Crée une séance vélo home trainer dans le dossier « MyWorkout » de MyWhoosh
        (même appel que le bouton d'export du Workout Builder). Intensités en % de FTP : la
        séance suit la FTP réglée dans MyWhoosh. `blocks`, dans l'ordre :
        {"type": "warmup"|"cooldown"|"ramp", "duration_s", "start_pct", "end_pct"} ;
        {"type": "steady", "duration_s", "power_pct"} ;
        {"type": "intervals", "repeat", "on_s", "on_pct", "off_s", "off_pct"} ;
        {"type": "free", "duration_s"}. Optionnels : `cadence` (rpm), `off_cadence`
        (récup des intervalles), `message` (affiché au début du bloc) ou `messages`
        [{"at_s", "text"}]. `ftp_w` (facultatif) sert seulement à estimer les kcal.
        `dry_run=true` par défaut : renvoie le déroulé construit sans rien envoyer ; passer
        `dry_run=false` pour créer réellement la séance. Une séance du même nom déjà dans
        « MyWorkout » n'est pas recréée (`already_present`).

        **Crédits** : chaque séance perso occupe un « credit slot » du compte MyWhoosh
        (Workout Builder) ; sans slot libre, MyWhoosh refuse (« You don't have enough
        credit! ») et l'outil renvoie `error_type` "no_credit" avec la cause, les séances qui
        occupent les slots (`seances_existantes`, la plus ancienne d'abord) et les solutions.
        Supprimer une séance rend son slot. `liberer_credit=true` : s'il n'y a plus de slot,
        supprime d'abord la plus ancienne séance créée par ce serveur (auteur « Mon Coach'IA »,
        jamais une séance créée à la main ni une séance utilisée par un plan d'entraînement),
        puis crée la nouvelle (`seance_supprimee`). À ne passer qu'avec l'accord de
        l'utilisateur. Sortie : `status` "dry_run" | "created" | "already_present" | "error",
        `seance` (déroulé, IF et TSS estimés), `credits_restants` (slots libres après l'appel,
        null si illisible)."""
        try:
            workout = build_workout(name, blocks, description=description, ftp_w=ftp_w)
        except WorkoutError as exc:
            return _error(str(exc))
        preview = summarize_workout(workout)
        if dry_run:
            return {"status": "dry_run", "seance": preview}
        if mywhoosh is None:
            return _error(
                "MyWhoosh non configuré : renseigner MYWHOOSH_EMAIL et MYWHOOSH_PASSWORD dans le .env",
                "auth",
            )
        existing: list[dict[str, Any]] = []
        try:
            existing = mywhoosh.list_custom_workouts(SPORT_BIKE)
            if any(str(w.get("Name") or w.get("name") or "").strip() == workout["Name"] for w in existing):
                return {"status": "already_present", "seance": preview, "credits_restants": _credits()}
            freed = None
            if _credits() == 0:
                if not liberer_credit:
                    return _no_credit_error(existing, preview)
                freed = _free_oldest_slot(existing)
                if freed is None:
                    return _no_credit_error(existing, preview, aucune_liberable=True)
            try:
                mywhoosh.upload_custom_workout(workout, SPORT_BIKE)
            except MyWhooshError as exc:
                # Crédits illisibles avant l'envoi : le refus de MyWhoosh fait foi.
                if exc.error_type != "no_credit" or not liberer_credit or freed is not None:
                    raise
                freed = _free_oldest_slot(existing)
                if freed is None:
                    return _no_credit_error(existing, preview, aucune_liberable=True)
                mywhoosh.upload_custom_workout(workout, SPORT_BIKE)
        except MyWhooshError as exc:
            if exc.error_type == "no_credit":
                return _no_credit_error(existing, preview)
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        out = {"status": "created", "seance": preview, "dossier": "MyWorkout (app MyWhoosh)", "credits_restants": _credits()}
        if freed is not None:
            out["seance_supprimee"] = freed
        return out

    def _credits() -> int | None:
        try:
            return mywhoosh.get_credits()  # type: ignore[union-attr]
        except MyWhooshError as exc:
            logger.info("crédits MyWhoosh illisibles : %s", exc)
            return None

    def _ridden_names() -> set[str]:
        """Noms (normalisés) des séances perso déjà roulées, d'après les sorties MyWhoosh."""
        rides = mywhoosh.list_activities(limit=_RIDDEN_SCAN)  # type: ignore[union-attr]
        return {_name_key(r.get("title")) for r in rides if r.get("title")}

    def _slot_list(existing: list[dict[str, Any]], ridden: set[str] | None = None) -> list[dict[str, Any]]:
        """Séances qui occupent un slot, la plus ancienne d'abord (WorkoutId = horodatage
        de création en ms)."""
        rows = [
            {
                "workout_id": w.get("WorkoutId"),
                "nom": w.get("Name"),
                "duree_minutes": round((w.get("Time") or 0) / 60),
                "creee_par_coach": w.get("AuthorName") == COACH_AUTHOR,
                "realisee": _completed(w, ridden or set()),
            }
            for w in existing
        ]
        return sorted(rows, key=lambda r: r["workout_id"] if isinstance(r["workout_id"], int) else 0)

    async def mywhoosh_cleanup_workouts(
        dry_run: bool = True, inclure_non_realisees: bool = False, inclure_manuelles: bool = False
    ) -> dict[str, Any]:
        """Supprime du dossier « MyWorkout », par défaut, les séances DÉJÀ RÉALISÉES (une sortie MyWhoosh
        récente porte leur nom ; `CompletedCount` de MyWhoosh reste à 0) créées par ce serveur (auteur « Mon Coach'IA ») et non utilisées par un plan
        d'entraînement, pour rendre leurs slots (crédits du Workout Builder).
        `inclure_non_realisees=true` : aussi les séances PAS ENCORE FAITES.
        `inclure_manuelles=true` : aussi les séances créées à la main (réalisées, ou toutes
        avec `inclure_non_realisees`). Les deux à true = vider tout le dossier, sauf les
        séances utilisées par un plan, toujours gardées. La suppression est DÉFINITIVE :
        appeler d'abord en `dry_run=true` (défaut, liste sans rien supprimer), montrer
        `a_supprimer` à l'utilisateur et ne relancer avec `dry_run=false` qu'après son accord
        explicite. Le nettoyage automatique du dimanche soir sur la VM n'utilise aucune des
        deux options. Sortie : `status` "ok" | "error", `supprimees` (ou `a_supprimer` en
        dry_run) [{workout_id, nom, realisee, creee_par_coach}], `gardees`
        [{workout_id, nom, raison}], `credits_restants`."""
        if mywhoosh is None:
            return _error(
                "MyWhoosh non configuré : renseigner MYWHOOSH_EMAIL et MYWHOOSH_PASSWORD dans le .env",
                "auth",
            )
        try:
            existing = mywhoosh.list_custom_workouts(SPORT_BIKE)
            ridden = _ridden_names()
        except MyWhooshError as exc:
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        removed: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for row in _slot_list(existing, ridden):
            ident = {"workout_id": row["workout_id"], "nom": row["nom"]}
            if not row["creee_par_coach"] and not inclure_manuelles:
                kept.append({**ident, "raison": "créée à la main"})
                continue
            if not row["realisee"] and not inclure_non_realisees:
                kept.append({**ident, "raison": "pas encore réalisée"})
                continue
            try:
                if mywhoosh.workout_used_by_plans(row["workout_id"], SPORT_BIKE):
                    kept.append({**ident, "raison": "utilisée par un plan d'entraînement"})
                    continue
                if not dry_run:
                    mywhoosh.delete_custom_workout(row["workout_id"], SPORT_BIKE)
                removed.append({**ident, "realisee": row["realisee"], "creee_par_coach": row["creee_par_coach"]})
            except MyWhooshError as exc:
                errors.append({**ident, "message": str(exc)})
        out: dict[str, Any] = {
            "status": "error" if errors and not removed else "ok",
            "dry_run": dry_run,
            "a_supprimer" if dry_run else "supprimees": removed,
            "gardees": kept,
            "credits_restants": _credits(),
        }
        if errors:
            out["erreurs"] = errors
        return out

    def _free_oldest_slot(existing: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Supprime la plus ancienne séance créée par ce serveur et non utilisée par un plan."""
        for row in _slot_list(existing):
            if not row["creee_par_coach"] or row["workout_id"] is None:
                continue
            if mywhoosh.workout_used_by_plans(row["workout_id"], SPORT_BIKE):  # type: ignore[union-attr]
                continue
            mywhoosh.delete_custom_workout(row["workout_id"], SPORT_BIKE)  # type: ignore[union-attr]
            return {"workout_id": row["workout_id"], "nom": row["nom"]}
        return None

    def _no_credit_error(
        existing: list[dict[str, Any]], preview: dict[str, Any], *, aucune_liberable: bool = False
    ) -> dict[str, Any]:
        slots = _slot_list(existing)
        if aucune_liberable:
            cause = (
                "Aucun slot libre, et aucune séance créée par le coach n'est supprimable "
                "(séances créées à la main ou utilisées par un plan d'entraînement)."
            )
        else:
            cause = (
                f"MyWhoosh n'a plus de slot libre pour une séance perso (« You don't have enough "
                f"credit! ») : chaque séance du dossier MyWorkout en occupe un ({len(slots)} "
                "séance(s) actuellement)."
            )
        solution = (
            "Solutions : relancer avec liberer_credit=true pour supprimer la plus ancienne séance "
            "créée par le coach ; ou supprimer des séances sur workout.mywhoosh.com (Workouts > "
            "mes séances), ce qui rend leur slot ; ou ajouter des slots via l'abonnement du "
            "Workout Builder (workout.mywhoosh.com > Subscriptions)."
        )
        return {
            **_error(f"{cause} {solution}", "no_credit"),
            "seance": preview,
            "credits_restants": 0,
            "seances_existantes": slots,
        }

    async def mywhoosh_get_ftp(scan: int = 10) -> dict[str, Any]:
        """FTP vélo recalculée depuis le dernier Ramp Test MyWhoosh. MyWhoosh n'expose pas la
        FTP réglée dans l'app (aucun appel accessible) : on applique la règle du Ramp Test,
        FTP = 75 % de la meilleure minute de puissance, sur le FIT de la sortie. Écart
        constaté avec la valeur de l'app : quelques watts (208 calculés pour 206 affichés le
        18/11/2026). Ne voit ni une FTP modifiée à la main dans l'app, ni un autre type de
        test. `scan` : nombre de sorties récentes parcourues (1 à 10). Sortie : `status`
        "ok" (+ `ftp_watts`, `meilleure_minute_w`, `test` {nom, date}, `methode`,
        `activity_id` Garmin du test — null s'il n'est pas importé —,
        `puissance_moyenne_test_w`, `duree_test_s`) |
        "no_data" (aucun Ramp Test parmi les sorties parcourues) | "error"."""
        if mywhoosh is None:
            return _error(
                "MyWhoosh non configuré : renseigner MYWHOOSH_EMAIL et MYWHOOSH_PASSWORD dans le .env",
                "auth",
            )
        if not 1 <= scan <= _MAX_COUNT:
            return _error(f"scan doit être entre 1 et {_MAX_COUNT}")
        try:
            rides = mywhoosh.list_activities(limit=scan)
        except MyWhooshError as exc:
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        test = next((r for r in rides if _RAMP_TEST in (_ride_label(r) or "").lower()), None)
        if test is None:
            return {"status": "no_data", "message": f"aucun Ramp Test parmi les {len(rides)} dernières sorties"}
        try:
            fit = mywhoosh.download_fit(test)
            series = power_series(fit)
            best = best_mean_power(series, 60)
            fit_summary = summarize(fit)
            start = fit_summary.start_utc
        except MyWhooshError as exc:
            return _error(f"MyWhoosh : {exc}", exc.error_type)
        except FitFormatError as exc:
            return _error(f"FIT du Ramp Test illisible : {exc}", "unknown")
        if not best:
            return {"status": "no_data", "message": "pas de puissance exploitable dans le FIT du Ramp Test"}
        duration = fit_summary.elapsed_s or len(series)
        activity_id = None
        if start is not None:
            # Activité Garmin du test (import mywhoosh_sync ou fusion), retrouvée par l'heure ;
            # null si le test n'a pas été importé ou si Garmin ne répond pas (jamais bloquant).
            day = start.astimezone(PARIS_TZ).date()
            try:
                found = find_overlapping(
                    garmin.get_activities_by_date(day - timedelta(days=1), day + timedelta(days=1)),
                    start,
                    start + timedelta(seconds=duration),
                )
                activity_id = found["activity_id"] if found else None
            except Exception as exc:
                logger.info("activité Garmin du Ramp Test introuvable : %s", exc)
        return {
            "status": "ok",
            "ftp_watts": round(best * _RAMP_FTP_RATIO),
            "meilleure_minute_w": round(best),
            "test": {
                "nom": _ride_label(test),
                "date": start.astimezone(PARIS_TZ).date().isoformat() if start else None,
            },
            "methode": "75 % de la meilleure minute du Ramp Test (estimation, ± quelques W vs l'app)",
            "activity_id": activity_id,
            "puissance_moyenne_test_w": round(sum(series) / len(series)) if series else None,
            "duree_test_s": round(duration),
        }

    return {
        "mywhoosh_get_ftp": mywhoosh_get_ftp,
        "mywhoosh_sync": mywhoosh_sync,
        "mywhoosh_merge_hr": mywhoosh_merge_hr,
        "mywhoosh_push_workout": mywhoosh_push_workout,
        "mywhoosh_cleanup_workouts": mywhoosh_cleanup_workouts,
    }
