from types import SimpleNamespace

import pytest
import requests

from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from app.core.generation_result import GenerationResult
from app.core.runtime_metrics import (
    LLM_WORKFLOW_RETRIES_TOTAL,
    LLM_WORKFLOW_EXECUTIONS_TOTAL,
    LLM_WORKFLOW_STAGE_DURATION_SECONDS,
)
from app.gateway.decision import GatewayDecision
from app.observability.tracing import initialize_tracing
from app.services.generate_service import GenerateService


def test_generation_creates_expected_workflow_child_spans(monkeypatch):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()

    decision = GatewayDecision(
        request_id="phase03-span-test",
        requested_model="phi3",
        selected_model="phi3",
        routing_score=0,
        routing_reason="explicit model requested",
        routing_reasons=("explicit model requested",),
        routing_outcome="explicit",
        output_token_budget=16,
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.create_context",
        lambda **_kwargs: object(),
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.decide",
        lambda _context: decision,
    )

    monkeypatch.setattr(
        "app.services.generate_service.get_model",
        lambda _model: SimpleNamespace(
            name="Phi-3 Mini",
            enabled=True,
        ),
    )

    monkeypatch.setattr(
        service,
        "_generate_phi3",
        lambda _prompt, _budget: GenerationResult(
            text="DO_NOT_RECORD_RESPONSE_CONTENT",
            input_tokens=5,
            output_tokens=10,
            total_tokens=15,
        ),
    )

    service.generate(
        model_name="phi3",
        prompt="DO_NOT_RECORD_PROMPT_CONTENT",
        max_output_tokens=16,
    )

    spans = exporter.get_finished_spans()
    expected_names = {
        "workflow.execute",
        "workflow.routing",
        "workflow.model_validation",
        "workflow.generation",
    }

    workflow_spans = {
        span.name: span
        for span in spans
        if span.name in expected_names
    }

    assert expected_names.issubset(workflow_spans.keys())

    parent = workflow_spans["workflow.execute"]

    for child_name in (
        "workflow.routing",
        "workflow.model_validation",
        "workflow.generation",
    ):
        child = workflow_spans[child_name]

        assert child.parent is not None
        assert child.parent.span_id == parent.context.span_id
        assert child.context.trace_id == parent.context.trace_id
        assert child.attributes["workflow.status"] == "success"

    assert (
        workflow_spans["workflow.routing"].attributes[
            "workflow.selected_model"
        ] == "phi3"
    )

    assert (
        workflow_spans["workflow.model_validation"].attributes[
            "workflow.validation_result"
        ] == "valid"
    )

    assert (
        workflow_spans["workflow.generation"].attributes[
            "workflow.backend"
        ] == "vllm"
    )

    all_attributes = str(
        [dict(span.attributes) for span in workflow_spans.values()]
    )

    assert "DO_NOT_RECORD_PROMPT_CONTENT" not in all_attributes
    assert "DO_NOT_RECORD_RESPONSE_CONTENT" not in all_attributes


