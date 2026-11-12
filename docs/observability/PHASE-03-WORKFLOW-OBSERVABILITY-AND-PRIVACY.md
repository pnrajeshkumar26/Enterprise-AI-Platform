# Phase 03 — Workflow Instrumentation, Observability and Privacy

**Project:** Enterprise AI Platform
**Roadmap workstream:** Phase 03 — Workflow/agent instrumentation foundation
**Related implementation record:** Phase 16.3 — Workflow Tracing and Metrics
**Working branch:** `feature/enterprise-agentic-platform`
**Last updated:** 12 November 2026
**Environment covered by this record:** Local Windows development environment + Docker Desktop
**Status:** Local implementation and automated validation completed; Runtime API image rebuild and running-container verification deferred to AWS integration.

> **Document relationship:** This consolidated Phase 03 handover incorporates and extends the earlier `PHASE-16.3-WORKFLOW-TRACING-AND-METRICS.md` implementation record. Where the earlier record said Grafana/Tempo visualization or workflow dashboards were still pending, this document records the later local dashboard and alert provisioning evidence. The latest full-suite result in this document supersedes earlier historical test counts.
>
> **Scope boundary:** All implementation and verification described here was performed locally. No AWS EC2 instance, Tesla GPU, remote Kubernetes cluster, remote service, or production environment was modified. Successful inference on the local Windows machine was deliberately deferred because available memory was insufficient. This document is an implementation and handover record, not an AWS deployment runbook.

---

## 1. Executive summary

Phase 03 extends the Enterprise AI Platform's observability foundation from request-level telemetry to workflow-level instrumentation, operational dashboards, alerting, and privacy controls for traces and logs.

The work completed locally includes:

- Workflow-level OpenTelemetry spans for the existing LLM generation path.
- Prometheus counters and histograms for workflow execution, duration, retry attempts, and stage duration.
- Optional GPU metric collection so local development can run without a GPU collector while retaining the default GPU-enabled behavior for the intended AWS environment.
- Trace privacy filtering in Alloy before trace export to Tempo.
- A 34-panel Grafana LLMOps dashboard, including six additional workflow panels.
- Seven provisioned Grafana alert rules, including two new workflow alerts.
- Application logging changes that prevent the TGI and vLLM clients from logging backend URLs or complete backend response bodies.
- A Loki log-processing stage in Alloy to redact common credential and text-payload fields before logs are written to Loki.
- Synthetic log verification showing eight of eight fake sensitive values absent from the Loki entry.
- Full local automated test run: **109 passed, 3 skipped, 0 failed, 3 warnings**.

The application logging code changes have been tested, but the running Runtime API container was not rebuilt because the Windows host had only approximately 0.36–0.5 GB free RAM. The container uses an image-baked application and has no source bind mount. Therefore, the latest TGI/vLLM logging changes are not yet active in that running container. They must be included in the next image build and deployment, planned for the AWS integration stage.

## 2. Objectives and acceptance scope

### 2.1 Objectives

1. Make one LLM generation workflow observable as a parent operation with meaningful child stages.
2. Record workflow outcomes and execution durations in Prometheus.
3. Expose operational workflow behavior in Grafana.
4. Alert on sustained workflow failure rate and workflow latency.
5. Prevent raw exception messages, stack traces, prompts, generated content, and credentials from being unnecessarily retained in traces or logs.
6. Keep local development possible without attempting GPU inference on a memory-constrained Windows machine.
7. Preserve the AWS deployment boundary and defer actual Tesla/GPU validation to AWS.

### 2.2 What is considered complete locally

| Area | Local result |
|---|---|
| Workflow instrumentation and metrics | Implemented and covered by regression tests |
| Trace privacy before Tempo | Applied and verified against a Tempo trace |
| Loki privacy filter | Applied and verified with synthetic log entries |
| Application TGI/vLLM logging changes | Implemented and covered by targeted and full tests |
| Grafana dashboard | Live API confirmed 34 panels |
| Grafana alert provisioning | Live API confirmed seven rules |
| Full Python test suite | 109 passed, 3 skipped, 0 failed |

### 2.3 Explicitly deferred

- Rebuilding the local Runtime API image and recreating its container with the updated client logging code.
- Confirming those client logging changes from the running container's actual Docker logs.
- Successful local model inference and local GPU inference.
- Actual AWS Tesla GPU metrics and inference validation.
- Grafana notification contact-point/routing configuration and end-to-end notification delivery.
- Final operational health re-check of Grafana after it was restarted at the end of the local resource experiment.

---

## 3. Architecture and data flow

Phase 03 uses the existing Runtime API and observability components. It does not introduce a new workflow orchestrator.

### 3.1 Workflow instrumentation and metrics

