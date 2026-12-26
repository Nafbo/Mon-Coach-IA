"""Construction d'un parcours (course Garmin) à partir d'un GPX ou d'une polyline encodée.

Aucun appel réseau ici : lecture et validation du tracé, distance, dénivelé, GPX minimal à
importer dans Garmin et corps de la requête d'enregistrement.

Le GPX envoyé à Garmin est toujours régénéré à partir des seuls points (latitude, longitude,
altitude) : les horodatages, la FC ou l'auteur d'un GPX d'activité ne sont pas transmis.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import escape

MAX_GPX_CHARS = 5_000_000
DEFAULT_SPORT = "road_biking"

# Nom accepté par le tool -> `typeKey` Garmin. L'identifiant numérique (`activityTypePk`) est
# lu chez Garmin au moment de la création, jamais codé en dur.
SPORTS: dict[str, str] = {
    "road_biking": "road_biking",
    "velo_route": "road_biking",
    "cycling": "cycling",
    "velo": "cycling",
    "gravel_cycling": "gravel_cycling",
    "gravel": "gravel_cycling",
    "mountain_biking": "mountain_biking",
    "vtt": "mountain_biking",
    "running": "running",
    "course": "running",
    "trail_running": "trail_running",
    "trail": "trail_running",
    "hiking": "hiking",
    "randonnee": "hiking",
}

# Variation d'altitude (m) en dessous de laquelle on considère du bruit : sans ce seuil, le
# cumul des micro-variations d'un GPX gonfle fortement le dénivelé.
_ELEVATION_NOISE_M = 3.0
# Écart entre deux points consécutifs au-delà duquel le tracé est probablement troué.
_GAP_WARNING_M = 2000.0
_EARTH_RADIUS_M = 6_371_000.0

# Champs du résultat d'import repris à l'enregistrement. L'import renvoie aussi des champs à
# null que Garmin refuse (HTTP 400) : seuls ceux qui ont une valeur sont gardés. Liste commune
# à deux clients publics, PatrykPodworski/garmin-cli et bpauli/gccli.
_SAVE_FIELDS = (
    "boundingBox",
    "coordinateSystem",
    "courseLines",
    "coursePoints",
    "distanceMeter",
    "elapsedSeconds",
    "elevationGainMeter",
    "elevationLossMeter",
    "favorite",
    "geoPoints",
    "hasPaceBand",
    "hasPowerGuide",
    "hasTurnDetectionDisabled",
    "includeLaps",
    "matchedToSegments",
    "openStreetMap",
    "sourceTypeId",
    "speedMeterPerSecond",
    "startPoint",
    "userProfilePk",
)
_SOURCE_TYPE_GPX = 3
_PRIVATE_RULE = 2


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    ele: float | None = None


@dataclass
class Track:
    points: list[Point]
    distance_m: float
    elevation_gain_m: float | None
    elevation_loss_m: float | None
    warnings: list[str] = field(default_factory=list)


def resolve_sport(sport: str) -> str:
    """`typeKey` Garmin d'un sport ; ValueError si inconnu."""
    key = SPORTS.get(str(sport).strip().lower())
    if key is None:
        raise ValueError(f"sport inconnu : {sport!r} (valeurs acceptées : {', '.join(SPORTS)})")
    return key


def build_track(
    *,
    gpx: str | None = None,
    polyline: str | None = None,
    elevations_m: list[float] | None = None,
    polyline_precision: int = 5,
) -> Track:
    """Tracé validé à partir d'exactement une source, `gpx` ou `polyline`. ValueError sinon."""
    if bool(gpx) == bool(polyline):
        raise ValueError("fournir exactement l'un des deux : gpx ou polyline")
    if gpx:
        if elevations_m is not None:
            raise ValueError("elevations_m ne s'utilise qu'avec polyline (un GPX porte déjà ses altitudes)")
        points = parse_gpx(gpx)
    else:
        coordinates = decode_polyline(polyline or "", polyline_precision)
        if elevations_m is not None and len(elevations_m) != len(coordinates):
            raise ValueError(
                f"elevations_m contient {len(elevations_m)} valeurs pour {len(coordinates)} points : "
                "il en faut une par point"
            )
        elevations = elevations_m if elevations_m is not None else [None] * len(coordinates)
        points = [
            Point(lat, lon, _finite(ele, "altitude") if ele is not None else None)
            for (lat, lon), ele in zip(coordinates, elevations)
        ]
    return _validate(points)


def parse_gpx(text: str) -> list[Point]:
    """Points du tracé (`trkpt`), à défaut de l'itinéraire (`rtept`)."""
    if len(text) > MAX_GPX_CHARS:
        raise ValueError(f"GPX trop volumineux ({len(text)} caractères, maximum {MAX_GPX_CHARS})")
    # Aucun GPX légitime n'a de DTD : la refuser écarte les attaques par entités XML.
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("GPX refusé : déclaration DOCTYPE/ENTITY non autorisée")
    try:
        root = ElementTree.fromstring(text.lstrip("\ufeff \t\r\n"))
    except ElementTree.ParseError as exc:
        raise ValueError(f"GPX illisible : {exc}") from exc
    if _local_name(root.tag) != "gpx":
        raise ValueError(f"ce XML n'est pas un GPX (racine <{_local_name(root.tag)}>)")

    nodes = [n for n in root.iter() if _local_name(n.tag) == "trkpt"]
    nodes = nodes or [n for n in root.iter() if _local_name(n.tag) == "rtept"]
    points = []
    for node in nodes:
        ele = next((c.text for c in node if _local_name(c.tag) == "ele" and (c.text or "").strip()), None)
        points.append(
            Point(
                _finite(node.get("lat"), "latitude"),
                _finite(node.get("lon"), "longitude"),
                _finite(ele, "altitude") if ele is not None else None,
            )
        )
    return points