def test_quality_retry_creates_nested_retry_and_validation_spans(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()

    decision = GatewayDecision(
        request_id="phase03-retry-test",
        requested_model="phi3",
        selected_model="phi3",
        routing_score=0,
        routing_reason="explicit model requested",
        routing_reasons=("explicit model requested",),
        routing_outcome="explicit",
        output_token_budget=32,
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.create_context",
        lambda **_kwargs: object(),
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.decide",
        lambda _context: decision,
    )

    monkeypatch.setattr(
        "app.services.generate_service.get_model",
        lambda _model: SimpleNamespace(
            name="Phi-3 Mini",
            enabled=True,
        ),
    )

    responses = iter(
        [
            GenerationResult(
                text="Initial response",
                input_tokens=5,
                output_tokens=8,
                total_tokens=13,
            ),
            GenerationResult(
                text="Corrected response",
                input_tokens=10,
                output_tokens=12,
                total_tokens=22,
            ),
        ]
    )

    monkeypatch.setattr(
        service.vllm_client,
        "generate",
        lambda *_args, **_kwargs: next(responses),
    )

    guard_results = iter(
        [
            SimpleNamespace(
                valid=False,
                reason="synthetic quality rejection",
            ),
            SimpleNamespace(
                valid=True,
                reason=None,
            ),
        ]
    )

    monkeypatch.setattr(
        "app.services.generate_service.response_guard.validate",
        lambda _response: next(guard_results),
    )

    before_retry_metric = (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="success",
        )._value.get()
    )

    stage_cases = [
        ("routing", "success"),
        ("model_validation", "success"),
        ("generation", "success"),
        ("quality_validation", "rejected"),
        ("quality_validation", "success"),
        ("retry", "success"),
    ]

    before_stage_sums = {
        (stage, status): (
            LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
                workflow="llm_generation",
                stage=stage,
                status=status,
            )._sum.get()
        )
        for stage, status in stage_cases
    }

    response = service.generate(
        model_name="phi3",
        prompt="Test prompt",
        max_output_tokens=32,
    )

    assert response.status == "success"
    assert response.response == "Corrected response"

    spans = exporter.get_finished_spans()

    workflow_generation = [
        span for span in spans
        if span.name == "workflow.generation"
    ]
    workflow_retry = [
        span for span in spans
        if span.name == "workflow.retry"
    ]
    quality_spans = [
        span for span in spans
        if span.name == "workflow.quality_validation"
    ]
    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert execution_spans
    assert workflow_generation
    assert len(workflow_retry) == 1
    assert len(quality_spans) == 2

    generation = workflow_generation[-1]
    retry = workflow_retry[-1]
    execution = execution_spans[-1]

    quality_by_attempt = {
        span.attributes["workflow.attempt"]: span
        for span in quality_spans
    }

    first_validation = quality_by_attempt[1]
    second_validation = quality_by_attempt[2]

    assert retry.parent.span_id == generation.context.span_id

    assert (
        first_validation.parent.span_id
        == generation.context.span_id
    )

    assert (
        second_validation.parent.span_id
        == retry.context.span_id
    )

    for span in (
        generation,
        retry,
        first_validation,
        second_validation,
    ):
        assert span.context.trace_id == execution.context.trace_id

    assert first_validation.attributes[
        "workflow.validation_result"
    ] == "invalid"

    assert second_validation.attributes[
        "workflow.validation_result"
    ] == "valid"

    assert retry.attributes["workflow.status"] == "success"
    assert retry.attributes["workflow.attempt"] == 2
    assert retry.attributes["workflow.retry_reason"] == (
        "quality_guard_rejection"
    )

    all_attributes = str(
        [dict(span.attributes) for span in spans]
    )

    assert "Initial response" not in all_attributes
    assert "Corrected response" not in all_attributes
    assert "Test prompt" not in all_attributes
    assert "synthetic quality rejection" not in all_attributes


    assert (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="success",
        )._value.get()
        == before_retry_metric + 1
    )

    for stage, status in stage_cases:
        current_sum = (
            LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
                workflow="llm_generation",
                stage=stage,
                status=status,
            )._sum.get()
        )

        assert current_sum > before_stage_sums[(stage, status)]


def _install_phi3_failure_test_dependencies(
    monkeypatch,
    service,
    backend_generate,
):
    decision = GatewayDecision(
        request_id="phase03-reliability-test",
        requested_model="phi3",
        selected_model="phi3",
        routing_score=0,
        routing_reason="explicit model requested",
        routing_reasons=("explicit model requested",),
        routing_outcome="explicit",
        output_token_budget=32,
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.create_context",
        lambda **_kwargs: object(),
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.decide",
        lambda _context: decision,
    )

    monkeypatch.setattr(
        "app.services.generate_service.get_model",
        lambda _model: SimpleNamespace(
            name="Phi-3 Mini",
            enabled=True,
        ),
    )

    monkeypatch.setattr(
        service.vllm_client,
        "generate",
        backend_generate,
    )


def _assert_workflow_spans_contain_no_exception_events(spans, marker):
    workflow_spans = [
        span for span in spans
        if span.name.startswith("workflow.")
    ]

    assert workflow_spans

    for span in workflow_spans:
        attributes = str(dict(span.attributes))
        assert marker not in attributes

        assert not any(
            event.name == "exception"
            for event in span.events
        )

        for event in span.events:
            assert marker not in str(dict(event.attributes))