```text
Client request
     |
     v
FastAPI request span
     |
     v
GenerateService.generate()
     |
     v
workflow.execute (parent span)
     |
     +--> workflow.routing
     |
     +--> workflow.model_validation
     |
     +--> workflow.generation
               |
               +--> workflow.quality_validation
               |
               +--> workflow.retry (conditional)
                         |
                         +--> workflow.quality_validation

     +--> Prometheus workflow metrics
     |
     +--> OpenTelemetry spans --> Alloy --> privacy transform --> Tempo
```

### 3.2 Trace pipeline

```text
Runtime API OTLP receiver
        |
        v
Alloy otelcol.processor.transform "privacy"
        |
        +--> remove exception.message
        +--> remove exception.stacktrace
        +--> clear span status.message
        |
        v
Alloy batch processor
        |
        v
Tempo
```

The trace privacy processor is placed before the batch processor and Tempo exporter. This is a telemetry-ingestion safeguard; it does not globally disable exception handling in the Python application.

### 3.3 Log pipeline

```text
Docker container stdout/stderr
        |
        v
Alloy Docker discovery
        |
        v
Keep only enterprise-runtime-api
        |
        v
loki.process "runtime_api_privacy"
        |
        +--> redact URL user-info credentials
        +--> redact bearer tokens
        +--> redact common credential assignments
        +--> redact prompt/content payload fields
        |
        v
loki.write.local
        |
        v
Loki
```

The current Alloy Docker discovery/relabel configuration intentionally collects logs only from the `enterprise-runtime-api` container. The privacy processor acts on the log line before the writer sends it to Loki.

### 3.4 Metrics and dashboard pipeline

```text
Runtime API /metrics
       |
       v
Prometheus scrape
       |
       +--> Grafana dashboard panels
       |
       +--> Grafana alert rule evaluation
```

### 3.5 Components used locally

| Component | Local container / endpoint | Purpose |
|---|---|---|
| Runtime API | `enterprise-runtime-api`, port 8001 on host | API, workflow instrumentation and Prometheus metrics |
| Alloy | `enterprise-alloy`, host ports 4318 and 12345 | OTLP receive, trace transforms, Docker log collection and redaction |
| Tempo | `enterprise-tempo`, host port 3200 | Trace storage/query |
| Loki | `enterprise-loki`, host port 3100 | Centralized application logs |
| Prometheus | `enterprise-prometheus`, host port 9090 | Metrics scrape and query |
| Grafana | `enterprise-grafana`, host port 3000 | Dashboards and alerting |

All components are connected to the existing external Docker network `enterprise-ai-net`.

---

## 4. Design decisions

### 4.1 Instrument the existing generation workflow

The implementation instruments the existing synchronous `GenerateService` execution path. It does not replace the existing LLM Gateway, routing flow, model registry, or generation clients with a new workflow orchestrator.

### 4.2 Use controlled metric labels

Workflow, stage, status, and retry-reason labels are controlled values. Prompts, generated responses, user identifiers, request IDs, raw exception strings, and other unbounded values must not be added as Prometheus labels.

### 4.3 Distinguish workflow outcomes

The workflow instrumentation distinguishes:

- `success`
- `rejected`
- `failure`
- `timeout`

A capacity rejection is treated as a request failure/rejection outcome but is not counted as an inference failure when no backend was invoked. Retry metrics count corrective retry attempts, not original workflow requests.

### 4.4 Keep GPU telemetry optional in local development

The local Runtime API Compose configuration sets `GPU_METRICS_ENABLED: "false"`. The application setting defaults to `True`, and the gateway skips GPU collection only when the feature is disabled. Optional GPU values are passed to the router, which does not apply GPU pressure when metrics are absent.

This keeps the intended GPU-aware behavior available for the future AWS deployment while allowing local API and telemetry development without DCGM/GPU access.

### 4.5 Privacy is enforced at more than one layer

- Custom workflow spans suppress automatic recording of exception events through the safe span factory.
- Alloy removes sensitive exception fields/status descriptions from traces before Tempo.
- Application client logs no longer include full backend URLs or full response payload objects.
- Alloy applies a defensive log-redaction stage before Loki ingestion.

These controls are complementary. Trace redaction does not automatically sanitize logs, and a Loki log processor does not rewrite data already stored in Loki.

---

## 5. Workflow spans and metrics

### 5.1 Workflow span catalogue

| Span | Purpose |
|---|---|
| `workflow.execute` | Parent span for one complete LLM generation workflow |
| `workflow.routing` | Captures routing decision and outcome |
| `workflow.model_validation` | Captures model-registry validation outcome |
| `workflow.generation` | Captures generation backend operation and outcome |
| `workflow.quality_validation` | Captures response quality-guard validation; may occur again after retry |
| `workflow.retry` | Captures conditional corrective retry, controlled reason, outcome and duration |

The retry span and second quality-validation span are conditional. They are created when the initial response is rejected and corrective generation is attempted.

### 5.2 Workflow metrics

