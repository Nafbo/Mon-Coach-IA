"""Tests des parcours : src/course_builder.py, src/tools/course_tools.py et les méthodes du
client. garminconnect est toujours mocké : aucun appel réel."""

from __future__ import annotations

import importlib
import inspect
import sys
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
from garminconnect import GarminConnectConnectionError

from src import course_builder as cb
from src.garmin_client import GarminClient, GarminUnavailableError
from src.tools.course_tools import build_course_tools

# Exemple de la documentation Google : (38.5, -120.2), (40.7, -120.95), (43.252, -126.453).
GOOGLE_POLYLINE = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
COURSE_ID = 111
EDGE_ID = 3333
EDGE = {"deviceId": EDGE_ID, "displayName": "Edge 840", "productDisplayName": "Edge 840"}
WATCH = {"deviceId": 4444, "displayName": "Montre", "productDisplayName": "Forerunner 965"}


def encode(points: list[tuple[float, float]], precision: int = 5) -> str:
    """Encodeur de référence, réservé aux tests."""
    out, previous = [], (0, 0)
    for lat, lon in points:
        current = (round(lat * 10**precision), round(lon * 10**precision))
        for new, old in zip(current, previous):
            value = (new - old) << 1
            value = ~value if new < old else value
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        previous = current
    return "".join(out)


# 11 points plein nord espacés de 0,005° : 5 559,75 m.
POINTS = [(44.0 + i * 0.005, 1.35) for i in range(11)]
POLYLINE = encode(POINTS)
ELEVATIONS = [100.0, 110.0, 120.0, 130.0, 125.0, 120.0, 121.0, 120.0, 140.0, 150.0, 145.0]
DISTANCE_M = 5559.75


def gpx(points: list[tuple[float, float]] = POINTS, elevations: list[float] | None = None, tag: str = "trkpt") -> str:
    body = "".join(
        f'<{tag} lat="{lat}" lon="{lon}">'
        + (f"<ele>{elevations[i]}</ele>" if elevations else "")
        + f"<time>2026-01-01T00:00:00Z</time></{tag}>"
        for i, (lat, lon) in enumerate(points)
    )
    inner = f"<trk><trkseg>{body}</trkseg></trk>" if tag == "trkpt" else f"<rte>{body}</rte>"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">{inner}</gpx>'
    )


def imported(n: int = len(POINTS)) -> dict:
    """Résultat d'import : rien d'enregistré, donc de nombreux champs à null."""
    return {
        "courseId": None,
        "courseName": "x",
        "rulePK": None,
        "distanceMeter": None,
        "startPoint": None,
        "coordinateSystem": None,
        "sourceTypeId": None,
        "coursePoints": [],
        "geoPoints": [{"latitude": lat, "longitude": lon, "elevation": None} for lat, lon in POINTS[:n]],
    }


def stored(**changes) -> dict:
    return {
        "courseId": COURSE_ID,
        "courseName": "Boucle",
        "activityTypePk": 10,
        "distanceMeter": 5561.0,
        "elevationGainMeter": 60.4,
        "elevationLossMeter": 15.2,
        "rulePK": 2,
        **changes,
    }


@pytest.fixture
def client() -> MagicMock:
    fake = MagicMock(spec=GarminClient)
    fake.get_courses.return_value = []
    fake.get_activity_type_ids.return_value = {"road_biking": 10, "running": 1}
    fake.import_course_gpx.return_value = imported()
    fake.create_course.return_value = {"courseId": COURSE_ID}
    fake.get_course.return_value = stored()
    fake.get_devices.return_value = [WATCH, EDGE]
    fake.get_device_messages.return_value = []
    fake.send_course_to_device.return_value = [{"messageId": 888}]
    return fake


@pytest.fixture
def tools(client: MagicMock) -> dict:
    return build_course_tools(client)


def assert_no_write(client: MagicMock) -> None:
    client.create_course.assert_not_called()
    client.delete_course.assert_not_called()
    client.send_course_to_device.assert_not_called()


def assert_error(result: dict, error_type: str) -> None:
    assert result["error"] is True
    assert result["status"] == "error"
    assert result["error_type"] == error_type
    assert result["error_detail"] == {"type": error_type, "message": result["message"]}


# -- course_builder ----------------------------------------------------------


def test_decode_polyline_google_reference() -> None:
    assert cb.decode_polyline(GOOGLE_POLYLINE) == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]


