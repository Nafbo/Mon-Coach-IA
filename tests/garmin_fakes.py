"""Faux compte Garmin réaliste (réponses brutes garminconnect mockées), partagé par les tests
de non-régression et de disponibilité des données."""

from __future__ import annotations

from unittest.mock import MagicMock

from src.garmin_client import GarminClient
from tests.synthetic import interval_run, swim_session, to_garmin_details

TRAINING_RAW = {
    "mostRecentTrainingStatus": {
        "latestTrainingStatusData": {
            "1": {
                "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
                "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 480, "dailyTrainingLoadChronic": 400},
            }
        }
    },
    "mostRecentTrainingLoadBalance": {
        "metricsTrainingLoadBalanceDTOMap": {"1": {"monthlyLoadAerobicLow": 390.0, "monthlyLoadAnaerobic": 45.0}}
    },
}


def _swim_splits_raw() -> dict:
    lengths = [
        {
            "lengthIndex": s["length_idx"],
            "startTimeGMT": f"2026-10-16T18:00:00.0" if i == 0 else None,
            "duration": s["duration_s"],
            "distance": 25.0,
            "averageHR": s["avg_hr"],
            "averageSWOLF": s["swolf"],
            "swimStroke": "FREESTYLE",
        }
        for i, s in enumerate(swim_session())
    ]
    # startTimeGMT absolu pour chaque longueur (le client calcule start_s par différence).
    from datetime import datetime, timedelta

    t0 = datetime(2026, 10, 16, 18, 0, 0)
    for length, s in zip(lengths, swim_session()):
        length["startTimeGMT"] = (t0 + timedelta(seconds=s["start_s"])).strftime("%Y-%m-%dT%H:%M:%S.0")
    return {"lapDTOs": [{"lengthDTOs": lengths}]}

# -- récupération : structure relevée sur un compte réel le 24/12/2026, valeurs inventées --------


def _readiness_raw(timestamp: str, score: int, context: str, *, primary: bool = True, **extra) -> dict:
    return {
        "calendarDate": "2026-10-17",
        "timestamp": timestamp,
        "deviceId": 1 if primary else 2,
        "level": "MODERATE",
        "feedbackShort": "RECOVERY_IN_PROGRESS",
        "score": score,
        "sleepScore": 80,
        "sleepScoreFactorPercent": 75,
        "sleepScoreFactorFeedback": "GOOD",
        "recoveryTime": 900,
        "recoveryTimeFactorPercent": 60,
        "recoveryTimeFactorFeedback": "MODERATE",
        "acwrFactorPercent": 70,
        "acwrFactorFeedback": "GOOD",
        "acuteLoad": 400,
        "stressHistoryFactorPercent": 90,
        "stressHistoryFactorFeedback": "GOOD",
        "hrvFactorPercent": 0,
        "hrvFactorFeedback": "NONE",
        "hrvWeeklyAverage": 511,
        "sleepHistoryFactorPercent": 85,
        "sleepHistoryFactorFeedback": "VERY_GOOD",
        "inputContext": context,
        "primaryActivityTracker": primary,
        **extra,
    }


def _health_raw(kind: str, value, low=0.0, high=0.0, status="ONBOARDING", percentage=0.0) -> dict:
    return {
        "type": kind,
        "value": value,
        "baselineLowerLimit": low,
        "baselineUpperLimit": high,
        "status": status,
        "percentage": percentage,
        "feedbackKey": "X",
    }


def range_api(path: str, params: dict | None = None):
    """Faux `connectapi` : Health Status et lectures par plage de dates."""
    if "/healthstatus/summary/" in path:
        return {
            "calendarDate": path.rsplit("/", 1)[1],
            "updateTimestampUTC": "2026-10-17T06:00:00.123",
            "outliersCount": 1,
            "metrics": [
                _health_raw("HRV", 70.0, 50.0, 65.0, "TEST_STATUS", 12.0),
                _health_raw("HR", 48.0),
                _health_raw("SPO2", None, status="UNKNOWN"),
                _health_raw("SKIN_TEMP_C", 0.0),
                _health_raw("RESPIRATION", 14.2),
                _health_raw("SKIN_TEMP_F", 0.0),
            ],
        }
    if "/hrv/daily/" in path:
        return {"hrvSummaries": [{"calendarDate": "2026-10-16", "lastNightAvg": 60}, {"calendarDate": "2026-10-17", "lastNightAvg": 70}]}
    if "/userstats-service/" in path:
        rows = [{"calendarDate": "2026-10-01", "value": 50.0}, {"calendarDate": "2026-10-16", "value": None}, {"calendarDate": "2026-10-17", "value": 46.0}]
        return {"allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": rows}}}
    if "/stats/sleep/daily/" in path:
        return {"individualStats": [{"calendarDate": "2026-10-17", "values": {"totalSleepTimeInSeconds": 27000, "sleepScore": 80}}]}
    raise AssertionError(f"chemin inattendu : {path}")


