"""배치 알림 채널과 방 배치 장애 정책. 구조화 로그를 남기고 설정된 Slack 또는 Discord 웹훅으로 보낸다.

Airflow 자신이 죽은 경우는 이 코드로 감지할 수 없다 — 그건 외부 헬스체크(인프라 이슈) 몫.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from airflow.sdk import Variable

from haruharu_batch import BatchExecutionFailed, five_minute_bucket_for

log = logging.getLogger("haruharu.alerts")


def _field(obj: Any, *names: str) -> Any:
    """dag_run 이 객체(태스크 컨텍스트)일 수도, dict(데드라인 콜백 컨텍스트)일 수도 있어 둘 다 읽는다."""
    for name in names:
        if isinstance(obj, dict) and obj.get(name) is not None:
            return obj[name]
        if hasattr(obj, name) and getattr(obj, name) is not None:
            return getattr(obj, name)
    return None


# 이름은 역사적으로 SLACK 이지만 값은 Slack 또는 Discord Incoming Webhook URL 어느 쪽이든 된다(#411).
# 시크릿 키·태스크 정의·compose 를 안 건드리려고 이름은 유지하고, URL 로 대상을 판별한다.
SLACK_WEBHOOK_ENV = "HARUHARU_ALERT_SLACK_WEBHOOK_URL"
DISCORD_HOSTS = ("discord.com", "discordapp.com")   # 서브도메인(ptb./canary.) 포함 — 접미사로 비교
DISCORD_MAX_CONTENT = 2000  # Discord 메시지 본문 상한
_TRUNCATED_TAIL = "\n…(truncated)```"
# 알림(로그·Slack)에 싣는 필드 화이트리스트. 예외 원문·exit_message 같은 자유 텍스트는 아예 싣지 않는다 —
# 상세는 Airflow 태스크 로그에 이미 있고, 여기 실으면 PII·내부정보가 구조화 로그와 외부 SaaS 로 복제된다.
ALERT_FIELDS = ("event", "dag_id", "run_id", "run_state", "failed_task", "deadline_time", "deadline_minutes",
                "outage_minutes", "bucket", "attempt", "execution_id", "batch_status", "failed_room_count",
                "transition_room_ids", "resolve_room_ids", "previous_event")
DEADLINE_INCLUDE_BACKFILL_ENV = "HARUHARU_ALERT_DEADLINE_INCLUDE_BACKFILL"
# 최초 장애는 즉시 알리고 같은 장애의 반복 통지만 제한한다.
RECONCILE_ALERT_PERIOD_ENV = "HARUHARU_RECONCILE_ALERT_PERIOD_MINUTES"


def should_alert_deadline(dag_run: Any, include_backfill: bool | None = None) -> bool:
    """백필 실행은 기본적으로 데드라인 알림에서 제외한다.

    데드라인 = logical_date + N분 인데 백필은 과거 날짜를 지금 돌리므로 생성 즉시 '초과'가 된다 — 운영 이상이 아니라
    구조적 결과다. 감시 대상은 스케줄 실행(04:00 KST)이다. 로컬 실험용으로 환경변수로 포함시킬 수 있다.
    """
    if include_backfill is None:
        include_backfill = os.environ.get(DEADLINE_INCLUDE_BACKFILL_ENV, "false").strip().lower() == "true"
    run_type = _field(dag_run, "run_type")
    return include_backfill or run_type != "backfill"


def webhook_kind(url: str) -> str:
    """'discord' | 'slack'.

    호스트명을 파싱해 판별한다(부분 문자열 매칭은 `notdiscord.com`·쿼리스트링·대문자 호스트를 오판한다).
    Discord 네이티브 웹훅(`/api/webhooks/{id}/{token}`)만 'discord'. Discord 의 Slack 호환 엔드포인트(`.../slack`)는
    Slack 형식(text)을 받으므로 'slack' 으로 둔다. 그 외(hooks.slack.com 등)는 전부 Slack 형식.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "slack"
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    is_discord_host = any(host == h or host.endswith("." + h) for h in DISCORD_HOSTS)
    if is_discord_host and "/api/webhooks/" in path and not path.endswith(("/slack", "/github")):
        return "discord"
    return "slack"


def _webhook_body(kind: str, text: str) -> dict[str, str]:
    if kind == "discord":
        return {"content": _truncate_keeping_fence(text, DISCORD_MAX_CONTENT)}
    return {"text": text}


def _truncate_keeping_fence(text: str, limit: int) -> str:
    """상한을 넘으면 잘라내되, 잘렸음을 표시하고 코드 펜스(```)를 닫아 Discord 렌더링이 깨지지 않게 한다."""
    if len(text) <= limit:
        return text
    return text[: limit - len(_TRUNCATED_TAIL)] + _TRUNCATED_TAIL


