# Phase 16.3 — Workflow Tracing and Metrics

**Project:** Enterprise AI Platform
**Phase:** 16.3 — Workflow-level tracing, reliability metrics, and failure visibility
**Status:** Implemented and locally regression-tested
**Related phases:** Phase 16.1 — OpenTelemetry Tracing; Phase 16.2 — Centralized Logging

> This document records application-level implementation and local test evidence. Workflow-specific metric scraping and trace visualization through Prometheus, Alloy, Tempo, and Grafana have not yet been separately verified in this phase. This is not a production deployment runbook.

---

## 1. Objective

Extend the existing OpenTelemetry foundation from HTTP request-level tracing into the Runtime API's LLM generation workflow.

The implementation instruments the existing synchronous `GenerateService` execution path. It does not introduce a new workflow orchestrator or replace the existing LLM Gateway and generation backends.

Objectives:

- Create a parent span for each LLM generation workflow.
- Add child spans for routing, model validation, generation, quality validation, and corrective retry.
- Measure total workflow duration and individual stage durations.
- Count workflow executions and corrective retries by outcome.
- Distinguish success, rejection, failure, and timeout outcomes.
- Prevent custom workflow spans from automatically recording raw exception messages and stack traces.
- Correct duplicate routing metric recording.
- Preserve existing API behavior and observability architecture.

## 2. Architecture

```text
Incoming Runtime API request
          |
          v
    FastAPI request span
          |
          v
   GenerateService.generate()
          |
          v
   workflow.execute (parent)
          |
          +--- workflow.routing
          |
          +--- workflow.model_validation
          |
          +--- workflow.generation
                    |
                    +--- workflow.quality_validation
                    |
                    +--- workflow.retry (conditional)
                                  |
                                  +--- workflow.quality_validation
          |
          +-------------------------------+
          |                               |
          v                               v
   Prometheus metrics              OpenTelemetry spans
          |                               |
          v                               v
      Prometheus                         Alloy
                                          |
                                          v
                                        Tempo
                                          |
                                          v
                                   Grafana Explore
```

The Runtime API continues using the existing OpenTelemetry and Alloy/Tempo architecture. Phase 16.3 adds workflow-level instrumentation inside the generation service.

## 3. Workflow span catalogue

| Span | Purpose |
|---|---|
| `workflow.execute` | Parent span representing one complete generation workflow. |
| `workflow.routing` | Captures the model-routing decision and outcome. |
| `workflow.model_validation` | Captures model-registry validation outcome. |
| `workflow.generation` | Captures the generation backend and execution outcome. |
| `workflow.quality_validation` | Captures response quality-guard validation. Separate spans represent initial and retry validation. |
| `workflow.retry` | Captures corrective retry attempt, controlled retry reason, outcome, and duration. |

The retry and second quality-validation spans are conditional. They are created when the initial response is rejected and corrective generation is attempted.

## 4. Metrics introduced

Implemented in `services/runtime-api/app/core/runtime_metrics.py`.

| Metric | Type | Labels | Purpose |
|---|---|---|---|
| `llm_workflow_executions_total` | Counter | `workflow`, `status` | Counts workflow executions by outcome. |
| `llm_workflow_duration_seconds` | Histogram | `workflow`, `status` | Measures complete workflow duration. |
| `llm_workflow_retries_total` | Counter | `workflow`, `reason`, `status` | Counts corrective retries by reason and outcome. |
| `llm_workflow_stage_duration_seconds` | Histogram | `workflow`, `stage`, `status` | Measures individual stage durations. |

Controlled workflow label:

- `llm_generation`

Controlled stage labels:

- `routing`
- `model_validation`
- `generation`
- `quality_validation`
- `retry`

Outcome labels:

- `success`
- `rejected`
- `failure`
- `timeout`

Current corrective retry reason:

- `quality_guard_rejection`

These are controlled labels. Do not add prompts, responses, raw exception messages, or other high-cardinality request data as metric labels.

## 5. Application implementation

### 5.1 Generation service