def add_recovery(g: MagicMock) -> None:
    g.display_name = "test-user"
    g.get_hrv_data.return_value = {
        "hrvSummary": {
            "calendarDate": "2026-10-17",
            "weeklyAvg": 62,
            "lastNightAvg": 70,
            "lastNight5MinHigh": 95,
            "baseline": {"lowUpper": 48, "balancedLow": 52, "balancedUpper": 75, "markerValue": 0.5},
            "status": "BALANCED",
            "feedbackPhrase": "HRV_BALANCED_1",
            "createTimeStamp": "2026-10-17T05:30:00.385",
        },
        "sleepStartTimestampGMT": "2026-10-16T21:00:00.0",
        "sleepEndTimestampGMT": "2026-10-17T05:00:00.0",
    }
    g.get_training_readiness.return_value = [
        _readiness_raw("2026-10-17T12:00:00.0", 40, "UPDATE_REALTIME_VARIABLES"),
        _readiness_raw("2026-10-17T05:30:00.0", 65, "AFTER_WAKEUP_RESET"),
        _readiness_raw("2026-10-17T17:00:00.0", 55, "AFTER_WAKEUP_RESET", primary=False),
    ]
    g.connectapi.side_effect = range_api
    g.get_stress_data.return_value = {
        "calendarDate": "2026-10-17",
        "avgStressLevel": 25,
        "maxStressLevel": 80,
        "stressValuesArray": [[1760652000000, 20], [1760652180000, 60], [1760652360000, -1], [1760652540000, -2]],
    }
    g.get_respiration_data.return_value = {
        "calendarDate": "2026-10-17",
        "sleepStartTimestampGMT": "2026-10-16T21:00:00.0",
        "sleepEndTimestampGMT": "2026-10-17T05:00:00.0",
        "lowestRespirationValue": 9.0,
        "highestRespirationValue": 22.0,
        "avgWakingRespirationValue": 15.0,
        "avgSleepRespirationValue": 13.0,
        "respirationValuesArray": [[1760652000000, 14.0], [1760652120000, -1.0], [1760652240000, -2.0]],
    }


def healthy_client(tmp_path) -> GarminClient:
    client = GarminClient("a@b.com", "pw", str(tmp_path / "tokenstore"))
    g = client._garmin = MagicMock()
    client._logged_in = True
    g.get_training_status.return_value = TRAINING_RAW
    g.get_body_battery.return_value = [
        {"charged": 60, "drained": 40, "bodyBatteryValuesArray": [[1760652000000, 30], [1760677200000, 88], [1760702400000, 41]]}
    ]
    g.get_user_summary.return_value = {"bodyBatteryAtWakeTime": 85, "lastSyncTimestampGMT": "2026-10-17T05:12:00.0"}
    g.get_max_metrics.return_value = [{"generic": {"vo2MaxValue": 54}}]
    g.get_rhr_day.return_value = {
        "allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": 46, "calendarDate": "2026-10-17"}]}}
    }
    g.get_sleep_data.return_value = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 26000,
            "deepSleepSeconds": 5400,
            "lightSleepSeconds": 14000,
            "remSleepSeconds": 4500,
            "awakeSleepSeconds": 1300,
            "sleepEndTimestampGMT": 1760680800000,
            "sleepScores": {"overall": {"value": 81}},
        }
    }
    g.get_activities.return_value = [
        {
            "activityId": 24737274389,
            "startTimeLocal": "2026-10-15 19:41:12",
            "activityType": {"typeKey": "running"},
            "duration": 2361.9,
            "distance": 6045.3,
            "averageSpeed": 2.56,
            "maxSpeed": 3.4,
            "averageHR": 119,
            "maxHR": 140,
        }
    ]
    g.get_lactate_threshold.return_value = {"speed_and_heart_rate": {"heartRate": 174, "speed": 0.383}, "power": {}}
    g.get_cycling_ftp.return_value = {"functionalThresholdPower": None, "calendarDate": None}
    g.get_weekly_intensity_minutes.return_value = [{"moderateValue": 50, "vigorousValue": 20, "weeklyGoal": 150}]
    g.get_activity_weather.return_value = {
        "temp": 64,
        "apparentTemp": 64,
        "dewPoint": 48,
        "relativeHumidity": 56,
        "windSpeed": 2,
        "windGust": None,
        "windDirectionCompassPoint": "se",
        "weatherStationDTO": {"id": "LFPV", "name": "Villacoublay"},
        "weatherTypeDTO": {"desc": "Fair"},
    }
    g.get_activity.return_value = {
        "summaryDTO": {"startLatitude": 48.80, "startLongitude": 2.17, "directWorkoutFeel": 75, "directWorkoutRpe": 70}
    }
    g.get_activity_details.return_value = to_garmin_details(interval_run())
    g.get_activity_splits.return_value = _swim_splits_raw()
    g.get_device_last_used.return_value = {
        "lastUsedDeviceName": "Forerunner 265",
        "lastUsedDeviceUploadTime": 1760682000000,
    }
    g.get_scheduled_workouts.return_value = {"calendarItems": []}
    add_recovery(g)
    return client