def test_model_validation_failure_records_sanitized_workflow_failure(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()

    sensitive_error = "SECRET_MODEL_REGISTRY_ERROR_6142"

    decision = GatewayDecision(
        request_id="phase03-validation-failure",
        requested_model="phi3",
        selected_model="phi3",
        routing_score=0,
        routing_reason="explicit model requested",
        routing_reasons=("explicit model requested",),
        routing_outcome="explicit",
        output_token_budget=16,
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.create_context",
        lambda **_kwargs: object(),
    )

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.decide",
        lambda _context: decision,
    )

    def raise_registry_error(_model):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(
        "app.services.generate_service.get_model",
        raise_registry_error,
    )

    before_workflow_failure = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
    )

    before_stage_failure = (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="model_validation",
            status="failure",
        )._sum.get()
    )

    with pytest.raises(RuntimeError):
        service.generate(
            model_name="phi3",
            prompt="Synthetic validation failure prompt",
            max_output_tokens=16,
        )

    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
        == before_workflow_failure + 1
    )

    assert (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="model_validation",
            status="failure",
        )._sum.get()
        > before_stage_failure
    )

    spans = exporter.get_finished_spans()
    validation_spans = [
        span for span in spans
        if span.name == "workflow.model_validation"
    ]
    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert validation_spans
    assert execution_spans

    assert validation_spans[-1].attributes[
        "workflow.validation_result"
    ] == "invalid"

    assert validation_spans[-1].attributes[
        "error.type"
    ] == "RuntimeError"

    assert execution_spans[-1].attributes[
        "workflow.status"
    ] == "failure"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )


def test_retry_failure_records_failure_without_exception_payload(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()

    sensitive_error = "SECRET_RETRY_BACKEND_ERROR_8251"
    calls = {"count": 0}

    def backend_generate(*_args, **_kwargs):
        calls["count"] += 1

        if calls["count"] == 1:
            return GenerationResult(
                text="Initial response",
                input_tokens=5,
                output_tokens=8,
                total_tokens=13,
            )

        raise RuntimeError(sensitive_error)

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        backend_generate,
    )

    monkeypatch.setattr(
        "app.services.generate_service.response_guard.validate",
        lambda _response: SimpleNamespace(
            valid=False,
            reason="synthetic rejection",
        ),
    )

    before_retry_failure = (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="failure",
        )._value.get()
    )

    with pytest.raises(RuntimeError):
        service.generate(
            model_name="phi3",
            prompt="Synthetic retry failure prompt",
            max_output_tokens=32,
        )

    assert calls["count"] == 2

    assert (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="failure",
        )._value.get()
        == before_retry_failure + 1
    )

    spans = exporter.get_finished_spans()

    retry_spans = [
        span for span in spans
        if span.name == "workflow.retry"
    ]

    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert retry_spans
    assert execution_spans

    assert retry_spans[-1].attributes[
        "workflow.status"
    ] == "failure"

    assert execution_spans[-1].attributes[
        "workflow.status"
    ] == "failure"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )


def test_retry_timeout_records_timeout_outcome(monkeypatch):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()

    sensitive_error = "SECRET_RETRY_TIMEOUT_9273"
    calls = {"count": 0}

    def backend_generate(*_args, **_kwargs):
        calls["count"] += 1

        if calls["count"] == 1:
            return GenerationResult(
                text="Initial response",
                input_tokens=5,
                output_tokens=8,
                total_tokens=13,
            )

        raise requests.Timeout(sensitive_error)

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        backend_generate,
    )

    monkeypatch.setattr(
        "app.services.generate_service.response_guard.validate",
        lambda _response: SimpleNamespace(
            valid=False,
            reason="synthetic rejection",
        ),
    )

    before_retry_timeout = (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="timeout",
        )._value.get()
    )

    before_workflow_timeout = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
    )

    with pytest.raises(requests.Timeout):
        service.generate(
            model_name="phi3",
            prompt="Synthetic retry timeout prompt",
            max_output_tokens=32,
        )

    assert calls["count"] == 2

    assert (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="timeout",
        )._value.get()
        == before_retry_timeout + 1
    )

    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
        == before_workflow_timeout + 1
    )

    spans = exporter.get_finished_spans()

    retry_spans = [
        span for span in spans
        if span.name == "workflow.retry"
    ]

    generation_spans = [
        span for span in spans
        if span.name == "workflow.generation"
    ]

    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert retry_spans
    assert generation_spans
    assert execution_spans

    assert retry_spans[-1].attributes[
        "workflow.status"
    ] == "timeout"

    assert generation_spans[-1].attributes[
        "workflow.status"
    ] == "timeout"

    assert execution_spans[-1].attributes[
        "workflow.status"
    ] == "timeout"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )



