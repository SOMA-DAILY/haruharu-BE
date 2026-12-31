# Airflow — 하루하루 배치 지휘 (#390, #469)

Apache Airflow 3.3.1 로 Spring Batch 잡을 **지휘**하는 파일럿. Airflow 가 "언제·다시·기한"을 맡고, Spring Batch 가 "실제 실행과 이력"을 맡는다.
첫 대상은 알림함 정리 잡(`notificationCleanupJob`)이다. Airflow 는 [#389 내부 배치 트리거 API](../app/src/main/java/org/son/haruharu/batch/api) 를 호출할 뿐 잡 로직을 모른다.

```text
04:00 KST ──▶ start_job : POST /internal/batch/jobs/notificationCleanupJob/executions {"bucket": "<KST 날짜>"}
                          retries 3 · 지수 백오프(30s→60s→120s, 최대 5m) — API 가 멱등이라 재시도가 안전
           ──▶ wait_job  : GET /internal/batch/executions/{id} 30초 폴링, 10분 상한 (reschedule 모드)
           Deadline     : logical_date(04:00) + 15분 = 04:15 까지 안 끝나면 deadline_missed (triggerer)
           실패         : on_failure_callback → 구조화 로그 + (선택) Slack Webhook
```

## 핵심 계약: `bucket` = Airflow `run_after`(KST 날짜) = Spring Batch 식별 파라미터

| Airflow | Spring Batch |
|---|---|
| DAG Run 의 `run_after` → KST 날짜 (`2026-09-05`) | `JobParameters{bucket=2026-09-05}` → `BATCH_JOB_INSTANCE (JOB_NAME, JOB_KEY)` 유니크 |
| 같은 날짜 재트리거 / HTTP 재시도 | `200 ALREADY_COMPLETED` + 기존 execution_id (잡은 한 번만 돈다) |
| 백필 `airflow backfill create --from-date 9/1 --to-date 9/3` | bucket 9/1·9/2·9/3 JobInstance 3개 생성 |
| 이전 실행 FAILED 인 날짜 재트리거 | `202 RESTARTED` (같은 JobInstance 에 새 JobExecution) |

at-least-once 트리거 + 멱등 잡 = exactly-once 효과.

## 로컬 실행

전제: Docker Desktop, 로컬 Spring 앱(#389 포함)이 `:8080` 에서 `INTERNAL_BATCH_TOKEN` 을 갖고 기동 중.

```bash
cd airflow
cp .env.example .env            # INTERNAL_BATCH_TOKEN 을 앱과 같은 값(32자 이상)으로, FERNET_KEY 생성
docker compose up airflow-init   # 메타DB 마이그레이션 + airflow/airflow 계정
docker compose up -d             # apiserver(:8081) · scheduler · dag-processor · triggerer
open http://localhost:8081       # airflow / airflow
```

DAG 는 생성 시 일시정지 상태다. UI 토글 또는 `docker compose exec airflow-scheduler airflow dags unpause notification_cleanup`.
unpause 하면 `catchup=False` 라도 **가장 최근 스케줄 구간 1개**는 즉시 생성된다(Airflow 기본 동작).

### 자주 쓰는 명령

```bash
# 수동 트리거 (logical_date 없음 → run_after = 지금 → bucket = 오늘 KST)
docker compose exec airflow-scheduler airflow dags trigger notification_cleanup
# 백필 (DAG 당 backfill 하나만 동시에 가능). --max-active-runs 1 을 권장하지만, 실제 직렬화는 Pool 이 강제한다(아래).
docker compose exec airflow-scheduler airflow backfill create --dag-id notification_cleanup \
  --from-date 2026-09-01T00:00:00+09:00 --to-date 2026-09-03T23:59:00+09:00 --reprocess-behavior completed --max-active-runs 1
# 테스트 (컨테이너 안에서 실행 — Airflow 의존성이 이미 있다)
docker compose run --rm --no-deps airflow-cli bash -c "pip install -q pytest && cd /opt/airflow && pytest -q tests"
# 로그
docker compose logs -f airflow-triggerer          # 데드라인 콜백
ls logs/dag_processor/<date>/dags-folder/         # DAG 실패 콜백(on_failure_callback 은 dag-processor 에서 실행)
ls logs/dag_id=notification_cleanup/run_id=*/     # 태스크 로그
```

REST API(v2)는 `POST /auth/token {username,password}` 로 JWT 를 받아 `Authorization: Bearer` 로 호출한다.
수동 트리거 `POST /api/v2/dags/{dag_id}/dagRuns` 는 body 에 `"logical_date": null` 이 필요하다.

> **로컬 전용 compose 다.** apiserver 는 `127.0.0.1:8081` 에만 바인딩되고 기본 계정은 `airflow/airflow` 다. `host.docker.internal` 로 호스트 전체에
> 닿으므로 신뢰된 개발 머신 밖(공유 VM·클라우드)에서 그대로 띄우지 않는다. JWT 시크릿은 `.env` 필수(없으면 기동 실패).

## 환경변수 (`.env.example`)

| 변수 | 용도 |
|---|---|
| `INTERNAL_BATCH_TOKEN` | 앱의 X-Internal-Token 과 같은 값. Connection `haruharu_app` 의 password 로 주입(`AIRFLOW_CONN_HARUHARU_APP`) |
| `HARUHARU_APP_BASE_URL` | 로컬은 `http://host.docker.internal:8080`. ECS 에선 Service Connect 주소 |
| `AIRFLOW__API_AUTH__JWT_SECRET` | Airflow 세션 JWT 서명 키. 필수 |
| `HARUHARU_ALERT_SLACK_WEBHOOK_URL` | 비우면 알림은 로그로만. **Slack 또는 Discord** Incoming Webhook URL — URL 로 판별해 본문 형식(`text` / `content`, Discord 2000자)을 맞춘다(#411). 필드 화이트리스트만 전송(예외 원문·exit_message 는 싣지 않는다) |
| `HARUHARU_CLEANUP_DEADLINE_MINUTES` | 데드라인(기본 15). 로컬 실험 시 1~2 |
| `HARUHARU_ALERT_DEADLINE_INCLUDE_BACKFILL` | 기본 false. 백필 실행의 데드라인 초과(구조적으로 항상 초과)를 알릴지 |
| `HARUHARU_RECONCILE_ALERT_PERIOD_MINUTES` | `room_reconcile` 동일 장애 재알림 간격(분). 최초 알림은 즉시 발송하며 기본값은 30분이다. 양의 정수가 아니면 기본값을 쓴다. |

## 알림은 어디까지 Airflow 가 하나

| 상황 | 감지 주체 |
|---|---|
| 태스크 실패(재시도 소진), DAG Run 실패 | Airflow `on_failure_callback` → `haruharu_alerts.dag_failed` → 로그 + Slack/Discord 웹훅 |
| 04:15 까지 미완료 | Airflow Deadline Alert → `haruharu_alerts.deadline_missed` (triggerer) |
| `room_reconcile` 태스크 실패(재시도 소진) | 태스크 최종 실패 콜백에서 즉시 통지하고 같은 장애가 지속되면 주기적으로 알린다. |
| `room_reconcile` 완료 | `wait_job`에서 단계별 실패 방을 확인하고 부분 실패 또는 배치 정상화를 알린다. |
| **Airflow 스케줄러/triggerer 자체가 죽음** | Airflow 는 못 알린다. ECS 헬스체크(`/api/v2/monitor/health`) + CloudWatch, 또는 Datadog 로그 부재 감지 — 인프라 이슈 |

"감시자를 감시하는 건 한 단계 바깥에 둔다."

## 설계 메모 · 함정 (Airflow 3.3.1 기준)

- **Deadline 참조는 `DAGRUN_LOGICAL_DATE`.** SLA 마이그레이션 가이드가 `sla=` 를 여기에 대응시키고, "04:15 까지" 의미 그대로다.
  `DAGRUN_QUEUED_AT` 은 태스크 clear 시 Airflow 내부 재계산(`_recalculate_dagrun_queued_at_deadlines`)이 `interval` 을 dict 로 받아
  `TypeError` 로 죽는다(3.3.1). 수동 실행은 `logical_date` 가 None 이라 데드라인이 붙지 않는다 — 감시 대상은 스케줄 실행이다.
- **triggerer 는 `dags/` 를 import 경로에 올리지 않는다.** Deadline `AsyncCallback` 은 dotted path 로 import 되므로 `PYTHONPATH=/opt/airflow/dags` 를 준다(compose·Dockerfile).
- **Task SDK 의 `RuntimeTaskInstance` 에는 `.log` 가 없다.** 모듈 로거(`logging.getLogger(__name__)`)를 쓰면 태스크 로그로 흘러간다.
- **`dags/` 의 공용 모듈은 `.airflowignore`** 에 넣어 dag-processor 가 DAG 파일로 파싱하지 않게 한다.
- **DagBag 테스트는 `dagbag.dags[...]`** 로 읽는다. `get_dag()` 은 메타DB 를 조회한다.
- **동기 실행 API** 라 `start_job` 응답에 이미 COMPLETED 가 실려 있다. `wait_job` 은 지금은 1회 poke 로 끝나지만 비동기 전환 시 그대로 폴링한다.
- 백필은 DAG 당 하나만 동시에 돈다(`AlreadyRunningBackfill`). 그러나 **한 백필 안의 여러 날짜는 기본 10개까지 동시에 돈다** — DAG 의
  `max_active_runs=1` 은 백필에 적용되지 않는다. 그래서 `start_job` 에 슬롯 1 짜리 **Pool `haruharu_batch_trigger`** 를 걸어 어떤 경로로
  만들어진 run 이든 트리거는 한 번에 하나만 나가게 강제한다. Pool 은 `airflow-init` 이 만든다(운영 부트스트랩에도 필요 — 없으면 태스크가 scheduled 에 멈춘다).
- `wait_job` 의 조회 실패는 '아직 모름' 이다: 연결 오류·5xx·429·깨진 200 본문은 다음 poke 로 넘기고(10분 상한), 400/401/403/404 만 즉시 실패.
- `start_job` 의 200/202 응답이 깨져 있으면(execution_id 없음) 재시도한다 — 서버는 이미 잡을 시작했을 수 있고, 멱등 재호출이 ID 를 돌려준다.
- 데드라인 콜백은 triggerer 이벤트 루프에서 돈다. 동기 HTTP 는 `asyncio.to_thread` 로 내려 루프를 막지 않는다.
- 시크릿 스코프: 배치 토큰(Connection)은 태스크를 실행하는 scheduler(LocalExecutor)에만, Slack 웹훅은 콜백을 실행하는 dag-processor·triggerer·scheduler(`room_reconcile` 태스크 콜백, #469)에만 주입한다. `.env` 는 compose 치환에만 쓰고 컨테이너에 통째로 넣지 않는다.

## 두 번째 DAG: `room_reconcile` (#469)

방 status 전이 + 최종선택 동시공개 resolve 잡(`roomReconcileJob`, #466)을 5분마다 트리거한다.

```text
매 5분(KST) ──▶ start_job : POST .../jobs/roomReconcileJob/executions {"bucket": "2026-10-02T14:05"}  (HTTP 20s, retries 2, 대기 상한 30s)
             ──▶ wait_job  : GET .../executions/{id} 15초 폴링(HTTP 10s), 90초 상한 (reschedule)
             최종 실패     → 요청 실패, 실행 실패, 상태 조회 실패를 구분해 알림
             완료          → 부분 실패 확인, 정상화 시 복구 알림 1회
```

| 항목 | `notification_cleanup` | `room_reconcile` |
|---|---|---|
| 주기 | 매일 04:00 | 매 5분 |
| bucket | KST 날짜 `yyyy-MM-dd` (`bucket_for`) | KST 5분 내림 `yyyy-MM-ddTHH:mm` (`five_minute_bucket_for`) |
| 앱 `@Scheduled` 런처 | **끔** (`NOTIFICATION_CLEANUP_SCHEDULER_ENABLED=false`) | **켜 둠** (`ROOM_RECONCILE_ENABLED=true`, 45초 `*/5`) — 폴백 |
| 실패 알림 | DAG 콜백, run 마다 | 최초 즉시, 같은 장애가 계속되면 기본 30분마다 1건 |
| 데드라인 | logical_date + 15분 | 없음 — 배치 HTTP 요청과 재시도·폴링 예산 ≤ 4분(시도 3×20s + 대기 2×30s + 센서 90s + poke 10s = 220s)을 테스트로 고정 |
| 백필 | 의미 있음(날짜별 정리) | 의미 없음(잡은 실제 시각으로 reconcile) — `catchup=False` |

**앱 cron 을 끄지 않는 이유.** 이 잡은 매칭 성사(MatchResult·DIRECT 채팅·성사 푸시)를 포함한다. 앱 cron 을 끄면 Airflow 장애가 곧
매칭 중단인데 Airflow 생존 감시는 아직 없다. 두 경로는 **같은 bucket 문자열**을 쓰므로 `BATCH_JOB_INSTANCE (JOB_NAME, JOB_KEY)` 유니크로
구간당 한 번만 실행된다. Airflow 가 정각 직후, 앱이 45초에 발화하니 평소엔 Airflow 가 실행하고 앱은 `ALREADY_COMPLETED` 로 스킵한다.
bucket 문자열이 한 글자라도 다르면 별개 JobInstance 가 되어 같은 구간이 두 번 돈다 — 그래서 양쪽 테스트가 같은 시각·같은 문자열을 고정한다
(`RoomReconcileJobLauncherTest` ↔ `TestFiveMinuteBucketFor`).

### 방 배치 운영 알림 (#566)

`HARUHARU_ALERT_SLACK_WEBHOOK_URL`이 있으면 Slack 또는 Discord로 보낸다. 미설정 시 구조화 로그만 남긴다.
알림의 `run_id`는 Airflow 실행, `execution_id`는 Spring Batch 실행을 가리킨다. `bucket`은 KST 5분 구간이다.

| 이벤트 | 발송 시점과 운영자 확인 사항 |
|---|---|
| `ROOM_RECONCILE_START_FAILED` | 연결 오류, HTTP 408·409·429·5xx 등은 최초 포함 최대 3회 요청한다. 최종 실패 시 바로 알린다. 인증 오류 등 재시도할 수 없는 요청은 첫 실패에 알린다. 앱 스케줄러가 처리했을 수 있으므로 해당 구간의 실행 이력을 확인한다. |
| `ROOM_RECONCILE_JOB_FAILED` | 시작 응답 또는 상태 조회에서 `FAILED` 등 실패 종료가 확인되면 바로 알린다. 실행 ID로 원인을 확인한 후 재시작 가능 여부를 판단한다. |
| `ROOM_RECONCILE_POLL_FAILED` | 상태 조회 거부·센서 시간 초과·부분 실패 응답 형식 오류로 결과를 확인할 수 없다. 실행 이력부터 대조한다. |
| `ROOM_RECONCILE_PARTIAL_FAILED` | 잡은 `COMPLETED`지만 일부 방에서 상태 전이나 최종 선택 확정이 실패했다. 중복을 뺀 실패 방 수와 단계별 방 ID를 최대 10개씩 보낸다. 전체 목록은 내부 `GET /internal/batch/executions/{id}`의 `data.room_failures.transition`과 `resolve`에서 조회한다. |
| `ROOM_RECONCILE_RECOVERED` | 장애 이후 부분 실패가 없는 정기 실행이 처음 완료됐을 때 한 번 보낸다. 이전에 실패한 방의 매칭 결과는 별도로 확인한다. 이미 완료한 구간을 재요청하면 기존 실행을 반환한다. |

**재알림 기준**  정기 실행은 `max_active_runs=1`로 직렬화하고 Airflow Variable `haruharu_room_reconcile_incident`에
장애 시작 시각, 마지막 통지 시각, 장애 유형과 단계별 실패 방 ID를 기록한다. 별도 초기화는 필요 없다.
같은 유형과 같은 대상이면 마지막 통지 실행부터 30분 이상 지난 첫 실행에만 다시 알린다.
예를 들어 14시 5분에 처음 실패했다면 즉시 알리고, 계속 실패할 때 14시 35분에 다시 알린다.
장애 유형이나 실패 대상이 바뀌면 바로 알린다. 수동 실행·백필은 실패를 즉시 알리고 정기 실행의 장애 상태를 변경하지 않는다.

**운영 범위**  웹훅 실패 시 다음 실행에서 관측한 상태로 다시 통지를 시도한다. 상태 저장소 장애 시 중복 알림이 생길 수 있다.
이 정책은 Airflow가 관측한 실행에 적용된다. Airflow 자체가 중단됐거나 앱에서만 실행된 작업은 별도 감시가 필요하다.
부분 실패 이력은 앱 변경분을 적용한 뒤부터 기록된다. 기존 실행과 정상 실행에는 `room_failures`가 없다.

공통 HTTP 본문(`start_batch_job`·`poke_batch_execution`)과 Pool 은 `haruharu_tasks.py` 로 분리돼 두 DAG 가 공유한다.

## 운영 배포 (dev, #405)

`Dockerfile` 이 `dags/` 를 이미지에 굽는다(Fargate 는 공유 볼륨이 없다). DAG 수정 = PR = `image-build.yml` 이 `haruharu-airflow:{sha,develop}` 푸시 = `deploy-ecs.yml`(dev) 이 태스크 정의 새 리비전 + 롤링 배포.

| 리소스 | 이름 |
|---|---|
| ECS 서비스 / 태스크 정의 | `haruharu-airflow-svc-dev` / `haruharu-airflow-dev` (클러스터 `haruharu`, Fargate ARM64, 1 vCPU / 2 GB) |
| 컨테이너 | `airflow-init`(마이그레이션·UI 유저·Pool, 종료) → `airflow-apiserver`·`airflow-scheduler`·`airflow-dag-processor`·`airflow-triggerer` |
| 메타DB | dev RDS `haruharu-dev-db` 의 데이터베이스 `airflow` (전용 유저) |
| 시크릿 | Secrets Manager `haruharu/airflow-dev` — Connection JSON(`AIRFLOW_CONN_HARUHARU_APP`)·JWT·Fernet·DB URL·UI 비밀번호·(선택) Slack |
| app 호출 경로 | Service Connect 네임스페이스 `haruharu.local` → `http://app-dev.haruharu.local:8080` (VPC 내부) |
| 인터넷 차단 | ALB 443 리스너 우선순위 1: `/internal/*` → 403 고정 응답 (dev·prod 공통) |
| 보안그룹 | `haruharu-ecs-airflow-sg` — 인바운드는 bastion→8080 뿐. app SG 8080·RDS SG 5432 에 소스로 등록 |
| UI 접근 | 공개 안 함. bastion SSH 터널로 태스크 사설 IP:8080 |
| 로그 | CloudWatch `/ecs/haruharu-airflow-dev` (스트림 prefix = 컨테이너명) |

절차·롤백·감시 설정은 `haruharu-infra/airflow-dev-runbook.md`(레포 밖). prod 는 dev 안정 후 별도 이슈.

> **#469 배포 시:** `room_reconcile` 실패 알림은 scheduler 컨테이너에서 나간다. 태스크 정의의 `airflow-scheduler` 컨테이너 secrets 에
> `HARUHARU_ALERT_SLACK_WEBHOOK_URL`(dag-processor·triggerer 와 같은 키)을 추가해야 한다. 없으면 알림은 태스크 로그에만 남는다.