File: `services/runtime-api/app/services/generate_service.py`

The implementation:

1. Wraps the existing generation execution in `workflow.execute`.
2. Instruments routing, model validation, and generation with child spans.
3. Adds quality-validation spans for initial and retry responses.
4. Adds a nested retry span when corrective generation is needed.
5. Measures individual stage durations using `_observe_workflow_stage()`.
6. Records workflow and retry outcomes for success, rejection, failure, and timeout.
7. Updates workflow, retry, and stage metrics at their lifecycle boundaries.

### 5.2 Safe workflow span creation

The `_start_workflow_span()` factory restricts span names to the expected workflow span catalogue.

It creates workflow spans with:

```python
record_exception=False
set_status_on_exception=False
```

The application explicitly records controlled workflow status and safe attributes. This prevents these custom workflow spans from automatically adding exception events containing raw exception messages and stack traces.

This change is scoped to workflow spans created through this factory. It does not globally disable exception recording in other OpenTelemetry instrumentations.

### 5.3 Stage duration measurement

The `_observe_workflow_stage()` context manager measures the duration of controlled workflow stages and records their outcomes, including unsuccessful execution paths.

Retry duration is measured separately from total workflow duration and generation-stage duration.

### 5.4 Routing metric correction

A duplicate invocation of `_record_routing_metrics()` in the successful generation path was removed. Regression coverage verifies that routing metrics are recorded once for the relevant execution path.

## 6. Files changed

| File | Change |
|---|---|
| `services/runtime-api/app/core/runtime_metrics.py` | Adds four workflow metrics. |
| `services/runtime-api/app/services/generate_service.py` | Adds workflow spans, stage timing, outcome classification, retry instrumentation, and safe span creation; removes duplicate routing metric recording. |
| `tests/test_routing_metrics.py` | Adds routing metric regression coverage. |
| `tests/test_workflow_tracing.py` | Adds workflow hierarchy, retry, failure, timeout, and telemetry-safety tests. |

No Prometheus scrape configuration, Alloy pipeline, Tempo configuration, Loki configuration, or Grafana provisioning file was changed in this phase.

## 7. Test coverage and validation

### 7.1 Workflow tracing tests

File: `tests/test_workflow_tracing.py`

Nine tests cover:

1. Expected workflow child spans and parent-child hierarchy.
2. Nested corrective retry and quality-validation spans.
3. Model-validation failure outcome and sanitized telemetry.
4. Retry backend failure without exception payloads in workflow spans.
5. Retry timeout classification and workflow/retry outcomes.
6. Exception during initial quality validation.
7. Exception during retry quality validation.
8. Routing-stage timeout classification and consistency across the stage span, stage metric, and parent workflow.
9. Model-validation-stage timeout classification and consistency across the stage span, stage metric, and parent workflow.

The tests also check that synthetic sensitive exception markers are not present in workflow span attributes or event attributes, and that workflow spans do not contain automatic `exception` events.

### 7.2 Routing metric regression

File: `tests/test_routing_metrics.py`

Regression coverage checks that the routing metric update is not duplicated for the relevant successful execution path.

### 7.3 Focused test suite

Command:

```powershell
$env:PYTHONPATH = "services/runtime-api"

.\.venv\Scripts\python.exe -m compileall -q services/runtime-api/app tests

.\.venv\Scripts\python.exe -m pytest -q `
    tests/test_workflow_tracing.py `
    tests/test_routing_metrics.py `
    tests/test_tracing.py `
    tests/test_response_guard.py
```

Recorded result:

```text
30 passed, 2 warnings
```

### 7.4 Complete test suite

Command:

```powershell
$env:PYTHONPATH = "services/runtime-api"
.\.venv\Scripts\python.exe -m pytest -q
```

Recorded result:

```text
141 passed, 3 skipped, 4 warnings in 2.18s
```

The warnings were deprecation-related messages from Starlette's TestClient/httpx integration and the deprecated `HTTP_422_UNPROCESSABLE_ENTITY` status constant. They did not cause test failures.

### 7.5 Syntax and whitespace validation