Implemented in `services/runtime-api/app/core/runtime_metrics.py`.

| Metric | Type | Labels | Purpose |
|---|---|---|---|
| `llm_workflow_executions_total` | Counter | `workflow`, `status` | Workflow execution totals by outcome |
| `llm_workflow_duration_seconds` | Histogram | `workflow`, `status` | Full workflow duration |
| `llm_workflow_retries_total` | Counter | `workflow`, `reason`, `status` | Corrective retry attempts by reason/outcome |
| `llm_workflow_stage_duration_seconds` | Histogram | `workflow`, `stage`, `status` | Duration of individual workflow stages |

Controlled workflow value:

- `llm_generation`

Controlled stage values:

- `routing`
- `model_validation`
- `generation`
- `quality_validation`
- `retry`

Current corrective retry reason:

- `quality_guard_rejection`

### 5.3 Implementation behavior

The generation service:

1. Starts `workflow.execute` around the existing generation path.
2. Creates child spans for routing, model validation, and generation.
3. Adds quality-validation spans for the initial and retry responses.
4. Adds a retry span when corrective generation occurs.
5. Measures stage duration using `_observe_workflow_stage()`.
6. Records workflow and retry outcomes for success, rejection, failure, and timeout.
7. Removes a duplicate `_record_routing_metrics()` invocation in the successful generation path.

The safe `_start_workflow_span()` factory restricts names to the expected workflow span catalogue and uses:

```python
record_exception=False
set_status_on_exception=False
```

The application explicitly records controlled status and safe attributes. This protection applies to custom workflow spans created by that factory; it does not globally disable exception recording in automatic FastAPI/Requests instrumentation. Alloy trace filtering provides the additional ingestion-side safeguard.

---

## 6. GPU optional telemetry change

### 6.1 Files involved

- `services/runtime-api/app/core/config.py`
- `services/runtime-api/app/gateway/gateway.py`
- `services/runtime-api/app/routing/multi_signal_router.py`
- `deployment/runtime-api/docker-compose.yml`
- `tests/test_gateway_gpu_signal.py`

### 6.2 Behavior

- Configuration flag: `gpu_metrics_enabled`, default `True`.
- Local Compose override: `GPU_METRICS_ENABLED: "false"`.
- Gateway: GPU resource collection is skipped when the flag is false.
- Router: GPU signals are optional; absent GPU measurements do not contribute GPU pressure to the routing score.
- Regression tests cover the gateway path without GPU collection and explicit model selection without GPU metrics.

### 6.3 Boundary

This is an application-level optionality change only. The local environment did not validate GPU inference or actual NVIDIA/Tesla telemetry. The default remains GPU-enabled for the intended AWS environment, subject to its deployed configuration and validation.

---

## 7. Trace privacy implementation and evidence

### 7.1 Previous observation

A Tempo trace showed that automatic FastAPI/Requests instrumentation could record exception messages and stack traces in span events/status fields. A trace-ingestion privacy processor was therefore added in Alloy rather than suppressing the application instrumentation wholesale.

### 7.2 Alloy trace processor

File: `deployment/observability/tracing/alloy/config.alloy`

The `otelcol.processor.transform "privacy"` processor:

- Deletes `exception.message` from span-event attributes.
- Deletes `exception.stacktrace` from span-event attributes.
- Clears the span status message.

The OTLP receiver forwards traces to this processor, which forwards to the batch processor and Tempo exporter.

### 7.3 Verification

A new failed Runtime API request generated a trace with ID:

```text
95f2d4cb4021dd16ef70e7e5410be02a
```

Tempo returned nine spans. An assertion across all span/event attributes confirmed:

- No exception message present.
- No exception stack trace present.
- No span status message present.

The trace retained useful controlled error types, stage outcomes, and status information. This verified that the filter removed sensitive message/stack details without removing the overall workflow failure signal.

### 7.4 Scope limitation

This is a local trace-ingestion verification in Tempo. It is not evidence that every future instrumentation library, every new attribute key, or the AWS production pipeline has been audited. Recheck after introducing new instrumentation or exporting to a new backend.

---

## 8. Grafana dashboard — 34 panels

### 8.1 Dashboard identity

| Property | Value |
|---|---|
| Title | `Enterprise AI Platform - LLMOps` |
| UID | `enterprise-ai-llmops` |
| Local dashboard JSON | `deployment/observability/grafana/dashboards/enterprise-ai-llmops.json` |
| Live version after reload/reconciliation | `2` |
| Panel count confirmed by API | `34` |

### 8.2 Existing dashboard content retained

The initial dashboard already contained 28 panels covering the LLM runtime, request rate/latency, routing decisions/outcomes, GPU telemetry, success/failure, token throughput, cost, and four evaluation views. The four evaluation panels had overlapping positions and were moved to the lower section of the dashboard.

### 8.3 Six new workflow panels

