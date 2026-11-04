from contextlib import contextmanager

import logging
import math
import os
import time

import requests

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.clients.vllm_client import VLLMClient
from app.core.config import settings
from app.core.generation_result import GenerationResult
from app.core.runtime_metrics import (
    LLM_BACKEND_UP,
    LLM_ESTIMATED_COST_USD_TOTAL,
    LLM_GENERATION_DURATION_SECONDS,
    LLM_GENERATION_FAILURES_TOTAL,
    LLM_INPUT_TOKENS_TOTAL,
    LLM_OUTPUT_TOKENS_TOTAL,
    LLM_REQUESTS_TOTAL,
    LLM_ROUTING_CAPACITY_OVERRIDES_TOTAL,
    LLM_ROUTING_CAPACITY_REJECTIONS_TOTAL,
    LLM_ROUTING_DECISIONS_TOTAL,
    LLM_ROUTING_OUTCOMES_TOTAL,
    LLM_ROUTING_SCORE,
    LLM_ROUTING_SCORE_MARGIN,
    LLM_ROUTING_SELECTED_MODELS_TOTAL,
    LLM_TOKENS_TOTAL,
    LLM_WORKFLOW_DURATION_SECONDS,
    LLM_WORKFLOW_EXECUTIONS_TOTAL,
    LLM_WORKFLOW_RETRIES_TOTAL,
    LLM_WORKFLOW_STAGE_DURATION_SECONDS,
)
from app.cost.estimator import CostEstimator
from app.gateway.gateway import llm_gateway
from app.routing.capacity_router import CapacityRoutingError
from app.gateway.latency import latency_tracker
from app.models.model_registry import get_model
from app.quality.response_guard import response_guard
from app.schemas.generate import (
    CostTelemetry,
    GenerateResponse,
    PerformanceTelemetry,
    RoutingExplanation,
    RoutingScoreBreakdown,
    UsageTelemetry,
)

logger = logging.getLogger(__name__)


def _start_workflow_span(name: str):
    """Create workflow spans without automatically recording exception messages."""

    allowed_names = {
        "workflow.execute",
        "workflow.routing",
        "workflow.model_validation",
        "workflow.generation",
        "workflow.quality_validation",
        "workflow.retry",
    }

    if name not in allowed_names:
        raise ValueError("Unsupported workflow span name")

    return trace.get_tracer(__name__).start_as_current_span(
        name,
        record_exception=False,
        set_status_on_exception=False,
    )


@contextmanager
def _observe_workflow_stage(stage: str):
    """Observe one workflow stage with bounded outcome labels."""

    allowed_stages = {
        "routing",
        "model_validation",
        "generation",
        "quality_validation",
        "retry",
    }

    if stage not in allowed_stages:
        raise ValueError("Unsupported workflow stage")

    started = time.perf_counter()
    outcome = "success"

    def set_outcome(value: str) -> None:
        nonlocal outcome

        if value not in {"success", "rejected", "failure", "timeout"}:
            raise ValueError("Unsupported workflow stage outcome")

        outcome = value

    try:
        yield set_outcome

    except CapacityRoutingError:
        outcome = "rejected"
        raise

    except (requests.Timeout, TimeoutError):
        outcome = "timeout"
        raise

    except Exception:
        outcome = "failure"
        raise

    finally:
        LLM_WORKFLOW_STAGE_DURATION_SECONDS.labels(
            workflow="llm_generation",
            stage=stage,
            status=outcome,
        ).observe(time.perf_counter() - started)