def _post_webhook(text: str) -> str | None:
    """전송했으면 채널 종류('discord'/'slack'), 미설정·실패면 None. URL 은 절대 로그에 남기지 않는다."""
    url = os.environ.get(SLACK_WEBHOOK_ENV, "").strip()
    if not url:
        return None
    import requests  # 콜백은 triggerer/worker 어디서든 돌 수 있어 지연 import

    kind = webhook_kind(url)
    try:
        requests.post(url, json=_webhook_body(kind, text), timeout=10).raise_for_status()
        return kind
    except Exception as e:  # noqa: BLE001 — 알림 실패가 원래 실패를 가리면 안 된다
        # 예외 메시지에 웹훅 URL(그 자체가 자격증명)이 실릴 수 있어 타입만 남긴다.
        log.warning("%s 알림 전송 실패: %s", kind, type(e).__name__)
        return None


def notify(event: str, **fields: Any) -> bool:
    """구조화 로그 1줄(항상) + 웹훅(선택, Slack/Discord). ALERT_FIELDS 밖의 필드는 버린다(로그에도 안 남긴다).

    웹훅이 설정됐지만 전달하지 못했을 때만 False를 반환한다.
    """
    dropped = sorted(k for k in fields if k not in ALERT_FIELDS)
    payload = {"event": event, **{k: (str(v) if v is not None else None) for k, v in fields.items() if k in ALERT_FIELDS}}
    line = json.dumps(payload, ensure_ascii=False)
    if event == "ROOM_RECONCILE_RECOVERED":
        log.info(line)
    else:
        log.error(line)
    if dropped:
        log.debug("알림에서 제외한 필드(화이트리스트 밖): %s", dropped)
    title = ROOM_ALERT_TITLES.get(event, event)
    sent = _post_webhook(f"[haruharu-airflow] {title}\n```{line}```")
    configured = bool(os.environ.get(SLACK_WEBHOOK_ENV, "").strip())
    log.info("알림 채널: webhook=%s", sent or ("failed" if configured else "skipped(no webhook)"))
    return bool(sent) or not configured


def dag_failed(context: dict[str, Any]) -> None:
    """DAG 레벨 on_failure_callback — 재시도를 다 소진하고 DAG Run 이 실패로 확정될 때 1회 (dag-processor 에서 실행)."""
    dag_run = context.get("dag_run")
    ti = context.get("task_instance")
    # 예외 원문은 싣지 않는다 — 태스크 로그에 스택트레이스가 이미 있다. 여기선 "어느 run 의 어느 태스크" 만.
    notify(
        "NOTIFICATION_CLEANUP_DAG_FAILED",
        dag_id=_field(dag_run, "dag_id"),
        run_id=_field(dag_run, "run_id", "dag_run_id"),
        failed_task=_field(ti, "task_id"),
    )


async def deadline_missed(**kwargs: Any) -> None:
    """DeadlineAlert AsyncCallback — triggerer 에서 실행된다. 데드라인 시각이 지났는데 DAG Run 이 안 끝난 경우.

    kwargs["context"]["dag_run"] 은 dict 다(Airflow 가 직렬화해 넘긴다). deadline_time 도 함께 넘어온다.
    """
    context = kwargs.get("context") or {}
    dag_run = context.get("dag_run") if isinstance(context, dict) else None
    deadline = context.get("deadline") if isinstance(context, dict) else None
    if not should_alert_deadline(dag_run):
        log.info("백필 실행의 데드라인 초과는 알리지 않는다: run_id=%s", _field(dag_run, "dag_run_id", "run_id"))
        return
    # triggerer 는 단일 이벤트 루프다. 동기 HTTP(requests)로 루프를 막지 않도록 스레드로 내린다.
    await asyncio.to_thread(
        notify,
        "NOTIFICATION_CLEANUP_DEADLINE_MISSED",
        dag_id=kwargs.get("dag_id") or _field(dag_run, "dag_id"),
        run_id=_field(dag_run, "dag_run_id", "run_id"),
        run_state=_field(dag_run, "state"),
        deadline_time=_field(deadline, "deadline_time"),
        deadline_minutes=kwargs.get("deadline_minutes"),
    )


ROOM_INCIDENT_KEY = "haruharu_room_reconcile_incident"
ROOM_SAMPLE_LIMIT = 10
ROOM_ALERT_TITLES = {
    "ROOM_RECONCILE_START_FAILED": "방 배치 요청 실패 · 앱 대체 실행 여부 확인",
    "ROOM_RECONCILE_POLL_FAILED": "방 배치 상태 조회 실패 · 실행 이력 확인",
    "ROOM_RECONCILE_JOB_FAILED": "방 배치 실행 실패 · 실행 ID로 원인 확인",
    "ROOM_RECONCILE_PARTIAL_FAILED": "방 배치 부분 실패 · 상태 전이(transition)와 최종 선택(resolve) 확인",
    "ROOM_RECONCILE_RECOVERED": "방 배치 정상화 · 이전에 실패한 방의 매칭 결과는 별도 확인",
}