| Panel ID | Title | PromQL / data intent |
|---:|---|---|
| 29 | Workflow Executions by Outcome (5m) | `sum by (status) (increase(llm_workflow_executions_total[5m]))` |
| 30 | Workflow Success and Failure Rate (%) | Success/failure percentage by status, suppressed when there is no workflow traffic |
| 31 | Workflow P95 Duration | P95 of `llm_workflow_duration_seconds` grouped by workflow |
| 32 | Workflow Stage P95 Duration | P95 stage duration grouped by workflow/stage |
| 33 | Workflow Stage Executions by Outcome | Stage histogram observations grouped by stage/status |
| 34 | Workflow Retry Attempts | Retry counts grouped by reason/status |

Prometheus accepted the workflow queries. At the time of validation, some registered metrics had no active samples because no recent generation traffic was running. A valid PromQL expression returning no series is not proof of populated dashboard data.

### 8.4 Layout correction

Evaluation panel positions were corrected to remove overlaps:

| Panel | Position |
|---|---|
| Evaluation Score (25) | `x=0, y=112` |
| Evaluation Pass Rate (26) | `x=12, y=112` |
| Evaluation Generation Latency (27) | `x=0, y=120` |
| Evaluation Cases (28) | `x=12, y=120` |

Workflow panels were placed below them:

- IDs 29–30 at `y=128`.
- IDs 31–32 at `y=136`.
- IDs 33–34 at `y=144`.

A local JSON layout check reported 34 unique IDs and no panel overlap. The Grafana API later confirmed that the live dashboard contained 34 panels and dashboard version 2.

### 8.5 Dashboard verification sequence

An initial API read still showed 28 panels because the displayed response was stale after an HTTP connection failure. After Grafana was restarted and recovered, a fresh API request showed:

```text
Title: Enterprise AI Platform - LLMOps
Version: 2
Panel count: 34
```

The six new workflow panel titles and the corrected evaluation panel positions were present in the fresh response.

---

## 9. Grafana alerting — seven provisioned rules

### 9.1 Provisioning source

File: `deployment/observability/grafana/provisioning/alerting/enterprise-ai-runtime.yaml`

Alert group: `Enterprise AI Runtime`
Evaluation interval: `30s`
Folder: `Enterprise AI`

### 9.2 Existing five rules retained

| Alert | Severity | Condition | `for` |
|---|---|---|---|
| Runtime API Down | Critical | `up{job="runtime-api"} < 1` | 2m |
| DCGM Exporter Down | Critical | `up{job="dcgm"} < 1` | 2m |
| High LLM Failure Rate | Warning | LLM generation failure rate above 5% | 5m |
| High LLM P95 Latency | Warning | LLM request P95 above 10 seconds | 5m |
| GPU Memory Critical | Critical | GPU framebuffer memory utilization above 95% | 2m |

### 9.3 Two workflow rules added

| Alert | Severity | Condition | `for` | No-data behavior |
|---|---|---|---|---|
| High Workflow Failure Rate | Warning | Workflow failure rate above 5% | 5m | `OK` |
| High Workflow P95 Duration | Warning | Workflow P95 duration above 30 seconds | 5m | `OK` |

The 30-second P95 duration is an initial operational threshold, not a production SLO. Revisit it after representative AWS workflow baselines are collected.

Both workflow queries suppress output when there is no workflow traffic. Their `noDataState: OK` prevents an idle local environment from creating a misleading workflow no-data alert.

### 9.4 Provisioning verification

The Grafana admin alerting provisioning reload endpoint returned:

```json
{"message":"Alerting config reloaded"}
```

A fresh request to `/api/v1/provisioning/alert-rules` returned all seven rules. Both new workflow UIDs were explicitly found:

- `wf-failure-rate-high`
- `wf-p95-duration-high`

The YAML validator initially could not run because PyYAML was absent from the virtual environment. No new YAML dependency was installed. Grafana's successful provisioning reload and live API response provided the operational acceptance evidence for the seven rules.

### 9.5 Local alert states and notification limitation

During local validation:

- `DCGM Exporter Down` was active because the local DCGM exporter was not running. This is expected locally and should remain enabled for the intended AWS Tesla environment.
- `DatasourceNoData` was active for the `GPU Memory Critical` rule because the local environment did not expose DCGM GPU memory metrics. It was not evidence that GPU memory exceeded 95%.
- All seven rules used `notification_settings.receiver: empty`.

Therefore, rules are provisioned and evaluated, but external notification delivery is not configured or verified. Configure a real contact point and notification policy separately when the destination is available.

---

## 10. Application logging privacy changes

### 10.1 Findings

The source review identified two unsafe logging patterns:

- TGI client logged the full unexpected backend response object.
- vLLM client logged the full unexpected backend response object.

Both clients also logged the configured backend URL. A URL can contain user-info credentials or other sensitive query parameters, depending on how a future endpoint is configured.