Python syntax validation:

```powershell
.\.venv\Scripts\python.exe -m compileall -q services/runtime-api/app tests
```

Result: completed without reported syntax errors.

Git whitespace validation:

```powershell
git diff --check
```

Result: no whitespace errors were reported. Git emitted a line-ending warning for `tests/test_routing_metrics.py` indicating LF may be converted to CRLF on a future Git update.

## 8. Prometheus dashboard query proposals

These PromQL expressions are proposed for use after verifying that the running Runtime API exposes the new metrics and Prometheus scrapes them.

### Workflow execution rate by outcome

```promql
sum by (status) (
  rate(llm_workflow_executions_total[5m])
)
```

### Workflow p95 duration by outcome

```promql
histogram_quantile(
  0.95,
  sum by (le, status) (
    rate(llm_workflow_duration_seconds_bucket[5m])
  )
)
```

### Retry rate by reason and outcome

```promql
sum by (reason, status) (
  rate(llm_workflow_retries_total[5m])
)
```

### Stage p95 duration by stage and outcome

```promql
histogram_quantile(
  0.95,
  sum by (le, stage, status) (
    rate(llm_workflow_stage_duration_seconds_bucket[5m])
  )
)
```

These are dashboard query proposals, not evidence that the metrics have already been observed in Grafana.

## 9. Pending backend verification

The following checks remain outstanding:

1. Start the Runtime API with the current observability deployment.
2. Confirm `/metrics` exposes all four workflow metric families.
3. Confirm Prometheus scrapes the metrics and the sample queries return data after generation requests.
4. Confirm `workflow.execute`, child spans, and retry spans are visible in Tempo.
5. Review span attributes and statuses in Grafana Explore.
6. Create or update Grafana dashboards for workflow volume, outcomes, duration, retry rate, and stage latency.
7. Consider alert thresholds after representative workflow behavior has been observed.

These checks must be completed before claiming that workflow-level observability is fully operationally validated.

## 10. Operational and security considerations

- Keep metric labels restricted to the controlled values documented above.
- Do not add prompts, generated responses, user content, or raw exception messages to span attributes or metric labels.
- The safe span factory suppresses automatic exception events only for its custom workflow spans. Review other instrumentations and application logs separately.
- Preserve the distinction between rejection, generic failure, and timeout in dashboards and alerts.
- Total workflow duration should not be interpreted as pure model inference latency.
- The retry counter represents corrective retry attempts, not original workflow requests.

## 11. Git and handoff status

The active branch at the recorded checkpoint was:

```text
feature/enterprise-agentic-platform
```

The implementation and full regression suite were locally validated, but Phase 16.3 remained uncommitted.

The following unrelated modification was present in the working tree and must remain untouched and excluded:

```text
docs/troubleshooting/TROUBLESHOOTING-002-Dynamic-Model-Registry-Integration.md
```

Review and stage only the intended Phase 16.3 implementation, test, and documentation files. Do not use `git add .`.

The new file `tests/test_workflow_tracing.py` was untracked at the recorded checkpoint and therefore was not included in ordinary `git diff --stat` output.

No deployment, commit, push, merge, or pull request is recorded as completed by this phase checkpoint.

## 12. Completion summary

The Phase 16.3 application implementation is locally regression-tested:

- Parent and child workflow spans were added to the existing generation flow.
- Initial and retry quality validation are instrumented.
- Workflow execution, duration, retry, and stage-duration metrics were added.
- Execution outcomes distinguish success, rejection, failure, and timeout.
- Workflow spans created by the safe factory do not automatically record exception events.
- Duplicate routing metric recording was corrected and covered by regression testing.
- Routing and model-validation timeout outcomes are explicitly classified and regression-tested.
- Focused tests: **26 passed**.
- Full suite: **137 passed, 3 skipped**.
- Python syntax validation passed.
- `git diff --check` reported no whitespace errors.

Workflow-specific Prometheus scraping and Grafana/Tempo visualization remain pending verification.

---

**End of Phase 16.3 implementation record.**
