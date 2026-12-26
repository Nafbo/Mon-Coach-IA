"""Tools MCP de parcours Garmin : création, liste, suppression, envoi vers l'Edge 840."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from src.course_builder import (
    DEFAULT_SPORT,
    build_save_body,
    build_track,
    resolve_sport,
    to_gpx,
    track_summary,
)
from src.garmin_client import GarminClient, classify_error
from src.tools.garmin_tools import _error, _garmin_error, _garmin_error_message

logger = logging.getLogger(__name__)

# Garmin recalcule la distance à partir des points : même parcours à 1 % près.
_DISTANCE_TOLERANCE = 0.01
_EDGE_840 = re.compile(r"\bedge\W*840\b", re.IGNORECASE)
_PRIVACY = {1: "public", 2: "private", 4: "group"}


def _course_url(course_id: int) -> str:
    return f"https://connect.garmin.com/modern/course/{course_id}"


# Garmin nomme différemment les mêmes champs dans la liste des parcours (`distanceInMeters`,
# `activityType.typeKey`, `privacyRule.typeKey`) et dans le détail d'un parcours
# (`distanceMeter`, `activityTypePk`, `rulePK`) : constaté sur le compte réel le 26/12/2026.
def _first_number(course: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = course.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _type_key(course: dict[str, Any], key: str) -> str | None:
    value = course.get(key)
    return value.get("typeKey") if isinstance(value, dict) else None


def _distance_m(course: dict[str, Any]) -> float | None:
    value = _first_number(course, "distanceMeter", "distanceInMeters")
    return value if value is not None and value > 0 else None


def _same_distance(a: float, b: float) -> bool:
    return abs(a - b) <= _DISTANCE_TOLERANCE * max(a, b)


def _normalized(name: Any) -> str:
    return " ".join(str(name or "").split()).casefold()


def _positive_id(value: Any) -> int | None:
    """Identifiant entier strictement positif, None sinon (1.9 n'est jamais tronqué en 1)."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    return int(text) if text.isascii() and text.isdigit() and int(text) > 0 else None


def _course_summary(course: dict[str, Any], sports: dict[int, str]) -> dict[str, Any]:
    distance = _distance_m(course)
    course_id = _positive_id(course.get("courseId"))
    gain = _first_number(course, "elevationGainMeter", "elevationGainInMeters")
    loss = _first_number(course, "elevationLossMeter", "elevationLossInMeters")
    return {
        "course_id": course_id,
        "name": course.get("courseName"),
        "sport": _type_key(course, "activityType") or sports.get(course.get("activityTypePk")),
        "distance_km": round(distance / 1000, 2) if distance is not None else None,
        "elevation_gain_m": round(gain) if gain is not None else None,
        "elevation_loss_m": round(loss) if loss is not None else None,
        "privacy": _type_key(course, "privacyRule") or _PRIVACY.get(course.get("rulePK")),
        "url": _course_url(course_id) if course_id is not None else None,
    }


def _course_error(exc: Exception, course_id: int) -> dict[str, Any]:
    """Erreur Garmin sur un parcours précis : inexistant et « pas encore prêt » à part."""
    text = str(exc)
    if "not yet ready" in text:
        # Garmin répond un 429 trompeur (pas une limite d'appels) dans les minutes qui
        # suivent la création ou la modification d'un parcours.
        return _error(
            f"Garmin traite encore le parcours {course_id} après une modification : réessayer dans quelques minutes.",
            "not_ready",
        )
    if re.search(r"\b404\b", text):
        return _error(f"Aucun parcours {course_id} sur ce compte (voir garmin_list_courses).", "not_found")
    return _garmin_error(exc)


def _uncertain_write(exc: Exception, advice: str) -> dict[str, Any]:
    """Échec d'une écriture : la requête a pu aboutir malgré l'erreur."""
    return _error(f"{_garmin_error_message(exc)} {advice}", classify_error(exc))


def _device_summary(device: dict[str, Any]) -> dict[str, Any]:
    return {
        "device_id": _positive_id(device.get("deviceId")),
        "name": device.get("displayName") or device.get("productDisplayName"),
        "model": device.get("productDisplayName"),
    }


def _is_edge_840(device: dict[str, Any]) -> bool:
    # Le modèle fait foi ; displayName est modifiable par l'utilisateur, donc en second choix.
    return bool(_EDGE_840.search(str(device.get("productDisplayName") or device.get("displayName") or "")))


def _mentions(value: Any, wanted: int) -> bool:
    """`wanted` figure-t-il dans la valeur, à n'importe quel niveau (nombre, texte ou URL) ?"""
    if isinstance(value, dict):
        return any(_mentions(v, wanted) for v in value.values())
    if isinstance(value, list):
        return any(_mentions(v, wanted) for v in value)
    return re.search(rf"(?<!\d){wanted}(?!\d)", str(value)) is not None


def _is_queued(message: dict[str, Any], course_id: int, device_id: int) -> bool:
    # La file relue n'a pas la forme du message envoyé : `deviceId` est à la racine, mais
    # `metaDataId` et `messageUrl` sont sous `metaData` (constaté le 26/12/2026). On cherche
    # les deux identifiants où qu'ils soient, pour tolérer un autre changement de forme.
    return (
        message.get("messageType") == "courses"
        and _mentions(message, course_id)
        and _mentions(message, device_id)
    )


def build_course_tools(client: GarminClient) -> dict[str, Callable[..., Any]]:
    """Construit les tools de parcours, liés à un `GarminClient` donné."""

    def _sports_by_id() -> dict[int, str]:
        """Libellés de sport : complément d'affichage, jamais bloquant."""
        try:
            return {type_id: key for key, type_id in client.get_activity_type_ids().items()}
        except Exception as exc:
            logger.info("types d'activité indisponibles : %s", exc)
            return {}

    def _find_duplicate(name: str, distance_m: float) -> dict[str, Any] | None:
        for course in client.get_courses():
            if _normalized(course.get("courseName")) != _normalized(name):
                continue
            distance = _distance_m(course)
            course_id = _positive_id(course.get("courseId"))
            if distance is None and course_id is not None:
                distance = _distance_m(client.get_course(course_id))
            if distance is not None and _same_distance(distance, distance_m):
                return course
        return None

    def _pending(course_id: int, device_id: int) -> bool | None:
        """Le parcours est-il dans la file d'attente de l'appareil ? None si file illisible."""
        try:
            return any(_is_queued(m, course_id, device_id) for m in client.get_device_messages())
        except Exception as exc:
            logger.info("file d'attente des appareils illisible : %s", exc)
            return None

    async def garmin_push_course(
        name: str,
        polyline: str | None = None,
        elevations_m: list[float] | None = None,
        polyline_precision: int = 5,
        gpx: str | None = None,
        sport: str = DEFAULT_SPORT,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Crée un parcours (tracé GPS à suivre) dans Garmin Connect. Ne l'envoie pas sur
        l'appareil : utiliser ensuite `garmin_send_course_to_device`.

        Tracé, exactement l'un des deux :
        - `polyline` (à préférer, format compact) : polyline encodée Google.
          `polyline_precision` : 5 (défaut ; Google, Strava) ou 6 (OSRM, Valhalla).
          `elevations_m` (optionnel) : altitudes en mètres, une par point de la polyline. Ne
          servent qu'au dénivelé estimé ici : Garmin les remplace par les siennes.
        - `gpx` : contenu texte d'un fichier GPX (trace, à défaut itinéraire). Seuls les points
          et altitudes sont transmis à Garmin, ni horodatages ni FC.

        `sport` : "road_biking" (défaut) | "cycling" | "gravel_cycling" | "mountain_biking" |
        "running" | "trail_running" | "hiking" (alias : velo_route, velo, gravel, vtt, course,
        trail, randonnee).

        `dry_run=True` (défaut) : valide le tracé sans aucun appel à Garmin. Contrôler
        distance, départ et arrivée (une mauvaise précision déplace le tracé), puis relancer
        avec `dry_run=False` après accord de l'utilisateur. Le parcours est créé en privé.

        Sortie : `status` "dry_run" | "created" | "already_present" | "error", `track`
        {distance_km, elevation_gain_m, elevation_loss_m, points, start, end} calculé à partir
        du tracé fourni (dénivelé null sans altitudes), `warnings`. Une fois créé : `course_id`,
        `name`, `distance_km`, `url`, et `verified` (true = relu chez Garmin avec le même nom et
        la même distance à 1 % près). Un parcours de même nom et même distance (± 1 %) n'est pas
        recréé : `already_present`.
        """
        clean_name = " ".join(name.split())
        if not clean_name:
            return _error("Nom de parcours vide.")
        try:
            type_key = resolve_sport(sport)
            track = build_track(
                gpx=gpx, polyline=polyline, elevations_m=elevations_m, polyline_precision=polyline_precision
            )
        except ValueError as exc:
            return _error(f"Parcours invalide : {exc}")

        warnings = list(track.warnings)
        base = {"name": clean_name, "sport": type_key, "track": track_summary(track), "warnings": warnings}
        if dry_run:
            return {"status": "dry_run", **base}

        try:
            duplicate = _find_duplicate(clean_name, track.distance_m)
            if duplicate is not None:
                found = _course_summary(duplicate, {})
                return {
                    "status": "already_present",
                    **base,
                    "course_id": found["course_id"],
                    "url": found["url"],
                }
            type_id = client.get_activity_type_ids().get(type_key)
            if type_id is None:
                return _error(f"Sport {type_key} absent des types d'activité Garmin.", "unknown")
            imported = client.import_course_gpx(to_gpx(clean_name, track))
        except Exception as exc:
            return _garmin_error(exc)

        try:
            body = build_save_body(imported, name=clean_name, activity_type_id=type_id, track=track)
        except ValueError as exc:
            return _error(f"Import refusé, aucun parcours créé : {exc}", "unknown")

        check_list = "Vérifier avec garmin_list_courses avant de réessayer : le parcours a pu être créé."
        try:
            saved = client.create_course(body)
        except Exception as exc:
            return _uncertain_write(exc, check_list)
        course_id = _positive_id(saved.get("courseId")) if isinstance(saved, dict) else None
        if course_id is None:
            return _error(f"Réponse de création sans course_id. {check_list}", "unknown")

        # Relecture : ce que Garmin a réellement gardé, pas ce qu'on lui a envoyé.
        verified = False
        distance: float | None = None
        saved_name = clean_name
        try:
            stored = client.get_course(course_id)
        except Exception as exc:
            warnings.append(f"Parcours créé mais relecture impossible : {_garmin_error_message(exc)}")
        else:
            distance = _distance_m(stored)
            saved_name = stored.get("courseName") or clean_name
            verified = (
                _normalized(stored.get("courseName")) == _normalized(clean_name)
                and distance is not None
                and _same_distance(distance, track.distance_m)
            )
            if not verified:
                warnings.append("Le parcours relu chez Garmin diffère du tracé envoyé (nom ou distance).")
        return {
            "status": "created",
            **base,
            "course_id": course_id,
            "name": saved_name,
            "distance_km": round(distance / 1000, 2) if distance is not None else None,
            "url": _course_url(course_id),
            "verified": verified,
        }

    async def garmin_list_courses() -> dict[str, Any]:
        """Liste les parcours enregistrés dans Garmin Connect (lecture seule).

        Sortie : `status` "ok" | "no_data" (aucun parcours) | "error", `courses` [{course_id,
        name, sport, distance_km, elevation_gain_m, elevation_loss_m, privacy, url}] ; un champ
        que Garmin ne renvoie pas vaut null. `course_id` s'utilise avec
        `garmin_send_course_to_device` et `garmin_delete_course`.
        """
        try:
            courses = client.get_courses()
        except Exception as exc:
            return _garmin_error(exc)
        sports = _sports_by_id() if courses else {}
        return {
            "status": "ok" if courses else "no_data",
            "courses": [_course_summary(c, sports) for c in courses],
        }

    async def garmin_delete_course(course_id: int, dry_run: bool = True) -> dict[str, Any]:
        """Supprime définitivement UN parcours de Garmin Connect (`course_id` de
        `garmin_list_courses`). Ne le retire pas d'un appareil qui l'a déjà reçu.

        `dry_run=True` (défaut) : montre le parcours visé sans le supprimer. Ne relancer avec
        `dry_run=False` qu'après accord explicite de l'utilisateur.

        Sortie : `status` "dry_run" | "ok" (supprimé) | "error", `course_id`, `course`.
        `error_type` "not_found" : parcours inexistant ; "not_ready" : Garmin traite encore un
        parcours récent, réessayer quelques minutes plus tard.
        """
        target = _positive_id(course_id)
        if target is None:
            return _error(f"course_id invalide : {course_id!r}")
        try:
            course = client.get_course(target)
        except Exception as exc:
            return _course_error(exc, target)
        if _positive_id(course.get("courseId")) != target:
            return _error(f"Parcours {target} illisible chez Garmin : rien n'a été supprimé.", "unknown")

        result = {"course_id": target, "course": _course_summary(course, _sports_by_id())}
        if dry_run:
            return {"status": "dry_run", **result}
        try:
            client.delete_course(target)
        except Exception as exc:
            return _course_error(exc, target)
        return {"status": "ok", **result}

    async def garmin_send_course_to_device(
        course_id: int, device_id: int | None = None, dry_run: bool = True
    ) -> dict[str, Any]:
        """Met un parcours Garmin Connect en file d'attente pour l'Edge 840, qui le télécharge à
        sa prochaine synchro (Wi-Fi, ou téléphone avec Garmin Connect).

        L'Edge 840 est cherché parmi les appareils du compte. `device_id` : seulement s'il y en
        a plusieurs (l'erreur donne la liste) ou pour viser un autre appareil du compte.

        `dry_run=True` (défaut) : vérifie parcours et appareil sans rien envoyer.

        Sortie : `status` "dry_run" | "queued" (Garmin a mis l'envoi en attente) |
        "already_queued" (déjà en attente, pas renvoyé) | "unconfirmed" (requête acceptée mais
        mise en attente non prouvée) | "error", `course_id`, `name`, `device` {device_id, name,
        model}, `message_id`, `received`.
        `received` vaut toujours null : ce tool ne sait pas si l'appareil a reçu le parcours. Ne
        JAMAIS annoncer « reçu » ou « sur l'Edge » : dire « en attente de synchro » et demander à
        l'utilisateur de vérifier sur l'appareil.
        """
        target = _positive_id(course_id)
        if target is None:
            return _error(f"course_id invalide : {course_id!r}")
        wanted = _positive_id(device_id) if device_id is not None else None
        if device_id is not None and wanted is None:
            return _error(f"device_id invalide : {device_id!r}")

        try:
            course = client.get_course(target)
        except Exception as exc:
            return _course_error(exc, target)
        if _positive_id(course.get("courseId")) != target:
            return _error(f"Parcours {target} illisible chez Garmin : rien n'a été envoyé.", "unknown")
        try:
            devices = client.get_devices()
        except Exception as exc:
            return _garmin_error(exc)

        if wanted is not None:
            matches = [d for d in devices if _positive_id(d.get("deviceId")) == wanted]
            label = f"appareil {wanted}"
        else:
            matches = [d for d in devices if _is_edge_840(d) and _positive_id(d.get("deviceId"))]
            label = "Edge 840"
        if len(matches) != 1:
            problem = "Aucun" if not matches else f"{len(matches)} appareils pour"
            shown = matches or devices
            return {
                **_error(f"{problem} {label} sur ce compte : préciser device_id.", "device_not_found"),
                "devices": [_device_summary(d) for d in shown],
            }

        device = _device_summary(matches[0])
        name = course.get("courseName") or f"Parcours {target}"
        base = {"course_id": target, "name": name, "device": device, "message_id": None, "received": None}
        if dry_run:
            return {"status": "dry_run", **base}

        # Chaque envoi ajoute une copie dans la file : ne pas renvoyer ce qui attend déjà.
        if _pending(target, device["device_id"]):
            return {"status": "already_queued", **base}
        try:
            answer = client.send_course_to_device(target, name, device["device_id"])
        except Exception as exc:
            return _uncertain_write(exc, "L'envoi a pu être pris en compte : relancer vérifie d'abord la file d'attente.")

        first = answer[0] if isinstance(answer, list) and answer and isinstance(answer[0], dict) else {}
        message_id = first.get("messageId")
        queued = message_id is not None or _pending(target, device["device_id"]) is True
        return {"status": "queued" if queued else "unconfirmed", **base, "message_id": message_id}

    return {
        "garmin_push_course": garmin_push_course,
        "garmin_list_courses": garmin_list_courses,
        "garmin_delete_course": garmin_delete_course,
        "garmin_send_course_to_device": garmin_send_course_to_device,
    }