def test_initial_quality_validation_exception_records_safe_failure(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()
    sensitive_error = "SECRET_INITIAL_QUALITY_VALIDATION_7314"

    def backend_generate(*_args, **_kwargs):
        return GenerationResult(
            text="Initial response",
            input_tokens=5,
            output_tokens=8,
            total_tokens=13,
        )

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        backend_generate,
    )

    def raise_validation_error(_response):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(
        "app.services.generate_service.response_guard.validate",
        raise_validation_error,
    )

    before_stage_failure = (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="quality_validation",
            status="failure",
        )._sum.get()
    )
    before_workflow_failure = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
    )

    with pytest.raises(RuntimeError):
        service.generate(
            model_name="phi3",
            prompt="Synthetic initial quality-validation exception",
            max_output_tokens=32,
        )

    assert (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="quality_validation",
            status="failure",
        )._sum.get()
        > before_stage_failure
    )
    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
        == before_workflow_failure + 1
    )

    spans = exporter.get_finished_spans()
    validation_spans = [
        span for span in spans
        if span.name == "workflow.quality_validation"
    ]
    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert validation_spans
    assert execution_spans
    assert validation_spans[-1].attributes[
        "workflow.validation_result"
    ] == "error"
    assert validation_spans[-1].attributes[
        "workflow.status"
    ] == "failure"
    assert validation_spans[-1].attributes[
        "error.type"
    ] == "RuntimeError"
    assert execution_spans[-1].attributes[
        "workflow.status"
    ] == "failure"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )


def test_retry_quality_validation_exception_records_safe_failure(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()
    sensitive_error = "SECRET_RETRY_QUALITY_VALIDATION_8426"
    validation_calls = {"count": 0}
    backend_calls = {"count": 0}

    def backend_generate(*_args, **_kwargs):
        backend_calls["count"] += 1
        return GenerationResult(
            text=f"Response attempt {backend_calls['count']}",
            input_tokens=5,
            output_tokens=8,
            total_tokens=13,
        )

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        backend_generate,
    )

    def validate_response(_response):
        validation_calls["count"] += 1
        if validation_calls["count"] == 1:
            return SimpleNamespace(
                valid=False,
                reason="synthetic quality rejection",
            )
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(
        "app.services.generate_service.response_guard.validate",
        validate_response,
    )

    before_stage_failure = (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="quality_validation",
            status="failure",
        )._sum.get()
    )
    before_retry_failure = (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="failure",
        )._value.get()
    )
    before_workflow_failure = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
    )

    with pytest.raises(RuntimeError):
        service.generate(
            model_name="phi3",
            prompt="Synthetic retry quality-validation exception",
            max_output_tokens=32,
        )

    assert backend_calls["count"] == 2
    assert validation_calls["count"] == 2
    assert (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="quality_validation",
            status="failure",
        )._sum.get()
        > before_stage_failure
    )
    assert (
        LLM_WORKFLOW_RETRIES_TOTAL.labels(
            workflow="llm_generation",
            reason="quality_guard_rejection",
            status="failure",
        )._value.get()
        == before_retry_failure + 1
    )
    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="failure",
        )._value.get()
        == before_workflow_failure + 1
    )

    spans = exporter.get_finished_spans()
    validation_spans = [
        span for span in spans
        if span.name == "workflow.quality_validation"
    ]
    retry_spans = [
        span for span in spans
        if span.name == "workflow.retry"
    ]
    execution_spans = [
        span for span in spans
        if span.name == "workflow.execute"
    ]

    assert len(validation_spans) == 2
    assert retry_spans
    assert execution_spans
    assert validation_spans[-1].attributes[
        "workflow.validation_result"
    ] == "error"
    assert validation_spans[-1].attributes[
        "workflow.status"
    ] == "failure"
    assert validation_spans[-1].attributes[
        "error.type"
    ] == "RuntimeError"
    assert retry_spans[-1].attributes[
        "workflow.status"
    ] == "failure"
    assert execution_spans[-1].attributes[
        "workflow.status"
    ] == "failure"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )


