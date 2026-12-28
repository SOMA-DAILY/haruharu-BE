"""예약 실행 장애는 최초 즉시, 지속 시 주기별 한 번, 전체 정상화 시 한 번 알린다."""
import json
from types import SimpleNamespace

import pytest
from airflow.sdk import Variable
from airflow.sdk.exceptions import AirflowFailException
from airflow.utils.types import DagRunType

import haruharu_alerts as alerts
import haruharu_tasks as tasks
from haruharu_batch import ROOM_RECONCILE_JOB_NAME

START = "ROOM_RECONCILE_START_FAILED"
JOB = "ROOM_RECONCILE_JOB_FAILED"
POLL = "ROOM_RECONCILE_POLL_FAILED"
PARTIAL = "ROOM_RECONCILE_PARTIAL_FAILED"
RECOVERED = "ROOM_RECONCILE_RECOVERED"


def context(minute=0, task="start_job", exception=None, run_type="scheduled"):
    import pendulum
    at = pendulum.datetime(2026, 10, 2, 10, 0, tz="UTC").add(minutes=minute)
    return {
        "dag_run": SimpleNamespace(dag_id="room_reconcile", run_id=f"run-{minute}", run_type=run_type, run_after=at),
        "task_instance": SimpleNamespace(task_id=task, try_number=3, xcom_pull=lambda **kw: 42),
        "logical_date": at, "exception": exception,
    }


@pytest.fixture
def incident(monkeypatch):
    state = {}
    monkeypatch.setattr(Variable, "get", lambda key, **kw: json.loads(state.get(key, "null")))
    monkeypatch.setattr(Variable, "set", lambda key, value, **kw: state.update({key: json.dumps(value)}))
    monkeypatch.delenv(alerts.RECONCILE_ALERT_PERIOD_ENV, raising=False)
    monkeypatch.delenv(alerts.SLACK_WEBHOOK_ENV, raising=False)
    return state


@pytest.fixture
def sent(monkeypatch, incident):
    messages = []
    monkeypatch.setattr(alerts, "notify", lambda event, **fields: messages.append((event, fields)) or True)
    return messages


def fail(minute=0, **kwargs):
    alerts.room_reconcile_task_failed(context(minute, **kwargs))


def complete(minute, failures=None, **kwargs):
    alerts.room_reconcile_completed(context(minute, task="wait_job", **kwargs), 42, failures)


def test_first_failure_is_immediate_and_contains_actionable_coordinates(sent):
    fail(exception=RuntimeError("private"))
    assert len(sent) == 1
    event, fields = sent[0]
    assert event == START and fields["attempt"] == 3 and fields["outage_minutes"] == 0
    assert fields["failed_task"] == "start_job" and fields["run_id"] == "run-0"
    assert fields["bucket"] == "2026-10-02T19:00"
    assert "private" not in str(fields)


@pytest.mark.parametrize("minutes,expected", [
    ([0, 5, 10, 25], [0]),
    (range(0, 121, 5), [0, 30, 60, 90, 120]),
    ([0, 0, 29, 30, 30, 31], [0, 30]),
    ([5, 15, 25, 35, 45, 65], [5, 35, 65]),
    ([5, 47, 50, 91], [5, 47, 91]),
    ([20, 110, 115], [20, 110]),
])
def test_sustained_outage_reminders_even_with_delayed_and_skipped_runs(sent, minutes, expected):
    for minute in minutes:
        fail(minute)
    assert [m["outage_minutes"] for _, m in sent] == [v - expected[0] for v in expected]


def test_custom_period_and_new_incident_after_recovery(sent, monkeypatch):
    monkeypatch.setenv(alerts.RECONCILE_ALERT_PERIOD_ENV, "10")
    complete(0)
    fail(5)
    fail(10)
    fail(15)
    complete(20)
    complete(25)
    fail(30)
    assert [event for event, _ in sent] == [START, START, RECOVERED, START]
    assert sent[2][1]["outage_minutes"] == 15
    assert sent[3][1]["outage_minutes"] == 0


def test_different_causes_notify_without_false_recovery(sent):
    fail()
    fail(5, task="wait_job", exception=AirflowFailException("not authorized"))
    with pytest.raises(AirflowFailException) as exc:
        tasks.interpret_status_response({"data": {"execution_id": 42, "status": "FAILED", "exit_message": "private"}})
    fail(10, task="wait_job", exception=exc.value)
    complete(15, {"transition": [11], "resolve": [11, 12]})
    complete(20, {"transition": [11], "resolve": [12, 11]})
    complete(25, {"transition": [13], "resolve": []})
    complete(30)
    complete(35)
    assert [e for e, _ in sent] == [START, POLL, JOB, PARTIAL, PARTIAL, RECOVERED]
    assert sent[1][1]["execution_id"] == 42
    assert sent[2][1]["execution_id"] == 42 and sent[2][1]["batch_status"] == "FAILED"
    assert sent[3][1]["failed_room_count"] == 2
    assert sent[3][1]["transition_room_ids"] == [11] and sent[3][1]["resolve_room_ids"] == [11, 12]
    assert "private" not in str(sent)


@pytest.mark.parametrize("run_type", ["manual", DagRunType.MANUAL, "backfill"])
def test_non_scheduled_failure_is_immediate_without_resetting_scheduled_incident(sent, run_type):
    fail()
    fail(5, run_type=run_type)
    complete(10, run_type=run_type)
    fail(15)
    complete(20)
    assert [e for e, _ in sent] == [START, START, RECOVERED]


