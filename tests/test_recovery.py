"""Outils de récupération : VFC, préparation, Health Status, stress, respiration, température
cutanée, tendances. Structures relevées sur un compte réel, valeurs inventées."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from src.db import get_connection, init_db
from src.garmin_client import GarminClient
from src.tools import garmin_tools as gt
from tests.garmin_fakes import _readiness_raw, healthy_client, range_api

DAILY_TOOLS = {
    "garmin_get_hrv": "get_hrv_data",
    "garmin_get_training_readiness": "get_training_readiness",
    "garmin_get_health_status": "connectapi",
    "garmin_get_stress": "get_stress_data",
    "garmin_get_respiration": "get_respiration_data",
    "garmin_get_skin_temperature": "get_sleep_data",
}
# Réponses réelles de Garmin pour un jour sans donnée.
EMPTY = {
    "garmin_get_hrv": {},
    "garmin_get_training_readiness": [],
    "garmin_get_health_status": {},
    "garmin_get_stress": {"calendarDate": "2026-10-17", "avgStressLevel": None, "maxStressLevel": None, "stressValuesArray": []},
    "garmin_get_respiration": {"calendarDate": "2026-10-17", "avgSleepRespirationValue": None, "respirationValuesArray": None},
    "garmin_get_skin_temperature": {"dailySleepDTO": {"sleepTimeSeconds": None}},
}
SNAPSHOT_BLOCKS = ("hrv", "training_readiness", "health_status", "stress", "respiration")


@pytest.fixture
def client(tmp_path) -> GarminClient:
    gc = healthy_client(tmp_path)
    gc._garmin.get_sleep_data.return_value = {
        "dailySleepDTO": {
            "calendarDate": "2026-10-17",
            "sleepTimeSeconds": 26000,
            "sleepStartTimestampGMT": 1760652000000,
            "sleepEndTimestampGMT": 1760680800000,
        },
        "avgSkinTempDeviationC": 0.0,
        "skinTempCalibrationDays": 5,
    }
    return gc


@pytest.fixture
def g(client: GarminClient) -> MagicMock:
    return client._garmin


@pytest.fixture
def tools(client: GarminClient, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(gt, "today_paris", lambda: date(2026, 10, 17))
    conn = get_connection(":memory:")
    init_db(conn)
    yield gt.build_garmin_tools(client, conn)
    conn.close()


def _set(mock: MagicMock, value) -> None:
    mock.side_effect = None
    mock.return_value = value


# -- comportements communs ------------------------------------------------------------------


@pytest.mark.parametrize("name", DAILY_TOOLS)
async def test_ok_then_cached_then_forced(tools: dict, g: MagicMock, name: str) -> None:
    first = await tools[name]()
    second = await tools[name]()
    endpoint = getattr(g, DAILY_TOOLS[name])
    calls = endpoint.call_count
    await tools[name](force_refresh=True)

    assert (first["status"], first["availability"]) == ("ok", "ok")
    assert first["date"] == first["measured_on"] == "2026-10-17"
    assert first["provisoire"] is True
    assert second == first and calls == 1 and endpoint.call_count == 2


@pytest.mark.parametrize("name", DAILY_TOOLS)
async def test_no_data_is_null_and_never_cached(tools: dict, g: MagicMock, name: str) -> None:
    endpoint = getattr(g, DAILY_TOOLS[name])
    _set(endpoint, EMPTY[name])

    result = await tools[name](date="2026-10-16")
    await tools[name](date="2026-10-16")

    assert (result["status"], result["availability"]) == ("no_data", "empty")
    assert result["provisoire"] is False
    assert result["measured_on"] is None
    assert 0 not in [v for v in result.values() if not isinstance(v, bool)]
    assert endpoint.call_count == 2


@pytest.mark.parametrize("name", DAILY_TOOLS)
@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (GarminConnectAuthenticationError("401"), "auth"),
        (GarminConnectConnectionError("timeout"), "network"),
        (GarminConnectTooManyRequestsError("429"), "rate_limit"),
    ],
)
async def test_access_failure_is_an_error(tools: dict, g: MagicMock, name: str, exc: Exception, kind: str) -> None:
    getattr(g, DAILY_TOOLS[name]).side_effect = exc

    result = await tools[name]()

    assert (result["status"], result["error_type"]) == ("error", kind)
    assert str(exc) in result["message"]


@pytest.mark.parametrize("name", DAILY_TOOLS)
async def test_invalid_date(tools: dict, name: str) -> None:
    assert (await tools[name](date="hier"))["error_type"] == "invalid_input"


# -- VFC --------------------------------------------------------------------------------------


async def test_hrv_values(tools: dict) -> None:
    result = await tools["garmin_get_hrv"]()

    assert (result["last_night_avg_ms"], result["weekly_avg_ms"]) == (70, 62)
    assert (result["baseline_low_ms"], result["baseline_high_ms"]) == (52, 75)
    assert result["garmin_status"] == "BALANCED"
    assert result["sleep_end_at"] == "2026-10-17T07:00:00+02:00"


async def test_hrv_during_calibration(tools: dict, g: MagicMock) -> None:
    g.get_hrv_data.return_value["hrvSummary"].update(weeklyAvg=None, baseline=None, status="NONE")

    result = await tools["garmin_get_hrv"]()

    assert result["status"] == "ok"
    assert result["weekly_avg_ms"] is result["baseline_low_ms"] is result["baseline_high_ms"] is None


async def test_hrv_zero(tools: dict, g: MagicMock) -> None:
    g.get_hrv_data.return_value["hrvSummary"]["lastNightAvg"] = 0

    result = await tools["garmin_get_hrv"]()

    assert (result["status"], result["availability"]) == ("no_data", "zero")
    assert result["last_night_avg_ms"] is None


# -- préparation à l'entraînement ---------------------------------------------------------------


async def test_readiness_morning_latest_and_other_device(tools: dict) -> None:
    result = await tools["garmin_get_training_readiness"]()

    assert result["morning"]["score"] == 65
    assert result["morning"]["calculated_at"] == "2026-10-17T07:30:00+02:00"
    assert result["latest"]["score"] == 40
    assert result["latest_other_device"]["score"] == 55
    assert result["latest"]["recovery_time_minutes"] == 900


async def test_readiness_unrated_factor_is_null(tools: dict) -> None:
    latest = (await tools["garmin_get_training_readiness"]())["latest"]

    assert latest["factors"]["hrv"] == {"percent": None, "feedback": None}
    assert latest["factors"]["sleep"] == {"percent": 75, "feedback": "GOOD"}
    assert "511" not in str(latest)  # sentinelle hrvWeeklyAverage


async def test_readiness_evening_wakeup_reset_is_not_morning(tools: dict, g: MagicMock) -> None:
    g.get_training_readiness.return_value = [_readiness_raw("2026-10-17T18:40:00.0", 58, "AFTER_WAKEUP_RESET")]

    result = await tools["garmin_get_training_readiness"]()

    assert result["morning"] is None
    assert result["latest"]["score"] == 58


async def test_readiness_without_primary_device(tools: dict, g: MagicMock) -> None:
    g.get_training_readiness.return_value = [
        _readiness_raw("2026-10-17T05:30:00.0", 65, "AFTER_WAKEUP_RESET", primary=False)
    ]

    result = await tools["garmin_get_training_readiness"]()

    assert result["morning"]["score"] == 65 and result["latest_other_device"] is None


# -- Health Status ------------------------------------------------------------------------------


async def test_health_status_metrics(tools: dict) -> None:
    metrics = (await tools["garmin_get_health_status"]())["metrics"]

    assert set(metrics) == {"hrv", "sleep_heart_rate", "spo2", "skin_temp_deviation", "respiration"}
    assert (metrics["hrv"]["usual_low"], metrics["hrv"]["usual_high"]) == (50, 65)
    assert metrics["hrv"]["vs_usual_range"] == "above"
    # Plage non établie : bornes 0.0 de Garmin -> null, pas d'écart inventé.
    respiration = metrics["respiration"]
    assert respiration["value"] == 14.2
    assert respiration["usual_low"] is respiration["usual_high"] is respiration["vs_usual_range"] is None
    assert metrics["spo2"]["value"] is None
    # Un écart de température de 0.0 est une vraie mesure.
    assert metrics["skin_temp_deviation"]["value"] == 0.0


# -- stress -------------------------------------------------------------------------------------


async def test_stress_excludes_codes(tools: dict, g: MagicMock) -> None:
    g.get_user_summary.return_value = {
        "totalStressDuration": 7200,
        "restStressDuration": 3600,
        "lowStressDuration": 1800,
        "mediumStressDuration": 600,
        "highStressDuration": None,
        "highStressPercentage": 0.0,
    }

    result = await tools["garmin_get_stress"]()

    assert (result["average"], result["max"], result["latest"]) == (25, 80, 60)
    assert result["latest_at"].startswith("2025-10-17T") and result["latest_at"].endswith("+02:00")
    assert [result[f"{k}_minutes"] for k in ("rest", "low", "medium", "high")] == [60, 30, 10, 0]
    assert result["activity_minutes"] is None  # ni durée ni pourcentage : absent, pas 0


async def test_stress_only_codes_is_empty(tools: dict, g: MagicMock) -> None:
    g.get_stress_data.return_value = {"avgStressLevel": -1, "maxStressLevel": -2, "stressValuesArray": [[1, -1], [2, -2]]}

    result = await tools["garmin_get_stress"]()

    assert (result["status"], result["availability"]) == ("no_data", "empty")
    assert result["average"] is result["max"] is None


async def test_stress_durations_failure_is_visible_and_not_cached(tools: dict, g: MagicMock) -> None:
    g.get_user_summary.side_effect = GarminConnectConnectionError("timeout")

    result = await tools["garmin_get_stress"]()
    await tools["garmin_get_stress"]()

    assert (result["status"], result["average"]) == ("ok", 25)
    assert result["durations_status"] == "error"
    assert result["durations_error"]["type"] == "network"
    assert result["rest_minutes"] is None
    assert g.get_stress_data.call_count == 2


# -- respiration, température ---------------------------------------------------------------------


async def test_respiration_values(tools: dict) -> None:
    result = await tools["garmin_get_respiration"]()

    assert [result[k] for k in ("avg_sleep", "avg_waking", "min", "max", "latest")] == [13, 15, 9, 22, 14.0]


async def test_skin_temperature_zero_is_a_measure(tools: dict) -> None:
    result = await tools["garmin_get_skin_temperature"]()

    assert (result["status"], result["deviation_c"]) == ("ok", 0.0)


async def test_skin_temperature_first_nights(tools: dict, g: MagicMock) -> None:
    del g.get_sleep_data.return_value["avgSkinTempDeviationC"]

    result = await tools["garmin_get_skin_temperature"]()

    assert (result["status"], result["deviation_c"], result["calibration_days"]) == ("no_data", None, 5)


# -- tendances ------------------------------------------------------------------------------------


async def test_trends_averages_and_valid_days(tools: dict, g: MagicMock) -> None:
    result = await tools["garmin_get_recovery_trends"]()

    assert result["status"] == "ok"
    assert (result["start_date"], result["end_date"]) == ("2026-09-20", "2026-10-17")
    assert len(result["daily"]) == 28
    assert result["daily"][-1] == {
        "date": "2026-10-17", "hrv_ms": 70, "resting_hr": 46, "sleep_minutes": 450, "sleep_score": 80,
    }
    assert result["daily"][-2]["resting_hr"] is None
    assert result["averages"]["hrv_ms"]["avg_7d"] == {"value": 65.0, "valid_days": 2}
    assert result["averages"]["resting_hr"]["avg_7d"] == {"value": 46.0, "valid_days": 1}
    assert result["averages"]["resting_hr"]["avg_28d"] == {"value": 48.0, "valid_days": 2}
    assert g.connectapi.call_count == 3


async def test_trends_short_window_keeps_28_day_average(tools: dict) -> None:
    result = await tools["garmin_get_recovery_trends"](days=3)

    assert len(result["daily"]) == 3 and result["start_date"] == "2026-10-15"
    assert result["averages"]["resting_hr"]["avg_28d"]["valid_days"] == 2


async def test_trends_sleep_read_by_28_day_chunks(tools: dict, g: MagicMock) -> None:
    await tools["garmin_get_recovery_trends"](days=90)

    spans = [c.args[0].split("/")[-2:] for c in g.connectapi.call_args_list if "/stats/sleep/" in c.args[0]]
    assert len(spans) == 4 and spans[-1][1] == "2026-10-17"
    assert all((date.fromisoformat(b) - date.fromisoformat(a)).days <= 27 for a, b in spans)


async def test_trends_partial_failure_is_visible_and_not_cached(tools: dict, g: MagicMock) -> None:
    def api(path: str, params=None):
        if "/hrv/" in path:
            raise GarminConnectConnectionError("HTTP 500")
        return range_api(path, params)

    g.connectapi.side_effect = api
    result = await tools["garmin_get_recovery_trends"]()

    assert result["status"] == "ok"
    assert set(result["metrics_in_error"]) == {"hrv_ms"}
    assert result["averages"]["hrv_ms"] is None
    g.connectapi.side_effect = range_api
    assert (await tools["garmin_get_recovery_trends"]())["metrics_in_error"] == {}


async def test_trends_failure_without_values_is_an_error(tools: dict, g: MagicMock) -> None:
    def api(path: str, params=None):
        if "/hrv/" in path:
            raise GarminConnectConnectionError("HTTP 500")
        return {}

    g.connectapi.side_effect = api
    assert (await tools["garmin_get_recovery_trends"]())["error_type"] == "network"


async def test_trends_auth_error_and_no_data(tools: dict, g: MagicMock) -> None:
    g.connectapi.side_effect = GarminConnectAuthenticationError("401")
    assert (await tools["garmin_get_recovery_trends"]())["error_type"] == "auth"

    _set(g.connectapi, {})
    result = await tools["garmin_get_recovery_trends"]()
    assert (result["status"], result["availability"]) == ("no_data", "empty")
    assert result["averages"]["hrv_ms"]["avg_28d"] == {"value": None, "valid_days": 0}


@pytest.mark.parametrize("kwargs", [{"end_date": "hier"}, {"days": 0}, {"days": 91}])
async def test_trends_invalid_input(tools: dict, kwargs: dict) -> None:
    assert (await tools["garmin_get_recovery_trends"](**kwargs))["error_type"] == "invalid_input"


# -- snapshot et synchronisation --------------------------------------------------------------------


async def test_snapshot_has_recovery_blocks(tools: dict) -> None:
    result = await tools["garmin_get_daily_snapshot"]()

    for name in SNAPSHOT_BLOCKS:
        assert result["data_availability"][name] == "ok", name
    assert result["hrv"]["last_night_avg_ms"] == 70


async def test_snapshot_isolates_recovery_failures(tools: dict, g: MagicMock) -> None:
    g.connectapi.side_effect = GarminConnectConnectionError("HTTP 500")
    g.get_hrv_data.return_value = {}

    result = await tools["garmin_get_daily_snapshot"]()

    assert result["status"] == "ok"
    assert result["blocks_in_error"] == ["health_status"]
    assert result["blocks_no_data"] == ["hrv"]
    assert result["health_status"]["error_type"] == "network"
    assert result["stress"]["status"] == "ok"


async def test_snapshot_reports_stress_durations_failure(tools: dict, g: MagicMock) -> None:
    g.get_user_summary.side_effect = GarminConnectConnectionError("timeout")

    result = await tools["garmin_get_daily_snapshot"]()

    assert result["stress"]["durations_status"] == "error"


async def test_sync_drops_todays_recovery_cache(tools: dict, g: MagicMock) -> None:
    await tools["garmin_get_hrv"]()
    await tools["garmin_get_hrv"](date="2026-10-16")
    assert (await tools["garmin_sync"]())["status"] == "ok"
    await tools["garmin_get_hrv"]()
    await tools["garmin_get_hrv"](date="2026-10-16")

    assert g.get_hrv_data.call_count == 3  # relu pour aujourd'hui, toujours en cache pour hier