def test_routing_timeout_records_consistent_timeout_outcome(monkeypatch):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()
    sensitive_error = "SECRET_ROUTING_TIMEOUT_3187"
    decision = GatewayDecision(
        request_id="phase03-routing-timeout",
        requested_model="phi3",
        selected_model="phi3",
        routing_score=0,
        routing_reason="explicit model requested",
        routing_reasons=("explicit model requested",),
        routing_outcome="explicit",
        output_token_budget=16,
    )

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        lambda *_args, **_kwargs: GenerationResult(
            text="Unused response",
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
        ),
    )

    def raise_routing_timeout(_context):
        raise requests.Timeout(sensitive_error)

    monkeypatch.setattr(
        "app.services.generate_service.llm_gateway.decide",
        raise_routing_timeout,
    )

    before_stage_timeout = (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="routing",
            status="timeout",
        )._sum.get()
    )
    before_workflow_timeout = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
    )

    with pytest.raises(requests.Timeout):
        service.generate(
            model_name="phi3",
            prompt="Synthetic routing timeout prompt",
            max_output_tokens=16,
        )

    assert (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="routing",
            status="timeout",
        )._sum.get()
        > before_stage_timeout
    )
    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
        == before_workflow_timeout + 1
    )

    spans = exporter.get_finished_spans()
    routing_spans = [
        span for span in spans if span.name == "workflow.routing"
    ]
    execution_spans = [
        span for span in spans if span.name == "workflow.execute"
    ]

    assert routing_spans
    assert execution_spans
    assert routing_spans[-1].attributes["workflow.status"] == "timeout"
    assert routing_spans[-1].attributes["error.type"] == "Timeout"
    assert execution_spans[-1].attributes["workflow.status"] == "timeout"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )


def test_model_validation_timeout_records_consistent_timeout_outcome(
    monkeypatch,
):
    provider = initialize_tracing()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    service = GenerateService()
    sensitive_error = "SECRET_MODEL_VALIDATION_TIMEOUT_4826"

    _install_phi3_failure_test_dependencies(
        monkeypatch,
        service,
        lambda *_args, **_kwargs: GenerationResult(
            text="Unused response",
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
        ),
    )

    def raise_model_validation_timeout(_model):
        raise requests.Timeout(sensitive_error)

    monkeypatch.setattr(
        "app.services.generate_service.get_model",
        raise_model_validation_timeout,
    )

    before_stage_timeout = (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="model_validation",
            status="timeout",
        )._sum.get()
    )
    before_workflow_timeout = (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
    )

    with pytest.raises(requests.Timeout):
        service.generate(
            model_name="phi3",
            prompt="Synthetic model validation timeout prompt",
            max_output_tokens=16,
        )

    assert (
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage="model_validation",
            status="timeout",
        )._sum.get()
        > before_stage_timeout
    )
    assert (
        LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
            workflow="llm_generation",
            status="timeout",
        )._value.get()
        == before_workflow_timeout + 1
    )

    spans = exporter.get_finished_spans()
    validation_spans = [
        span for span in spans
        if span.name == "workflow.model_validation"
    ]
    execution_spans = [
        span for span in spans if span.name == "workflow.execute"
    ]

    assert validation_spans
    assert execution_spans
    assert validation_spans[-1].attributes[
        "workflow.validation_result"
    ] == "error"
    assert validation_spans[-1].attributes[
        "workflow.status"
    ] == "timeout"
    assert validation_spans[-1].attributes["error.type"] == "Timeout"
    assert execution_spans[-1].attributes["workflow.status"] == "timeout"

    _assert_workflow_spans_contain_no_exception_events(
        spans,
        sensitive_error,
    )