def test_missing_date_or_broken_variable_does_not_hide_failure(sent, monkeypatch):
    import lazy_object_proxy
    ctx = context()
    ctx["dag_run"].run_after = None
    ctx["logical_date"] = lazy_object_proxy.Proxy(lambda: None)
    alerts.room_reconcile_task_failed(ctx)
    def unavailable(*args, **kwargs):
        raise RuntimeError("private")
    monkeypatch.setattr(Variable, "get", unavailable)
    fail(5)
    complete(10)
    assert [e for e, _ in sent] == [START, START]


def test_failed_delivery_does_not_suppress_next_attempt(incident, monkeypatch):
    monkeypatch.setenv(alerts.SLACK_WEBHOOK_ENV, "http://sink/hook")
    calls = []
    def deliver(url, json, timeout):
        calls.append(json["text"])
        if len(calls) in (1, 3):
            raise OSError("webhook unavailable")
        return SimpleNamespace(raise_for_status=lambda: None)
    monkeypatch.setattr("requests.post", deliver)
    fail()
    fail(5)
    fail(10)
    complete(15)
    complete(20)
    complete(25)
    assert [json.loads(m.split("```")[1])["event"] for m in calls] == [START, START, RECOVERED, RECOVERED]


def test_webhook_bounds_room_samples_and_omits_unknown_fields(incident, monkeypatch):
    deliveries = []
    monkeypatch.setattr(alerts, "_post_webhook", lambda text: deliveries.append(text) or "slack")
    complete(0, {"transition": list(range(1, 151)), "resolve": [1, 150], "message": "private"})
    body = json.loads(deliveries[0].split("```")[1])
    assert body["event"] == PARTIAL and int(body["failed_room_count"]) == 150
    assert len(json.loads(body["transition_room_ids"])) == 10
    assert "private" not in deliveries[0]


def test_synchronous_failed_execution_stops_launch_retries(monkeypatch):
    monkeypatch.setattr(tasks, "app_connection", lambda: ("http://test", "test"))
    response = SimpleNamespace(status_code=202, json=lambda: {"data": {"execution_id": 42, "status": "FAILED"}})
    monkeypatch.setattr("requests.post", lambda *args, **kwargs: response)
    with pytest.raises(AirflowFailException, match="FAILED"):
        tasks.start_batch_job(ROOM_RECONCILE_JOB_NAME, "2026-10-02T19:00")


@pytest.mark.parametrize("period", ["bad", "-1", "0"])
def test_invalid_period_uses_default(sent, monkeypatch, period):
    monkeypatch.setenv(alerts.RECONCILE_ALERT_PERIOD_ENV, period)
    fail()
    fail(25)
    fail(30)
    assert len(sent) == 2


def test_failed_state_write_does_not_break_completed_batch(sent, monkeypatch):
    fail()

    def unavailable(*args, **kwargs):
        raise RuntimeError("private")

    monkeypatch.setattr(Variable, "set", unavailable)
    complete(5)
    assert [e for e, _ in sent] == [START, RECOVERED]


def test_malformed_room_ids_cannot_leak_or_trigger_recovery(sent):
    fail()
    complete(5, {"transition": ["private"], "resolve": []})
    assert [e for e, _ in sent] == [START, POLL]
    assert "private" not in str(sent)


def test_failure_without_execution_id_still_notifies(sent):
    ctx = context(task="wait_job")
    ctx["task_instance"].xcom_pull = None
    alerts.room_reconcile_task_failed(ctx)
    assert sent[0][0] == POLL


def test_transient_http_errors_and_running_status_do_not_close_an_incident(sent, monkeypatch):
    fail()
    monkeypatch.setattr(tasks, "app_connection", lambda: ("http://test", "test"))
    results = iter([(503, {}), (200, {"status": "STARTED"}), (200, {"status": "COMPLETED"})])

    def fetch(*args, **kwargs):
        code, data = next(results)
        return SimpleNamespace(status_code=code, json=lambda: {"data": data})

    monkeypatch.setattr("requests.get", fetch)

    def report(data):
        complete(5, data.get("room_failures"))

    assert not tasks.poke_batch_execution(42, on_completed=report).is_done
    assert not tasks.poke_batch_execution(42, on_completed=report).is_done
    assert [e for e, _ in sent] == [START]
    assert tasks.poke_batch_execution(42, on_completed=report).is_done
    assert [e for e, _ in sent] == [START, RECOVERED]


@pytest.mark.parametrize("code", [408, 409, 429, 503])
def test_transient_start_errors_use_the_retry_budget(monkeypatch, code):
    from airflow.sdk.exceptions import AirflowException

    monkeypatch.setattr(tasks, "app_connection", lambda: ("http://test", "test"))
    response = SimpleNamespace(status_code=code, json=lambda: {})
    monkeypatch.setattr("requests.post", lambda *args, **kwargs: response)
    with pytest.raises(AirflowException) as exc:
        tasks.start_batch_job(ROOM_RECONCILE_JOB_NAME, "2026-10-02T19:00")
    assert not isinstance(exc.value, AirflowFailException)


@pytest.mark.parametrize("malformed", [{}, [], {"transition": [], "resolve": ""}, {"transition": [1, True], "resolve": []}])
def test_invalid_failure_summary_does_not_announce_recovery(sent, malformed):
    fail()
    complete(5, malformed)
    assert [e for e, _ in sent] == [START, POLL]