class GenerateService:
    """
    Runtime API generation service.

    Modes:
      tinyllama -> TinyLlama backend
      phi3      -> Phi-3/vLLM backend
      auto      -> LLM Gateway selects a backend

    Runtime API itself does not run llama.cpp.
    It orchestrates the GPU backend and calls the backend over HTTP.

    Prometheus instrumentation:
      - request count
      - routing decisions
      - generation failures
      - request latency
      - backend health
      - input/output/total token counts

    Cost telemetry:
      - self-hosted compute cost estimation based on
        EC2 hourly compute rate and request runtime

    Quality protection:
      - Phi-3 responses pass through a narrow deterministic terminology
        guard.
      - At most one corrective regeneration is attempted.

    Gateway:
      - request context normalization
      - request ID generation
      - existing model-router decision
      - explainable routing metadata
    """

    TINYLLAMA_URL = os.getenv(
        "TINYLLAMA_URL",
        "http://enterprise-tinyllama-gpu:8000",
    )

    VLLM_URL = os.getenv(
        "VLLM_URL",
        settings.vllm_url,
    )

    QUALITY_RETRY_SYSTEM_PROMPT = (
        "The previous answer contained an incorrect technical definition. "
        "Use these exact verified definitions: "
        "LLMOps means Large Language Model Operations. "
        "vLLM is an LLM inference and serving framework. "
        "llama.cpp is a C/C++ library for running LLMs. "
        "NVIDIA Tesla T4 has 16 GB of GDDR6 GPU memory. "
        "Do not invent alternative acronym expansions or technical facts. "
        "Answer the user's question directly and concisely."
    )

    def __init__(self):
        self.vllm_client = VLLMClient(
            self.VLLM_URL,
            settings.vllm_model_id,
        )

        self.http = requests.Session()

        self.cost_estimator = CostEstimator(
            instance_type=settings.compute_instance_type,
            hourly_cost_usd=settings.compute_hourly_cost_usd,
        )

        logger.info(
            "Runtime API initialized: tinyllama=%s vllm=%s "
            "compute_instance=%s hourly_cost_usd=%.6f",
            self.TINYLLAMA_URL,
            self.VLLM_URL,
            settings.compute_instance_type,
            settings.compute_hourly_cost_usd,
        )

    def _generate_tinyllama(
        self,
        prompt: str,
        max_output_tokens: int,
    ) -> GenerationResult:
        try:
            response = self.http.post(
                f"{self.TINYLLAMA_URL}/generate",
                json={
                    "prompt": prompt,
                    "max_output_tokens": max_output_tokens,
                },
                timeout=360,
            )

            if not response.ok:
                LLM_BACKEND_UP.labels(
                    backend="tinyllama"
                ).set(0)

                raise RuntimeError(
                    f"TinyLlama backend failed: "
                    f"{response.status_code} {response.text}"
                )

            data = response.json()

            if data.get("status") != "success":
                LLM_BACKEND_UP.labels(
                    backend="tinyllama"
                ).set(0)

                raise RuntimeError(
                    f"TinyLlama backend returned an error: {data}"
                )

            usage = data.get("usage") or {}

            input_tokens = int(
                usage.get("prompt_tokens", 0)
            )
            output_tokens = int(
                usage.get("completion_tokens", 0)
            )
            total_tokens = int(
                usage.get(
                    "total_tokens",
                    input_tokens + output_tokens,
                )
            )

            result = GenerationResult(
                text=data.get("response", "").strip(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
            )

            LLM_BACKEND_UP.labels(
                backend="tinyllama"
            ).set(1)

            return result

        except Exception:
            LLM_BACKEND_UP.labels(
                backend="tinyllama"
            ).set(0)
            raise

    def _generate_phi3(
        self,
        prompt: str,
        max_output_tokens: int,
    ) -> GenerationResult:
        try:
            result = self.vllm_client.generate(
                prompt,
                max_tokens=max_output_tokens,
            )

            tracer = trace.get_tracer(__name__)

            with _observe_workflow_stage(
                "quality_validation"
            ) as set_quality_outcome, _start_workflow_span(
                "workflow.quality_validation"
            ) as validation_span:
                validation_span.set_attribute(
                    "workflow.attempt",
                    1,
                )

                try:
                    guard = response_guard.validate(result.text)
                except (requests.Timeout, TimeoutError) as exc:
                    set_quality_outcome("timeout")
                    validation_span.set_attribute(
                        "workflow.validation_result",
                        "error",
                    )
                    validation_span.set_attribute(
                        "workflow.status",
                        "timeout",
                    )
                    validation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    validation_span.set_status(
                        Status(StatusCode.ERROR, "timeout")
                    )
                    raise
                except Exception as exc:
                    set_quality_outcome("failure")
                    validation_span.set_attribute(
                        "workflow.validation_result",
                        "error",
                    )
                    validation_span.set_attribute(
                        "workflow.status",
                        "failure",
                    )
                    validation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    validation_span.set_status(
                        Status(StatusCode.ERROR, type(exc).__name__)
                    )
                    raise

                if not guard.valid:
                    set_quality_outcome('rejected')

                validation_span.set_attribute(
                    "workflow.validation_result",
                    "valid" if guard.valid else "invalid",
                )
                validation_span.set_attribute(
                    "workflow.status",
                    "success" if guard.valid else "rejected",
                )

                if not guard.valid:
                    validation_span.set_status(
                        Status(
                            StatusCode.ERROR,
                            "quality_guard_rejected",
                        )
                    )

            if guard.valid:
                LLM_BACKEND_UP.labels(
                    backend="phi3"
                ).set(1)

                return result

            logger.warning(
                "Phi-3 response failed quality guard; "
                "starting one corrective retry"
            )

            retry_prompt = (
                f"{self.QUALITY_RETRY_SYSTEM_PROMPT}\n\n"
                f"User question:\n{prompt}"
            )

            retry_budget = min(
                max_output_tokens,
                256,
            )

            retry_outcome = "failure"

            with _observe_workflow_stage("retry"), _start_workflow_span(
                "workflow.retry"
            ) as retry_span:
                retry_started = time.perf_counter()

                retry_span.set_attribute(
                    "workflow.attempt",
                    2,
                )
                retry_span.set_attribute(
                    "workflow.retry_reason",
                    "quality_guard_rejection",
                )
                retry_span.set_attribute(
                    "workflow.status",
                    "running",
                )

                try:
                    result = self.vllm_client.generate(
                        retry_prompt,
                        max_tokens=retry_budget,
                        temperature=0.1,
                    )

                    with _observe_workflow_stage(
                        "quality_validation"
                    ) as set_retry_quality_outcome, _start_workflow_span(
                        "workflow.quality_validation"
                    ) as retry_validation_span:
                        retry_validation_span.set_attribute(
                            "workflow.attempt",
                            2,
                        )

                        try:
                            retry_guard = response_guard.validate(
                                result.text
                            )
                        except (requests.Timeout, TimeoutError) as exc:
                            set_retry_quality_outcome("timeout")
                            retry_validation_span.set_attribute(
                                "workflow.validation_result",
                                "error",
                            )
                            retry_validation_span.set_attribute(
                                "workflow.status",
                                "timeout",
                            )
                            retry_validation_span.set_attribute(
                                "error.type",
                                type(exc).__name__,
                            )
                            retry_validation_span.set_status(
                                Status(StatusCode.ERROR, "timeout")
                            )
                            raise
                        except Exception as exc:
                            set_retry_quality_outcome("failure")
                            retry_validation_span.set_attribute(
                                "workflow.validation_result",
                                "error",
                            )
                            retry_validation_span.set_attribute(
                                "workflow.status",
                                "failure",
                            )
                            retry_validation_span.set_attribute(
                                "error.type",
                                type(exc).__name__,
                            )
                            retry_validation_span.set_status(
                                Status(StatusCode.ERROR, type(exc).__name__)
                            )
                            raise

                        if not retry_guard.valid:
                            set_retry_quality_outcome("rejected")

                        retry_validation_span.set_attribute(
                            "workflow.validation_result",
                            "valid" if retry_guard.valid else "invalid",
                        )
                        retry_validation_span.set_attribute(
                            "workflow.status",
                            "success" if retry_guard.valid else "rejected",
                        )

                        if not retry_guard.valid:
                            retry_validation_span.set_status(
                                Status(
                                    StatusCode.ERROR,
                                    "quality_guard_rejected",
                                )
                            )

                    if not retry_guard.valid:
                        raise RuntimeError(
                            "Phi-3 response failed quality validation after retry"
                        )

                    retry_outcome = "success"
                    retry_span.set_attribute(
                        "workflow.status",
                        "success",
                    )

                except (requests.Timeout, TimeoutError) as exc:
                    retry_outcome = "timeout"
                    retry_span.set_attribute(
                        "workflow.status",
                        "timeout",
                    )
                    retry_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    retry_span.set_status(
                        Status(StatusCode.ERROR, "timeout")
                    )
                    raise

                except Exception as exc:
                    retry_span.set_attribute(
                        "workflow.status",
                        "failure",
                    )
                    retry_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    retry_span.set_status(
                        Status(StatusCode.ERROR, type(exc).__name__)
                    )
                    raise

                finally:
                    LLM_WORKFLOW_RETRIES_TOTAL.labels(
                        workflow="llm_generation",
                        reason="quality_guard_rejection",
                        status=retry_outcome,
                    ).inc()

                    retry_span.set_attribute(
                        "workflow.duration_seconds",
                        time.perf_counter() - retry_started,
                    )

            LLM_BACKEND_UP.labels(
                backend="phi3"
            ).set(1)

            return result

        except Exception:
            LLM_BACKEND_UP.labels(
                backend="phi3"
            ).set(0)
            raise

    @staticmethod
    def _record_token_metrics(
        selected_model: str,
        result: GenerationResult,
    ) -> None:
        LLM_INPUT_TOKENS_TOTAL.labels(
            selected_model=selected_model
        ).inc(result.input_tokens)

        LLM_OUTPUT_TOKENS_TOTAL.labels(
            selected_model=selected_model
        ).inc(result.output_tokens)

        LLM_TOKENS_TOTAL.labels(
            selected_model=selected_model
        ).inc(result.total_tokens)

        logger.info(
            "Token usage: model=%s input=%d output=%d total=%d",
            selected_model,
            result.input_tokens,
            result.output_tokens,
            result.total_tokens,
        )

    @staticmethod
    @staticmethod
    def _record_routing_metrics(
        requested_model,
        selected_model,
        decision,
    ) -> None:
        if requested_model == "auto":
            LLM_ROUTING_DECISIONS_TOTAL.labels(
                requested_model="auto",
                selected_model=selected_model,
            ).inc()

        LLM_ROUTING_SELECTED_MODELS_TOTAL.labels(
            selected_model=selected_model,
        ).inc()

        LLM_ROUTING_OUTCOMES_TOTAL.labels(
            outcome=decision.routing_outcome,
        ).inc()

        if (
            decision.routing_outcome == "capacity_override"
            and decision.capacity_from_model
            and decision.capacity_to_model
        ):
            LLM_ROUTING_CAPACITY_OVERRIDES_TOTAL.labels(
                from_model=decision.capacity_from_model,
                to_model=decision.capacity_to_model,
            ).inc()

        tiny_score = decision.tinyllama_multi_signal_score
        phi3_score = decision.phi3_multi_signal_score

        if tiny_score is not None and phi3_score is not None:
            # Prometheus/Grafana should receive finite dashboard values.
            # A capacity-exceeded model has no usable routing score, so
            # expose it as 0 and keep the actual capacity condition in the
            # dedicated capacity override/rejection metrics.
            safe_tiny_score = (
                float(tiny_score)
                if math.isfinite(float(tiny_score))
                else 0.0
            )
            safe_phi3_score = (
                float(phi3_score)
                if math.isfinite(float(phi3_score))
                else 0.0
            )

            LLM_ROUTING_SCORE.labels(
                model="tinyllama",
            ).set(safe_tiny_score)

            LLM_ROUTING_SCORE.labels(
                model="phi3",
            ).set(safe_phi3_score)

            # A score margin is meaningful only when both models have
            # finite scores. Otherwise expose 0 rather than +/-Inf.
            if math.isfinite(float(tiny_score)) and math.isfinite(float(phi3_score)):
                margin = abs(
                    float(tiny_score) - float(phi3_score)
                )
            else:
                margin = 0.0

            LLM_ROUTING_SCORE_MARGIN.set(margin)

    def generate(
        self,
        model_name: str,
        prompt: str,
        max_output_tokens: int | None = None,
    ) -> GenerateResponse:
        """Execute generation within a traced workflow lifecycle."""

        workflow_name = "llm_generation"
        started = time.perf_counter()
        outcome = "failure"

        requested_model = (model_name or "auto").lower().strip()
        if requested_model not in {"auto", "tinyllama", "phi3"}:
            requested_model = "other"

        tracer = trace.get_tracer(__name__)

        with _start_workflow_span("workflow.execute") as span:
            span.set_attribute("workflow.name", workflow_name)
            span.set_attribute("workflow.requested_model", requested_model)
            span.set_attribute("workflow.status", "running")

            try:
                response = self._execute_generation(
                    model_name,
                    prompt,
                    max_output_tokens,
                )

                outcome = "success"

                if (
                    response.routing is not None
                    and response.routing.selected_model
                    in {"tinyllama", "phi3"}
                ):
                    span.set_attribute(
                        "workflow.selected_model",
                        response.routing.selected_model,
                    )

                return response

            except CapacityRoutingError:
                outcome = "rejected"
                span.set_attribute(
                    "workflow.failure_type",
                    "capacity_routing",
                )
                span.set_status(
                    Status(StatusCode.ERROR, "capacity_rejected")
                )
                raise

            except (requests.Timeout, TimeoutError):
                outcome = "timeout"
                span.set_attribute(
                    "workflow.failure_type",
                    "timeout",
                )
                span.set_status(
                    Status(StatusCode.ERROR, "timeout")
                )
                raise

            except Exception as exc:
                outcome = "failure"
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(
                    Status(StatusCode.ERROR, type(exc).__name__)
                )
                raise

            finally:
                duration = time.perf_counter() - started

                span.set_attribute("workflow.status", outcome)
                span.set_attribute("workflow.duration_seconds", duration)

                LLM_WORKFLOW_EXECUTIONS_TOTAL.labels(
                    workflow=workflow_name,
                    status=outcome,
                ).inc()

                LLM_WORKFLOW_DURATION_SECONDS.labels(
                    workflow=workflow_name,
                    status=outcome,
                ).observe(duration)

    def _execute_generation(
        self,
        model_name: str,
        prompt: str,
        max_output_tokens: int | None = None,
    ) -> GenerateResponse:

        requested_model = (
            model_name or "auto"
        ).lower().strip()

        selected_model = None
        start = time.perf_counter()

        try:
            # -------------------------------------------------------
            # Gateway routing
            # -------------------------------------------------------
            tracer = trace.get_tracer(__name__)
            safe_requested_model = (
                requested_model
                if requested_model in {"auto", "tinyllama", "phi3"}
                else "other"
            )

            with _observe_workflow_stage("routing"), _start_workflow_span(
                "workflow.routing"
            ) as routing_span:
                routing_span.set_attribute(
                    "workflow.requested_model",
                    safe_requested_model,
                )

                try:
                    context = llm_gateway.create_context(
                        requested_model=requested_model,
                        prompt=prompt,
                        requested_output_tokens=max_output_tokens,
                    )

                    decision = llm_gateway.decide(context)
                    selected_model = decision.selected_model

                    self._record_routing_metrics(
                        requested_model=requested_model,
                        selected_model=selected_model,
                        decision=decision,
                    )

                    output_budget = decision.output_token_budget

                    safe_selected_model = (
                        selected_model
                        if selected_model in {"tinyllama", "phi3"}
                        else "other"
                    )

                    routing_span.set_attribute(
                        "workflow.selected_model",
                        safe_selected_model,
                    )
                    routing_span.set_attribute(
                        "workflow.routing_outcome",
                        decision.routing_outcome,
                    )
                    routing_span.set_attribute(
                        "workflow.status",
                        "success",
                    )

                except CapacityRoutingError as exc:
                    routing_span.set_attribute(
                        "workflow.status",
                        "rejected",
                    )
                    routing_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    routing_span.set_status(
                        Status(StatusCode.ERROR, "capacity_rejected")
                    )
                    raise

                except (requests.Timeout, TimeoutError) as exc:
                    routing_span.set_attribute(
                        "workflow.status",
                        "timeout",
                    )
                    routing_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    routing_span.set_status(
                        Status(StatusCode.ERROR, "timeout")
                    )
                    raise

                except Exception as exc:
                    routing_span.set_attribute(
                        "workflow.status",
                        "failure",
                    )
                    routing_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    routing_span.set_status(
                        Status(StatusCode.ERROR, type(exc).__name__)
                    )
                    raise

            if requested_model == "auto":
                logger.info(
                    "GATEWAY routing: request_id=%s model=%s score=%s "
                    "outcome=%s reason=%s",
                    decision.request_id,
                    selected_model,
                    decision.routing_score,
                    decision.routing_outcome,
                    decision.routing_reason,
                )
            else:
                logger.info(
                    "GATEWAY explicit model: request_id=%s model=%s",
                    decision.request_id,
                    selected_model,
                )

            # -------------------------------------------------------
            # Model validation
            # -------------------------------------------------------
            with _observe_workflow_stage("model_validation"), _start_workflow_span(
                "workflow.model_validation"
            ) as validation_span:
                validation_span.set_attribute(
                    "workflow.selected_model",
                    safe_selected_model,
                )

                try:
                    model = get_model(selected_model)

                    if model is None:
                        raise ValueError(
                            f"Model '{selected_model}' not found"
                        )

                    if not model.enabled:
                        raise ValueError(
                            f"Model '{selected_model}' is disabled"
                        )

                    validation_span.set_attribute(
                        "workflow.validation_result",
                        "valid",
                    )
                    validation_span.set_attribute(
                        "workflow.status",
                        "success",
                    )

                except (requests.Timeout, TimeoutError) as exc:
                    validation_span.set_attribute(
                        "workflow.validation_result",
                        "error",
                    )
                    validation_span.set_attribute(
                        "workflow.status",
                        "timeout",
                    )
                    validation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    validation_span.set_status(
                        Status(StatusCode.ERROR, "timeout")
                    )
                    raise

                except Exception as exc:
                    validation_span.set_attribute(
                        "workflow.validation_result",
                        "invalid",
                    )
                    validation_span.set_attribute(
                        "workflow.status",
                        "failure",
                    )
                    validation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    validation_span.set_status(
                        Status(StatusCode.ERROR, type(exc).__name__)
                    )
                    raise

            # -------------------------------------------------------
            # Inference
            # -------------------------------------------------------
            backend_name = (
                "tinyllama"
                if selected_model == "tinyllama"
                else "vllm"
                if selected_model == "phi3"
                else "other"
            )

            with _observe_workflow_stage("generation"), _start_workflow_span(
                "workflow.generation"
            ) as generation_span:
                generation_span.set_attribute(
                    "workflow.selected_model",
                    safe_selected_model,
                )
                generation_span.set_attribute(
                    "workflow.backend",
                    backend_name,
                )
                generation_span.set_attribute(
                    "workflow.output_token_budget",
                    output_budget,
                )
                generation_span.set_attribute(
                    "workflow.attempt",
                    1,
                )

                try:
                    if selected_model == "tinyllama":
                        result = self._generate_tinyllama(
                            prompt,
                            output_budget,
                        )

                    elif selected_model == "phi3":
                        result = self._generate_phi3(
                            prompt,
                            output_budget,
                        )

                    else:
                        raise ValueError(
                            "No inference engine configured"
                        )

                    generation_span.set_attribute(
                        "workflow.status",
                        "success",
                    )

                except (requests.Timeout, TimeoutError) as exc:
                    generation_span.set_attribute(
                        "workflow.status",
                        "timeout",
                    )
                    generation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    generation_span.set_status(
                        Status(StatusCode.ERROR, "timeout")
                    )
                    raise

                except Exception as exc:
                    generation_span.set_attribute(
                        "workflow.status",
                        "failure",
                    )
                    generation_span.set_attribute(
                        "error.type",
                        type(exc).__name__,
                    )
                    generation_span.set_status(
                        Status(StatusCode.ERROR, type(exc).__name__)
                    )
                    raise

            # -------------------------------------------------------
            # Success metrics
            # -------------------------------------------------------
            duration = time.perf_counter() - start

            LLM_REQUESTS_TOTAL.labels(
                requested_model=requested_model,
                selected_model=selected_model,
                status="success",
            ).inc()

            LLM_GENERATION_DURATION_SECONDS.labels(
                selected_model=selected_model
            ).observe(duration)

            # -------------------------------------------------------
            # Token telemetry
            # -------------------------------------------------------
            self._record_token_metrics(
                selected_model,
                result,
            )

            # -------------------------------------------------------
            # Latency history
            # -------------------------------------------------------
            latency_tracker.record(
                selected_model,
                duration,
            )

            logger.info(
                "Latency history: model=%s runtime=%.3fs "
                "rolling_average=%.3fs samples=%d",
                selected_model,
                duration,
                latency_tracker.average_latency(selected_model),
                latency_tracker.sample_count(selected_model),
            )

            # -------------------------------------------------------
            # Cost estimation
            # -------------------------------------------------------
            cost_estimate = self.cost_estimator.estimate(duration)

            LLM_ESTIMATED_COST_USD_TOTAL.labels(
                selected_model=selected_model
            ).inc(cost_estimate.estimated_cost_usd)

            logger.info(
                "Cost estimate: request_id=%s model=%s "
                "instance=%s runtime=%.3fs hourly_cost_usd=%.6f "
                "estimated_cost_usd=%.9f",
                decision.request_id,
                selected_model,
                cost_estimate.instance_type,
                cost_estimate.runtime_seconds,
                cost_estimate.hourly_cost_usd,
                cost_estimate.estimated_cost_usd,
            )

            logger.info(
                "Generation completed: "
                "request_id=%s requested=%s selected=%s duration=%.3fs",
                decision.request_id,
                requested_model,
                selected_model,
                duration,
            )

            routing_scores: dict[str, float] = {}
            routing_breakdown: dict[str, RoutingScoreBreakdown] = {}

            if (
                decision.tinyllama_multi_signal_score is not None
                and decision.phi3_multi_signal_score is not None
            ):
                routing_scores = {
                    "tinyllama": decision.tinyllama_multi_signal_score,
                    "phi3": decision.phi3_multi_signal_score,
                }

            if decision.tinyllama_score_breakdown is not None:
                breakdown = decision.tinyllama_score_breakdown
                routing_breakdown["tinyllama"] = (
                    RoutingScoreBreakdown(
                        base_preference=(
                            breakdown.base_preference_score
                        ),
                        capacity=breakdown.capacity_score,
                        latency=breakdown.latency_score,
                        gpu_pressure=(
                            breakdown.gpu_pressure_score
                        ),
                        total=breakdown.total_score,
                    )
                )

            if decision.phi3_score_breakdown is not None:
                breakdown = decision.phi3_score_breakdown
                routing_breakdown["phi3"] = (
                    RoutingScoreBreakdown(
                        base_preference=(
                            breakdown.base_preference_score
                        ),
                        capacity=breakdown.capacity_score,
                        latency=breakdown.latency_score,
                        gpu_pressure=(
                            breakdown.gpu_pressure_score
                        ),
                        total=breakdown.total_score,
                    )
                )

            routing_explanation = RoutingExplanation(
                selected_model=selected_model,
                reason=decision.routing_reason,
                scores=routing_scores,
                breakdown=routing_breakdown,
            )

            return GenerateResponse(
                model=model.name,
                response=result.text,
                status="success",
                usage=UsageTelemetry(
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    total_tokens=result.total_tokens,
                ),
                performance=PerformanceTelemetry(
                    latency_seconds=duration,
                ),
                cost=CostTelemetry(
                    estimated_usd=cost_estimate.estimated_cost_usd,
                ),
                routing=routing_explanation,
            )

        except CapacityRoutingError as exc:
            # Capacity rejection is a request failure, but not a
            # generation/inference failure because no backend was invoked.
            duration = time.perf_counter() - start

            failure_model = selected_model or requested_model

            LLM_ROUTING_CAPACITY_REJECTIONS_TOTAL.labels(
                requested_model=requested_model,
            ).inc()

            LLM_ROUTING_OUTCOMES_TOTAL.labels(
                outcome="capacity_rejected",
            ).inc()

            LLM_REQUESTS_TOTAL.labels(
                requested_model=requested_model,
                selected_model=failure_model,
                status="failure",
            ).inc()

            LLM_GENERATION_DURATION_SECONDS.labels(
                selected_model=failure_model
            ).observe(duration)

            logger.error(
                "Capacity routing rejected request: "
                "request_id=%s requested=%s selected=%s duration=%.3fs "
                "error_type=%s",
                (
                    decision.request_id
                    if "decision" in locals()
                    else "unavailable"
                ),
                requested_model,
                failure_model,
                duration,
                type(exc).__name__,
            )

            raise

        except Exception as exc:
            # -------------------------------------------------------
            # Failure metrics
            # -------------------------------------------------------
            duration = time.perf_counter() - start

            failure_model = selected_model or requested_model

            LLM_REQUESTS_TOTAL.labels(
                requested_model=requested_model,
                selected_model=failure_model,
                status="failure",
            ).inc()

            LLM_GENERATION_FAILURES_TOTAL.labels(
                selected_model=failure_model
            ).inc()

            LLM_GENERATION_DURATION_SECONDS.labels(
                selected_model=failure_model
            ).observe(duration)

            logger.error(
                "Generation failed: "
                "request_id=%s requested=%s selected=%s duration=%.3fs "
                "error_type=%s",
                (
                    decision.request_id
                    if "decision" in locals()
                    else "unavailable"
                ),
                requested_model,
                failure_model,
                duration,
                type(exc).__name__,
            )

            raise


generate_service = GenerateService()