The inspected Runtime API HTTP middleware already logs safe request metadata (method, route template, status code, exception type) rather than raw request bodies. The generation service error paths log request ID, model names, duration, and exception type rather than prompt or generated content.

### 10.2 Code changes

Files:

- `services/runtime-api/app/clients/tgi_client.py`
- `services/runtime-api/app/clients/vllm_client.py`

Changes:

- TGI request log now records only that a generation request is being sent to TGI; it no longer logs `self.base_url`.
- vLLM request log now records only that a generation request is being sent to vLLM; it no longer logs `self.base_url`.
- TGI malformed-response log records a safe message indicating the missing `generated_text` field; it no longer logs the response dictionary.
- vLLM malformed-response log records a safe generic structure error; it no longer logs the response dictionary.
- The exception behavior and generation response contract remain unchanged.

### 10.3 Regression tests added

- `tests/test_tgi_client.py` — new TGI privacy regression test.
- `tests/test_vllm_client.py` — appended vLLM privacy regression test; existing tests preserved.

Both tests use fake values and assert that the synthetic prompt, backend URL secret, and response payload marker do not appear in captured logs.

Targeted result:

```text
4 passed in 0.68s
```

This included the two original vLLM tests and the new TGI/vLLM privacy tests.

### 10.4 Deployment status

These Python changes are in the local source and passed the targeted tests and full regression suite. The running container has no source bind mounts (`docker inspect ... .Mounts` returned `[]`) and uses image `enterprise-runtime-api:3.19`. It will continue running its baked-in code until a new image is built and the container is recreated.

The local image rebuild was not performed because of host memory constraints. The code change is ready for the planned AWS image build/deployment, but it is not yet verified from the currently running local container.

---

## 11. Loki log privacy pipeline

### 11.1 Alloy component and configuration

File: `deployment/observability/tracing/alloy/config.alloy`

Alloy version: `grafana/alloy:v1.21.2`
Log source: Docker stdout/stderr from `enterprise-runtime-api` only
Processor: `loki.process "runtime_api_privacy"`
Destination: `loki.write.local.receiver` → Loki

The runtime API log source now forwards to the privacy processor instead of writing directly to Loki.

### 11.2 Redaction rules

The processor applies four replacement stages:

1. URL user-info credentials (for example `https://user:password@host`).
2. Bearer authorization values.
3. Common credential assignments such as password, token, API key, access token, refresh token, client secret, secret, authorization, cookie, and set-cookie.
4. Sensitive text-payload fields such as prompt, inputs, generated text, messages, content, debug payload, request body, and response body.

The final V3 expressions capture the complete sensitive segment and replace it with the fixed marker `[REDACTED]`. This avoids the incorrect back-reference replacement used in the earlier versions.

### 11.3 Alloy V3 validation and reload

The validated candidate was copied to the Alloy container and checked with:

```powershell
docker exec enterprise-alloy alloy validate /tmp/config-alloy-log-privacy-v3.alloy
```

The active mounted configuration was also validated:

```powershell
docker exec enterprise-alloy alloy validate /etc/alloy/config.alloy
```

The local Alloy reload endpoint returned HTTP 200:

```text
POST http://127.0.0.1:12345/-/reload
```

Readiness returned HTTP 200:

```text
GET http://127.0.0.1:12345/-/ready
```

Alloy logs confirmed evaluation of `loki.process.runtime_api_privacy` and `config reloaded`. The Alloy container remained running with `RestartCount=0`.

### 11.4 Synthetic privacy test — final V3 result

A fake log entry was written to the Runtime API container stdout and queried from Loki using a unique marker. The test included eight synthetic sensitive values:

- URL credential (`URL_SECRET_V3`)
- Bearer token (`BEARER_SECRET_V3`)
- Password (`PASSWORD_SECRET_V3`)
- API key (`API_KEY_SECRET_V3`)
- Client secret (`CLIENT_SECRET_V3`)
- Cookie (`COOKIE_SECRET_V3`)
- Prompt (`PROMPT_SECRET_V3`)
- Generated text (`GENERATED_TEXT_SECRET_V3`)

Final evidence:

```text
Entries found: 1
Redaction marker present: True
Sensitive values leaked: 0
PASS: Loki synthetic log privacy test passed.
```

This confirms that the V3 pipeline redacted all eight fake values before Loki storage for the tested log shape.

### 11.5 Errors encountered during redaction development

| Iteration | Observation | Resolution |
|---|---|---|
| V1 | Loki test showed `[REDACTED]` but leaked URL and bearer synthetic values. | Found incorrect use of `$1` replacement with multiple capture groups. |
| V2 | Candidate validated, but the subsequent test returned zero Loki entries. | Test was inconclusive. Follow-up inspection showed the active source still contained V1 patterns; V2 had not actually been applied to the active file. |
| V3 | Processor was replaced as a complete block, with one capture group around the full sensitive match and a fixed marker. | Candidate validated, active config reloaded, and new synthetic test passed with zero of eight values leaked. |