def test_decode_polyline_precision_6() -> None:
    assert cb.decode_polyline(encode(POINTS, 6), 6) == pytest.approx(POINTS)


@pytest.mark.parametrize("bad", ["_p~iF", GOOGLE_POLYLINE[:-1], "_p~iF ~ps|U", "é"])
def test_decode_polyline_rejects_corrupt_input(bad: str) -> None:
    with pytest.raises(ValueError, match="polyline"):
        cb.decode_polyline(bad)


def test_wrong_precision_out_of_range_is_explained() -> None:
    with pytest.raises(ValueError, match="polyline_precision"):
        cb.build_track(polyline=encode(POINTS, 6), polyline_precision=5)


def test_track_distance_and_elevation() -> None:
    track = cb.build_track(polyline=POLYLINE, elevations_m=ELEVATIONS)

    assert track.distance_m == pytest.approx(DISTANCE_M, abs=1)
    # +30, -10 (le +1/-1 est du bruit), +30, -5.
    assert (track.elevation_gain_m, track.elevation_loss_m) == (60, 15)
    assert track.warnings == []


def test_slow_climb_is_not_filtered_as_noise() -> None:
    track = cb.build_track(polyline=POLYLINE, elevations_m=[100.0 + i for i in range(11)])
    assert track.elevation_gain_m == 9  # montée de 1 m par point, comptée par paliers de 3 m


def test_gpx_and_polyline_give_the_same_track() -> None:
    a = cb.build_track(gpx=gpx(elevations=ELEVATIONS))
    b = cb.build_track(polyline=POLYLINE, elevations_m=ELEVATIONS)
    assert cb.track_summary(a) == cb.track_summary(b)


def test_gpx_route_points_and_bom_accepted() -> None:
    assert len(cb.parse_gpx("\ufeff" + gpx(tag="rtept"))) == len(POINTS)


def test_partial_elevations_give_null_gain_and_a_warning() -> None:
    text = gpx(elevations=ELEVATIONS).replace("<ele>110.0</ele>", "")
    track = cb.build_track(gpx=text)
    assert track.elevation_gain_m is None
    assert "1 points sur 11" in track.warnings[0]