def _reminder_seconds() -> int:
    try:
        minutes = int(os.environ.get(RECONCILE_ALERT_PERIOD_ENV, "30"))
        if minutes > 0:
            return minutes * 60
    except ValueError:
        pass
    log.warning("유효하지 않은 방 배치 재알림 주기 — 기본 30분 적용")
    return 1800


def _observe(context: dict[str, Any], event: str | None, *, targets: dict | None = None, **fields: Any) -> None:
    """정기 실행은 max_active_runs=1로 직렬화된다. 수동 실행·백필은 정기 장애를 열거나 닫지 않는다."""
    run = context.get("dag_run")
    run_type = _field(run, "run_type")
    scheduled = getattr(run_type, "value", run_type) == "scheduled"
    at = _field(run, "run_after") or context.get("data_interval_end") or context.get("logical_date")
    if isinstance(at, datetime):
        fields["bucket"] = five_minute_bucket_for(at)
    fields.update(dag_id=_field(run, "dag_id"), run_id=_field(run, "run_id", "dag_run_id"))
    if not scheduled:
        if event:
            notify(event, **fields)
        return

    # 이전 태스크의 성공만으로는 부분 실패 여부를 알 수 없다. 프로세스 교체 후에도 마지막 통지를 기억한다.
    started = _field(run, "start_date") or at or datetime.now(timezone.utc)
    now = int(started.timestamp())
    try:
        previous = Variable.get(ROOM_INCIDENT_KEY, default=None, deserialize_json=True) or {}
        since = int(previous.get("since", now))
        last_sent = int(previous.get("last_sent", 0))
        previous_event = previous.get("event")
    except Exception as exc:  # 상태를 읽지 못해도 실패 자체는 알린다.
        log.warning("방 배치 알림 상태 조회 실패: %s", type(exc).__name__)
        if event:
            notify(event, **fields)
        return

    fields["outage_minutes"] = max(0, (now - since) // 60)
    if event is None:
        if not previous_event:
            return
        event = "ROOM_RECONCILE_RECOVERED"
        fields["previous_event"] = previous_event
        next_state = {}
    else:
        same = previous_event == event and previous.get("targets") == targets
        if same and now - last_sent < _reminder_seconds():
            log.info("방 배치 동일 장애 재알림 대기: event=%s run_id=%s", event, fields["run_id"])
            return
        next_state = {"event": event, "targets": targets, "since": since, "last_sent": now}

    # 웹훅 실패 시 다음 관측에서 다시 시도한다. 알림 문제로 성공한 배치를 실패시키지 않는다.
    if notify(event, **fields):
        try:
            Variable.set(ROOM_INCIDENT_KEY, next_state, serialize_json=True)
        except Exception as exc:
            log.warning("방 배치 알림 상태 저장 실패: %s", type(exc).__name__)


def room_reconcile_task_failed(context: dict[str, Any]) -> None:
    """재시도 중에는 실행되지 않는 태스크 최종 실패 콜백."""
    ti = context.get("task_instance")
    task = _field(ti, "task_id")
    error = context.get("exception")
    fields: dict[str, Any] = {"failed_task": task, "attempt": _field(ti, "try_number")}
    if isinstance(error, BatchExecutionFailed):
        event = "ROOM_RECONCILE_JOB_FAILED"
        fields.update(execution_id=error.execution_id, batch_status=error.status)
    elif task == "start_job":
        event = "ROOM_RECONCILE_START_FAILED"
    else:
        event = "ROOM_RECONCILE_POLL_FAILED"
        try:
            fields["execution_id"] = ti.xcom_pull(task_ids="start_job")
        except Exception as exc:
            log.warning("방 배치 실행 ID 조회 실패: %s", type(exc).__name__)
    _observe(context, event, **fields)


def _room_ids(values: Any) -> list[int]:
    if not isinstance(values, list) or any(type(i) is not int or i <= 0 for i in values):
        raise ValueError("invalid room ids")
    return sorted(set(values))


def room_reconcile_completed(context: dict[str, Any], execution_id: int, failures: dict | None) -> None:
    """COMPLETED여도 일부 방이 실패했으면 장애가 끝나지 않았다."""
    fields = {"execution_id": execution_id, "batch_status": "COMPLETED"}
    try:
        transition = _room_ids(failures["transition"]) if failures is not None else []
        resolve = _room_ids(failures["resolve"]) if failures is not None else []
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("방 배치 부분 실패 내역 해석 실패: %s", type(exc).__name__)
        _observe(context, "ROOM_RECONCILE_POLL_FAILED", **fields)
        return
    if not transition and not resolve:
        _observe(context, None, **fields)
        return
    _observe(context, "ROOM_RECONCILE_PARTIAL_FAILED",
             targets={"transition": transition, "resolve": resolve},
             failed_room_count=len(set(transition).union(resolve)),
             transition_room_ids=transition[:ROOM_SAMPLE_LIMIT],
             resolve_room_ids=resolve[:ROOM_SAMPLE_LIMIT], **fields)