The V1/V2 synthetic entries used fake values. They may remain in Loki until the configured retention policy expires. No Loki data was deleted as part of this work.

### 11.6 Limitations of regex redaction

The synthetic test validates the specific log shapes and fields tested. Regex-based redaction is not a universal DLP guarantee. Review any new structured log format, nested JSON payload, encoded secret, alternate field name, multiline payload, or new application logger. Prefer application-level data minimization as the primary control, with Alloy redaction as a defensive layer.

---

## 12. Errors, troubleshooting and resolutions

This section records the practical issues encountered so the implementation can be repeated without rediscovering them.

### 12.1 Grafana dashboard initially showed 28 panels instead of 34

**Symptom:** The repository JSON contained 34 panels, but a Grafana API result still showed 28.

**Analysis:** An earlier API request had failed because the connection closed, and PowerShell displayed a previously populated `$liveDashboard` variable. That was stale data, not a fresh Grafana read.

**Resolution:** Grafana was restarted. Once the health endpoint recovered, a fresh dashboard API call reported version 2 and 34 panels, including IDs 29–34 and corrected evaluation panel positions.

### 12.2 Grafana restart caused a temporary connection closure

**Symptom:** Health/API requests immediately after restart failed with `The underlying connection was closed unexpectedly`.

**Evidence:** Container state showed `running`, `OOMKilled=false`, `RestartCount=0`; logs showed successful dashboard/alert provisioning and HTTP server listen. A subsequent health request returned database `ok` and Grafana `13.2.0`.

**Resolution:** Wait for service readiness and make a fresh API request. Do not trust old PowerShell variables after request failure.

**Later status:** Near the end of the local rebuild preparation, Grafana was stopped and restarted to free memory. Prometheus returned HTTP 200 after restart, but Grafana again returned a connection-closed error after a 10-second wait. A final Grafana health re-check remains outstanding.

### 12.3 Grafana YAML validation could not run locally

**Symptom:** The Python validation script failed with `ModuleNotFoundError: No module named 'yaml'`.

**Resolution:** No dependency was installed just for YAML validation. The Grafana alert provisioning reload endpoint accepted the file and the live alert-rule API returned all seven rules. Treat the live provisioning result as the validation evidence for this file.

### 12.4 PowerShell `else` entered as a separate command

**Symptom:** `else : The term 'else' is not recognized` appeared in several pasted command sessions.

**Cause:** In PowerShell, `else` must remain attached to the closing brace of its matching `if` statement in the same submitted statement block.

**Resolution:** Use a complete `if { } else { }` block in one submission, or use independent `if` statements. Do not send `else` as a new top-level command.

### 12.5 Multiline Python passed via `python -c` caused SyntaxError

**Symptom:** Python reported `SyntaxError: '(' was never closed` while a long multiline patch was passed through PowerShell `python -c`.

**Cause:** PowerShell 5.1 command-line quoting/multiline handling altered the source passed to Python.

**Resolution:** Write the Python source to a temporary `.py` file using a PowerShell here-string, then invoke the script file directly:

```powershell
Set-Content -LiteralPath $scriptPath -Value $script -Encoding UTF8
& $python $scriptPath $repoRoot
```

### 12.6 Full pytest suite initially failed during collection

**Symptom:** Collection errors reported missing `httpx2`, `prometheus_client`, and OpenTelemetry packages.

**Cause:** The local `.venv` did not contain the full set of dependencies declared by the repository's `services/runtime-api/requirements.txt`.

**Resolution:** Installed the pinned project dependencies from that requirements file. `pip check` before installation reported no broken requirements. The full suite then collected and ran.

### 12.7 One health-service version test failed

**Symptom:** `test_health_service` expected `1.0.0` but the result was `0.1.0`.

**Cause:** Local `services/runtime-api/.env` contained `APP_VERSION=0.1.0`, overriding `app_version = "1.0.0"` in application settings and the test expectation.

**Resolution:** Updated only the local `APP_VERSION` entry to `1.0.0`. A backup was created in the Windows TEMP directory. No application code or test expectation was changed for this issue.

### 12.8 Docker rebuild deferred because of low host RAM

**Symptom:** Windows free physical RAM was approximately 0.4–0.5 GB. Stopping Grafana and Prometheus did not improve free memory; it dropped to approximately 0.36 GB.

**Additional evidence:** Runtime API used approximately 60 MiB in Docker; Grafana used approximately 379 MiB; Prometheus approximately 102 MiB; Alloy/Loki/Tempo approximately 84–94 MiB each. C: drive had approximately 195 GB free. Docker build cache was approximately 1.134 GB.

**Analysis:** The host/WSL memory headroom was inadequate for a safe local image build. Stopping containers did not return the allocated memory to Windows as expected.