def test_large_gap_is_reported() -> None:
    track = cb.build_track(polyline=encode([(44.0, 1.35), (44.1, 1.35)]), elevations_m=[1, 1])
    assert "tracé peut-être troué" in track.warnings[0]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "exactement l'un des deux"),
        ({"gpx": gpx(), "polyline": POLYLINE}, "exactement l'un des deux"),
        ({"gpx": gpx(), "elevations_m": ELEVATIONS}, "qu'avec polyline"),
        ({"polyline": POLYLINE, "elevations_m": [1.0]}, "une par point"),
        ({"polyline": POLYLINE, "elevations_m": [float("nan")] * 11}, "altitude invalide"),
        ({"polyline": POLYLINE, "polyline_precision": 7}, "5 ou 6"),
        ({"polyline": encode(POINTS[:1])}, "au moins 2"),
        ({"polyline": encode([POINTS[0], POINTS[0]])}, "distance nulle"),
        ({"gpx": "pas du xml"}, "GPX illisible"),
        ({"gpx": "<kml/>"}, "n'est pas un GPX"),
        ({"gpx": '<!DOCTYPE gpx [<!ENTITY a "b">]><gpx/>'}, "DOCTYPE"),
        ({"gpx": gpx([(95.0, 1.0), (44.0, 1.0)])}, "hors limites"),
    ],
)
def test_invalid_tracks(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        cb.build_track(**kwargs)


def test_to_gpx_escapes_name_and_drops_timestamps() -> None:
    track = cb.build_track(gpx=gpx(elevations=ELEVATIONS))
    data = cb.to_gpx("A & B <1>", track)

    root = ElementTree.fromstring(data)
    ns = "{http://www.topografix.com/GPX/1/1}"
    assert root.findtext(f"{ns}trk/{ns}name") == "A & B <1>"
    assert b"<time>" not in data
    assert cb.build_track(gpx=data.decode()).distance_m == pytest.approx(track.distance_m, abs=1)


def test_save_body_has_no_null_and_restores_elevations() -> None:
    track = cb.build_track(polyline=POLYLINE, elevations_m=ELEVATIONS)
    body = cb.build_save_body(imported(), name="Boucle", activity_type_id=10, track=track)

    assert None not in body.values()
    assert "courseId" not in body
    assert (body["courseName"], body["activityTypePk"], body["rulePK"]) == ("Boucle", 10, 2)
    assert (body["coordinateSystem"], body["sourceTypeId"]) == ("WGS84", 3)
    assert [p["elevation"] for p in body["geoPoints"]] == ELEVATIONS
    assert body["startPoint"] == body["geoPoints"][0]


def test_save_body_leaves_elevations_alone_when_points_differ() -> None:
    track = cb.build_track(polyline=POLYLINE, elevations_m=ELEVATIONS)
    body = cb.build_save_body(imported(5), name="B", activity_type_id=10, track=track)
    assert {p["elevation"] for p in body["geoPoints"]} == {None}


# -- garmin_push_course ------------------------------------------------------


async def test_push_course_dry_run_by_default_makes_no_call(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, elevations_m=ELEVATIONS)

    assert result["status"] == "dry_run"
    assert result["sport"] == "road_biking"
    assert result["track"] == {
        "distance_km": 5.56,
        "elevation_gain_m": 60,
        "elevation_loss_m": 15,
        "points": 11,
        "start": {"lat": 44.0, "lon": 1.35, "elevation_m": 100.0},
        "end": {"lat": 44.05, "lon": 1.35, "elevation_m": 145.0},
    }
    assert client.mock_calls == []


async def test_push_course_creates_then_reads_back(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_push_course"]("Boucle", gpx=gpx(elevations=ELEVATIONS), dry_run=False)

    assert result["status"] == "created"
    assert (result["course_id"], result["name"], result["distance_km"]) == (COURSE_ID, "Boucle", 5.56)
    assert result["url"].endswith(f"/course/{COURSE_ID}")
    assert result["verified"] is True
    assert result["warnings"] == []
    client.create_course.assert_called_once()
    assert client.create_course.call_args.args[0]["activityTypePk"] == 10
    client.get_course.assert_called_once_with(COURSE_ID)


async def test_push_course_already_present(tools: dict, client: MagicMock) -> None:
    client.get_courses.return_value = [stored(courseName="  boucle ")]

    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)

    assert (result["status"], result["course_id"]) == ("already_present", COURSE_ID)
    client.import_course_gpx.assert_not_called()
    assert_no_write(client)


@pytest.mark.parametrize("other", [{"distanceMeter": 6000.0}, {"courseName": "Autre"}])
async def test_push_course_same_name_or_distance_alone_is_not_a_duplicate(
    tools: dict, client: MagicMock, other: dict
) -> None:
    client.get_courses.return_value = [stored(courseId=9, **other)]
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert result["status"] == "created"


async def test_push_course_reads_the_course_when_the_list_has_no_distance(tools: dict, client: MagicMock) -> None:
    client.get_courses.return_value = [{"courseId": COURSE_ID, "courseName": "Boucle"}]
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert result["status"] == "already_present"


async def test_push_course_unreadable_list_blocks_creation(tools: dict, client: MagicMock) -> None:
    client.get_courses.side_effect = GarminUnavailableError("coupure")
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert_error(result, "network")
    assert_no_write(client)


async def test_push_course_readback_mismatch_is_not_verified(tools: dict, client: MagicMock) -> None:
    client.get_course.return_value = stored(distanceMeter=9000.0)
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert (result["status"], result["verified"], result["distance_km"]) == ("created", False, 9.0)
    assert any("diffère" in w for w in result["warnings"])


async def test_push_course_readback_failure_keeps_the_course_id(tools: dict, client: MagicMock) -> None:
    client.get_course.side_effect = GarminUnavailableError("coupure")
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert (result["status"], result["course_id"], result["verified"]) == ("created", COURSE_ID, False)
    assert any("relecture impossible" in w for w in result["warnings"])


async def test_push_course_failed_creation_warns_it_may_exist(tools: dict, client: MagicMock) -> None:
    client.create_course.side_effect = GarminUnavailableError("timeout")
    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert_error(result, "network")
    assert "a pu être créé" in result["message"]
    client.create_course.assert_called_once()


async def test_push_course_without_id_or_track_is_an_error(tools: dict, client: MagicMock) -> None:
    client.create_course.return_value = {}
    assert_error(await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False), "unknown")

    client.create_course.reset_mock()
    client.import_course_gpx.return_value = {"geoPoints": []}
    assert_error(await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False), "unknown")
    client.create_course.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [{"name": "  ", "polyline": POLYLINE}, {"name": "B"}, {"name": "B", "polyline": POLYLINE, "sport": "ski"}],
)
async def test_push_course_invalid_input(tools: dict, client: MagicMock, kwargs: dict) -> None:
    assert_error(await tools["garmin_push_course"](**kwargs, dry_run=False), "invalid_input")
    assert client.mock_calls == []