def decode_polyline(encoded: str, precision: int = 5) -> list[tuple[float, float]]:
    """Décode une polyline au format Google (précision 5 : Google, Strava ; 6 : OSRM, Valhalla)."""
    if precision not in (5, 6):
        raise ValueError(f"polyline_precision doit valoir 5 ou 6 (reçu : {precision})")
    values: list[int] = []
    shift = current = 0
    for char in encoded.strip():
        chunk = ord(char) - 63
        if not 0 <= chunk <= 63:
            raise ValueError(f"polyline invalide : caractère {char!r} inattendu")
        current |= (chunk & 0x1F) << shift
        if chunk & 0x20:
            shift += 5
            continue
        values.append(~(current >> 1) if current & 1 else current >> 1)
        shift = current = 0
    if shift or len(values) % 2:
        raise ValueError("polyline tronquée : le dernier point est incomplet")

    factor = 10**precision
    points: list[tuple[float, float]] = []
    lat = lon = 0
    for i in range(0, len(values), 2):
        lat += values[i]
        lon += values[i + 1]
        points.append((lat / factor, lon / factor))
    return points


def track_summary(track: Track) -> dict[str, Any]:
    """Résumé du tracé pour la réponse du tool."""
    return {
        "distance_km": round(track.distance_m / 1000, 2),
        "elevation_gain_m": _round(track.elevation_gain_m),
        "elevation_loss_m": _round(track.elevation_loss_m),
        "points": len(track.points),
        "start": _point_dict(track.points[0]),
        "end": _point_dict(track.points[-1]),
    }


def to_gpx(name: str, track: Track) -> bytes:
    """GPX 1.1 minimal du tracé, à importer dans Garmin."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="mcp-garmin-coach" xmlns="http://www.topografix.com/GPX/1/1">',
        f"<trk><name>{escape(name)}</name><trkseg>",
    ]
    for p in track.points:
        ele = f"<ele>{p.ele:.1f}</ele>" if p.ele is not None else ""
        lines.append(f'<trkpt lat="{p.lat:.6f}" lon="{p.lon:.6f}">{ele}</trkpt>')
    lines.append("</trkseg></trk></gpx>")
    return "\n".join(lines).encode("utf-8")


def build_save_body(imported: Any, *, name: str, activity_type_id: int, track: Track) -> dict[str, Any]:
    """Corps d'enregistrement du parcours à partir du résultat de l'import (qui, lui, n'est
    pas enregistré par Garmin). ValueError si l'import n'a renvoyé aucun point."""
    geo_points = imported.get("geoPoints") if isinstance(imported, dict) else None
    if not isinstance(geo_points, list) or not geo_points or not all(isinstance(p, dict) for p in geo_points):
        raise ValueError("Garmin n'a trouvé aucun tracé dans le fichier importé")
    # L'import peut perdre les altitudes : on remet les nôtres quand les points se correspondent.
    if len(geo_points) == len(track.points):
        geo_points = [
            {**raw, "elevation": p.ele} if raw.get("elevation") is None and p.ele is not None else raw
            for raw, p in zip(geo_points, track.points)
        ]
    kept = {key: imported[key] for key in _SAVE_FIELDS if imported.get(key) is not None}
    return {
        "coordinateSystem": "WGS84",
        "sourceTypeId": _SOURCE_TYPE_GPX,
        "startPoint": geo_points[0],
        **kept,
        "geoPoints": geo_points,
        "courseName": name,
        "activityTypePk": activity_type_id,
        "rulePK": _PRIVATE_RULE,
    }


def _validate(points: list[Point]) -> Track:
    if len(points) < 2:
        raise ValueError(f"le tracé contient {len(points)} point(s), il en faut au moins 2")
    for i, p in enumerate(points):
        if not (-90 <= p.lat <= 90 and -180 <= p.lon <= 180):
            raise ValueError(
                f"point {i + 1} hors limites (lat {p.lat}, lon {p.lon}) ; "
                "pour une polyline, vérifier polyline_precision (5 ou 6)"
            )

    warnings: list[str] = []
    steps = [_distance_m(a, b) for a, b in zip(points, points[1:])]
    distance = sum(steps)
    if distance <= 0:
        raise ValueError("le tracé a une distance nulle")
    longest = max(steps)
    if longest > _GAP_WARNING_M:
        warnings.append(
            f"Écart de {longest / 1000:.1f} km en ligne droite entre deux points consécutifs : tracé peut-être troué."
        )

    elevations = [p.ele for p in points if p.ele is not None]
    gain = loss = None
    if len(elevations) == len(points):
        gain, loss = _elevation_change(elevations)
    elif elevations:
        warnings.append(
            f"Altitude absente sur {len(points) - len(elevations)} points sur {len(points)} : dénivelé non calculé."
        )
    else:
        warnings.append("Tracé sans altitudes : dénivelé non calculé.")
    return Track(points, distance, gain, loss, warnings)


def _elevation_change(elevations: list[float]) -> tuple[float, float]:
    gain = loss = 0.0
    reference = elevations[0]
    for ele in elevations[1:]:
        delta = ele - reference
        if abs(delta) < _ELEVATION_NOISE_M:
            continue
        if delta > 0:
            gain += delta
        else:
            loss -= delta
        reference = ele
    return gain, loss


def _distance_m(a: Point, b: Point) -> float:
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp, dl = p2 - p1, math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def _finite(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} invalide : {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} invalide : {value!r}")
    return number


def _local_name(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _round(value: float | None) -> int | None:
    return None if value is None else round(value)


def _point_dict(p: Point) -> dict[str, float | None]:
    return {"lat": round(p.lat, 6), "lon": round(p.lon, 6), "elevation_m": p.ele}