**Resolution:** Grafana and Prometheus were restarted. Prometheus health returned HTTP 200. Grafana returned a connection-closed error after the brief 10-second wait and needs a later health re-check. No image build, prune, or container recreation was performed.

### 12.9 Local GPU inference was not attempted again

**Constraint:** Windows host memory was limited (approximately 5.8 GB total at the earlier hardware check), the local Python llama.cpp wheel did not support GPU offload, and the local backend container was absent. The user explicitly agreed to defer successful inference and Tesla validation to AWS.

**Resolution:** Local inference was not forced. This avoids changing the architecture or confusing mocked/failed-backend telemetry with successful GPU inference evidence.

---

## 13. Final automated test evidence

### 13.1 Targeted TGI/vLLM client tests

Command executed from `services/runtime-api`:

```powershell
& $python -m pytest `
    ..\..\tests\test_vllm_client.py `
    ..\..\tests\test_tgi_client.py `
    -q
```

Result:

```text
4 passed in 0.68s
```

### 13.2 Health-service test after local environment correction

```text
2 passed in 0.32s
```

### 13.3 Final full regression suite

Command executed from `services/runtime-api`:

```powershell
& $python -m pytest ..\..\tests -q
```

Final result:

```text
109 passed, 3 skipped, 3 warnings in 1.82s
```

The three warnings were Starlette deprecation warnings for `HTTP_422_UNPROCESSABLE_ENTITY`; they did not fail tests. The three skipped tests remained skipped. The exact reasons for those skips were not established in the latest output, so they should not be reclassified without inspecting test markers/reports.

### 13.4 What the test result proves — and does not prove

It proves the Python test suite collected and ran successfully after the dependency and local `.env` corrections. It includes the new TGI/vLLM logging privacy tests and the existing workflow/routing/tracing tests.

It does not prove:

- The updated client code is running in the existing Docker container.
- Successful model inference works locally or on AWS.
- GPU metrics are available locally.
- The two workflow alerts have fired under sustained real traffic.
- External notification delivery works.
- Grafana is currently healthy after its most recent restart attempt.

---

## 14. Local environment and container checkpoint

### 14.1 Runtime API health before rebuild deferral

A fresh request to `http://127.0.0.1:8001/health` returned:

```json
{
  "status": "healthy",
  "service": "runtime-api",
  "version": "1.0.0",
  "environment": "development",
  "inference_engine": "orchestrator",
  "models_configured": 3,
  "gpu_available": null
}
```

The running image remained:

```text
enterprise-runtime-api:3.19
```

Its image ID at the check was:

```text
sha256:de60d95aa7d86430d53edbad95d4207df2631d9536338041d5d66fafcfc255b1
```

Container inspection returned an empty mounts array (`[]`). The client source is therefore baked into the image rather than bind-mounted.

### 14.2 Local Runtime API Compose configuration

File: `deployment/runtime-api/docker-compose.yml`

Relevant settings:

- Build context: `../../services/runtime-api`
- Dockerfile: `Dockerfile`
- Image: `enterprise-runtime-api:3.19`
- Host mapping: `8001:8000`
- `GPU_METRICS_ENABLED: "false"`
- OTLP HTTP endpoint to local Alloy: `http://enterprise-alloy:4318`

The Dockerfile installs `requirements-docker.txt`, copies `app` into the image, and starts Uvicorn. It does not mount the source tree.

### 14.3 Latest resource/service checkpoint

- Windows available RAM was approximately 0.36 GB after stopping Grafana and Prometheus.
- C: drive free space was approximately 195.46 GB.
- Grafana and Prometheus were restarted after the memory experiment.
- Prometheus health returned HTTP 200.
- Grafana's immediate health check returned a connection-closed error after a 10-second wait; recheck Grafana before relying on its UI/API.
- Alloy, Loki, Tempo, and Runtime API were kept running during the rebuild deferral.

---

## 15. Git status, files and change-control notes

### 15.1 Branch and commit policy

Working branch:

```text
feature/enterprise-agentic-platform
```

At an earlier checkpoint the branch was one commit ahead of `origin/feature/enterprise-agentic-platform`. No commit, push, merge, or pull request was performed for the work documented here. Recheck current branch divergence before any future Git operation.

### 15.2 Intended Phase 03 files changed or added

Known Phase 03-related local changes include:

- `deployment/observability/grafana/dashboards/enterprise-ai-llmops.json`
- `deployment/observability/grafana/provisioning/alerting/enterprise-ai-runtime.yaml`
- `deployment/observability/tracing/alloy/config.alloy`
- `deployment/runtime-api/docker-compose.yml`
- `services/runtime-api/app/core/config.py`
- `services/runtime-api/app/gateway/gateway.py`
- `services/runtime-api/app/routing/multi_signal_router.py`
- `services/runtime-api/app/clients/tgi_client.py`
- `services/runtime-api/app/clients/vllm_client.py`
- `tests/test_gateway_gpu_signal.py`
- `tests/test_vllm_client.py`
- `tests/test_tgi_client.py` (new)