# -- garmin_list_courses / garmin_delete_course --------------------------------


async def test_list_courses(tools: dict, client: MagicMock) -> None:
    client.get_courses.return_value = [stored(), {"courseId": 222, "courseName": "Nu"}]
    result = await tools["garmin_list_courses"]()

    assert result["status"] == "ok"
    first, second = result["courses"]
    assert first == {
        "course_id": COURSE_ID,
        "name": "Boucle",
        "sport": "road_biking",
        "distance_km": 5.56,
        "elevation_gain_m": 60,
        "elevation_loss_m": 15,
        "privacy": "private",
        "url": first["url"],
    }
    assert (second["course_id"], second["distance_km"], second["sport"]) == (222, None, None)


async def test_list_courses_real_list_shape(tools: dict, client: MagicMock) -> None:
    # Noms de champs relevés sur le compte réel : différents de ceux du détail d'un parcours.
    client.get_courses.return_value = [
        {
            "courseId": COURSE_ID,
            "courseName": "Boucle",
            "activityType": {"typeId": 10, "typeKey": "road_biking"},
            "privacyRule": {"typeId": 2, "typeKey": "private"},
            "distanceInMeters": 5561.0,
            "elevationGainInMeters": 60.4,
            "elevationLossInMeters": 0.0,
        }
    ]
    client.get_activity_type_ids.return_value = {}
    course = (await tools["garmin_list_courses"]())["courses"][0]
    assert (course["sport"], course["privacy"]) == ("road_biking", "private")
    assert (course["distance_km"], course["elevation_gain_m"], course["elevation_loss_m"]) == (5.56, 60, 0)

    result = await tools["garmin_push_course"]("Boucle", polyline=POLYLINE, dry_run=False)
    assert result["status"] == "already_present"


async def test_list_courses_empty_error_and_missing_types(tools: dict, client: MagicMock) -> None:
    assert await tools["garmin_list_courses"]() == {"status": "no_data", "courses": []}

    client.get_courses.return_value = [stored()]
    client.get_activity_type_ids.side_effect = GarminUnavailableError("coupure")
    assert (await tools["garmin_list_courses"]())["courses"][0]["sport"] is None

    client.get_courses.side_effect = GarminUnavailableError("coupure")
    assert_error(await tools["garmin_list_courses"](), "network")


async def test_delete_course_dry_run_by_default(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_delete_course"](COURSE_ID)
    assert (result["status"], result["course"]["name"]) == ("dry_run", "Boucle")
    assert_no_write(client)


async def test_delete_course_deletes_only_the_target(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_delete_course"](COURSE_ID, dry_run=False)
    assert (result["status"], result["course_id"]) == ("ok", COURSE_ID)
    client.delete_course.assert_called_once_with(COURSE_ID)


@pytest.mark.parametrize("bad", [0, -1, 1.9, True, "abc", [1, 2]])
async def test_course_id_must_be_one_positive_integer(tools: dict, client: MagicMock, bad: object) -> None:
    assert_error(await tools["garmin_delete_course"](bad, dry_run=False), "invalid_input")
    assert_error(await tools["garmin_send_course_to_device"](bad, dry_run=False), "invalid_input")
    assert client.mock_calls == []


async def test_delete_course_not_found_and_not_ready(tools: dict, client: MagicMock) -> None:
    client.delete_course.side_effect = GarminUnavailableError(
        "API Error 429 - The course [111] is not yet ready to delete or update", error_type="rate_limit"
    )
    assert_error(await tools["garmin_delete_course"](COURSE_ID, dry_run=False), "not_ready")

    client.delete_course.reset_mock()
    client.get_course.side_effect = GarminUnavailableError("HTTP error: API Error 404 - Not Found")
    assert_error(await tools["garmin_delete_course"](COURSE_ID, dry_run=False), "not_found")
    client.delete_course.assert_not_called()


async def test_delete_course_refuses_when_another_course_comes_back(tools: dict, client: MagicMock) -> None:
    client.get_course.return_value = stored(courseId=999)
    assert_error(await tools["garmin_delete_course"](COURSE_ID, dry_run=False), "unknown")
    client.delete_course.assert_not_called()


# -- garmin_send_course_to_device --------------------------------------------

PENDING = {"messageType": "courses", "metaDataId": COURSE_ID, "deviceId": EDGE_ID}


async def test_send_course_dry_run_by_default(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_send_course_to_device"](COURSE_ID)
    assert result["status"] == "dry_run"
    assert result["device"] == {"device_id": EDGE_ID, "name": "Edge 840", "model": "Edge 840"}
    assert result["received"] is None
    assert_no_write(client)


async def test_send_course_is_queued_never_received(tools: dict, client: MagicMock) -> None:
    result = await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False)
    assert (result["status"], result["message_id"], result["received"]) == ("queued", 888, None)
    client.send_course_to_device.assert_called_once_with(COURSE_ID, "Boucle", EDGE_ID)


async def test_send_course_already_queued_is_not_sent_again(tools: dict, client: MagicMock) -> None:
    client.get_device_messages.return_value = [PENDING]
    result = await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False)
    assert result["status"] == "already_queued"
    assert_no_write(client)


@pytest.mark.parametrize(
    "message",
    [
        # Forme réelle de la file, relevée le 26/12/2026.
        {"messageType": "courses", "deviceId": EDGE_ID, "metaData": {"metaDataId": COURSE_ID, "fileType": "FIT"}},
        {"messageType": "courses", "messageUrl": f"course-service/course/fit/{COURSE_ID}/{EDGE_ID}?elevation=true"},
    ],
)
async def test_send_course_recognizes_nested_queue_entries(tools: dict, client: MagicMock, message: dict) -> None:
    client.get_device_messages.return_value = [message]
    assert (await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False))["status"] == "already_queued"
    assert_no_write(client)


async def test_send_course_does_not_match_a_longer_id(tools: dict, client: MagicMock) -> None:
    client.get_device_messages.return_value = [{**PENDING, "metaDataId": int(f"{COURSE_ID}9")}]
    assert (await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False))["status"] == "queued"


@pytest.mark.parametrize("change", [{"deviceId": 4444}, {"metaDataId": 9}, {"messageType": "workouts"}])
async def test_send_course_ignores_other_pending_messages(tools: dict, client: MagicMock, change: dict) -> None:
    client.get_device_messages.return_value = [{**PENDING, **change}]
    assert (await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False))["status"] == "queued"


async def test_send_course_without_message_id_needs_proof(tools: dict, client: MagicMock) -> None:
    client.send_course_to_device.return_value = {}
    assert (await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False))["status"] == "unconfirmed"

    client.get_device_messages.side_effect = [[], [PENDING]]
    assert (await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False))["status"] == "queued"


async def test_send_course_finds_the_solar_model_even_renamed(tools: dict, client: MagicMock) -> None:
    client.get_devices.return_value = [{"deviceId": 5, "displayName": "Vélo", "productDisplayName": "Edge 840 Solar"}]
    result = await tools["garmin_send_course_to_device"](COURSE_ID)
    assert (result["status"], result["device"]["device_id"]) == ("dry_run", 5)


@pytest.mark.parametrize("devices", [[], [WATCH], [EDGE, {**EDGE, "deviceId": 5}]])
async def test_send_course_needs_exactly_one_edge_840(tools: dict, client: MagicMock, devices: list) -> None:
    client.get_devices.return_value = devices
    result = await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False)
    assert_error(result, "device_not_found")
    assert len(result["devices"]) == len(devices)
    assert_no_write(client)


async def test_send_course_explicit_device(tools: dict, client: MagicMock) -> None:
    client.get_devices.return_value = [EDGE, {**EDGE, "deviceId": 5}]
    result = await tools["garmin_send_course_to_device"](COURSE_ID, device_id=5, dry_run=False)
    assert (result["status"], result["device"]["device_id"]) == ("queued", 5)

    result = await tools["garmin_send_course_to_device"](COURSE_ID, device_id=77, dry_run=False)
    assert_error(result, "device_not_found")


async def test_send_course_failure_is_an_error(tools: dict, client: MagicMock) -> None:
    client.send_course_to_device.side_effect = GarminUnavailableError("timeout")
    assert_error(await tools["garmin_send_course_to_device"](COURSE_ID, dry_run=False), "network")
    client.send_course_to_device.assert_called_once()