Other workflow implementation files from the earlier Phase 16.3 work may already be part of the committed baseline. Recheck `git status --short` before staging or committing.

### 15.3 Unrelated document that must not be modified or staged

The following pre-existing user modification is unrelated and must remain untouched and excluded from any Phase 03 commit:

```text
docs/troubleshooting/TROUBLESHOOTING-002-Dynamic-Model-Registry-Integration.md
```

Do not use `git add .`. Stage only explicitly reviewed Phase 03 files after the user authorizes a commit. This handover document is provided separately for reference; it has not been committed or pushed.

---

## 16. Deferred AWS integration and deployment checklist

The user has chosen to defer local Runtime API image rebuilding and actual inference validation to the AWS integration stage. The next deployment should include the updated Runtime API source and Alloy configuration.

### 16.1 Pre-deployment preparation

- [ ] Recheck Git branch and working tree.
- [ ] Review the exact diff for each intended Phase 03 file.
- [ ] Keep the unrelated troubleshooting document excluded.
- [ ] Confirm the AWS deployment pipeline builds from the intended branch/commit.
- [ ] Confirm the production dependency manifest includes runtime requirements and the correct target platform wheels.
- [ ] Confirm the AWS environment variables, OTLP endpoint, service labels, and mandatory tags.

### 16.2 Runtime API image and service

- [ ] Build a new Runtime API image containing the updated TGI/vLLM client logging code.
- [ ] Tag and publish the image through the approved enterprise image process.
- [ ] Deploy/recreate only the intended AWS Runtime API service through the approved deployment mechanism.
- [ ] Verify `/health` and `/metrics`.
- [ ] Generate a controlled request and confirm backend URLs, prompts and full response payloads are not logged.
- [ ] Perform actual model inference on the AWS Tesla GPU environment.

### 16.3 Alloy and telemetry

- [ ] Deploy the updated `deployment/observability/tracing/alloy/config.alloy` to the intended AWS Alloy instance/service.
- [ ] Validate the Alloy config before reload.
- [ ] Reload Alloy and confirm readiness.
- [ ] Verify a real workflow trace in Tempo, including parent/child relationships and retry spans where applicable.
- [ ] Confirm exception messages, stack traces, and span status descriptions are absent from stored traces.
- [ ] Confirm the log privacy stage is active before Loki ingestion.
- [ ] Run synthetic privacy checks in a non-production-safe test environment.
- [ ] Confirm Prometheus scrapes workflow metrics after representative generation requests.

### 16.4 Grafana and alerting

- [ ] Provision the 34-panel dashboard and confirm the six workflow panels return data under traffic.
- [ ] Provision seven alert rules and confirm their evaluation status.
- [ ] Tune the 30-second workflow P95 target using observed AWS baseline data; it is currently an initial threshold, not a production SLO.
- [ ] Confirm the GPU/DCGM alerts against actual Tesla metrics.
- [ ] Configure a real notification contact point and routing policy.
- [ ] Test notification delivery using an approved test route.

### 16.5 Security and operations

- [ ] Complete the separate Loki log privacy review for all application and backend containers, not only Runtime API.
- [ ] Review retention and access controls for Loki and Tempo.
- [ ] Confirm no secrets or user payloads are introduced through new log fields, attributes, or labels.
- [ ] Record representative performance, failure-rate, retry-rate, and stage-duration baselines.
- [ ] Update the Phase 03 completion record with AWS evidence before claiming production operational acceptance.

---

## 17. Current Phase 03 closeout decision

**Decision:** Close the local implementation and testing work for Phase 03. Defer Runtime API image rebuild, running-container verification, actual inference, and Tesla/GPU validation to AWS integration.

The phase should be described as:

> **Phase 03 local implementation completed and regression-tested.** Workflow instrumentation, metrics, trace/log privacy controls, Grafana dashboard and alert provisioning are implemented locally. The Python regression suite reports 109 passed, 3 skipped, and 0 failed. The Alloy Loki synthetic privacy test passed with zero of eight fake sensitive values present in Loki. Runtime API container rebuild and live deployment verification are deferred to AWS due to local host memory constraints. Notification delivery and final Grafana health re-check remain open operational follow-ups.

This is a deliberate scope decision. It avoids claiming that the latest Python client code is already running in the existing local container or that AWS runtime/GPU behavior has been validated.

---

## 18. Next roadmap activity

The next planned development workstream is **Phase 04 — RAG Service**. Phase 03 deployment follow-ups remain in the project backlog and should be revisited during AWS integration rather than blocking local RAG implementation.

---

**End of Phase 03 implementation and handover record.**