# -- GarminClient (garminconnect mocké) ----------------------------------------


@pytest.fixture
def real_client(tmp_path) -> GarminClient:
    wrapper = GarminClient("a@example.com", "x", str(tmp_path))
    wrapper._garmin = MagicMock()
    wrapper._garmin.display_name = "abc/def"
    wrapper._logged_in = True
    return wrapper


def test_client_course_endpoints(real_client: GarminClient) -> None:
    garmin = real_client._garmin
    garmin.connectapi.return_value = [stored()]
    assert real_client.get_courses() == [stored()]
    garmin.connectapi.assert_called_once_with("/course-service/course/owner/abc%2Fdef")

    real_client.import_course_gpx(b"<gpx/>")
    assert garmin.client.post.call_args.args == ("connectapi", "/course-service/course/import")
    assert garmin.client.post.call_args.kwargs["files"]["file"][1] == b"<gpx/>"

    real_client.create_course({"courseName": "B"})
    assert garmin.client.post.call_args.args == ("connectapi", "/course-service/course")
    assert garmin.client.post.call_args.kwargs["json"] == {"courseName": "B"}

    real_client.delete_course(COURSE_ID)
    garmin.client.delete.assert_called_once_with("connectapi", f"/course-service/course/{COURSE_ID}")

    garmin.get_activity_types.return_value = [{"typeId": 10, "typeKey": "road_biking"}, {"typeId": 3}]
    assert real_client.get_activity_type_ids() == {"road_biking": 10}


def test_client_send_course_message(real_client: GarminClient) -> None:
    real_client.send_course_to_device(COURSE_ID, "Boucle", EDGE_ID)
    call = real_client._garmin.client.post.call_args
    assert call.args == ("connectapi", "/device-service/devicemessage/messages")
    assert call.kwargs["json"] == [
        {
            "deviceId": EDGE_ID,
            "messageUrl": f"course-service/course/fit/{COURSE_ID}/{EDGE_ID}?elevation=true",
            "messageType": "courses",
            "messageName": "Boucle",
            "groupName": None,
            "priority": 0,
            "fileType": "FIT",
            "metaDataId": COURSE_ID,
        }
    ]


def test_client_unexpected_shapes_are_errors_not_empty_lists(real_client: GarminClient) -> None:
    real_client._garmin.connectapi.return_value = {"message": "?"}
    with pytest.raises(GarminUnavailableError):
        real_client.get_courses()
    with pytest.raises(GarminUnavailableError):
        real_client.get_device_messages()


@pytest.mark.parametrize(
    ("method", "args", "http"),
    [
        ("create_course", ({},), "post"),
        ("send_course_to_device", (1, "B", 2), "post"),
        ("delete_course", (1,), "delete"),
    ],
)
def test_client_writes_are_never_replayed(real_client: GarminClient, method: str, args: tuple, http: str) -> None:
    call = getattr(real_client._garmin.client, http)
    call.side_effect = GarminConnectConnectionError("timeout")
    with pytest.raises(GarminUnavailableError):
        getattr(real_client, method)(*args)
    assert call.call_count == 1


# -- enregistrement ------------------------------------------------------------


def test_course_tools_are_registered_and_writes_default_to_dry_run(
    monkeypatch: pytest.MonkeyPatch, client: MagicMock, tmp_path
) -> None:
    # src.server crée l'app dès l'import : faux identifiants et base temporaire, jamais le vrai .env.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    for key, value in {
        "GARMIN_EMAIL": "a@example.com",
        "GARMIN_PASSWORD": "x",
        "MCP_SECRET_PATH": "s",
        "DB_PATH": str(tmp_path / "test.db"),
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("MYWHOOSH_EMAIL", "MYWHOOSH_PASSWORD", "PUBLIC_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delitem(sys.modules, "src.server", raising=False)
    server = importlib.import_module("src.server")

    names: list[str] = []
    monkeypatch.setattr(server, "_register_tool", lambda mcp, name, func: names.append(name))
    server.build_app(conn=MagicMock(), garmin_client=client, secret="s")
    tools = build_course_tools(client)

    assert set(tools) <= set(names)
    assert len(names) == len(set(names))
    for name in ("garmin_push_course", "garmin_delete_course", "garmin_send_course_to_device"):
        assert inspect.signature(tools[name]).parameters["dry_run"].default is True
        assert tools[name].__doc__
