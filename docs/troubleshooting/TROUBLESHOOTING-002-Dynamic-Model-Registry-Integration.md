# TROUBLESHOOTING-002: Dynamic Model Registry Integration & Runtime Model Loading

**Sprint:** 6.2 – Dynamic Model Loading

**Component:** Runtime API

**Module:** TinyLlama Runtime Engine

**Status:** ✅ Resolved

**Date:** 06-Aug-2026

---

# Overview

During Sprint 6.2, the Runtime API was enhanced to support **dynamic model loading** instead of relying on a hardcoded TinyLlama model. This required introducing a centralized Model Registry, modifying the Generate Service, and refactoring the Llama Engine to load models dynamically.

While implementing this enhancement, several runtime issues were encountered. This document captures the investigation process, root causes, and final resolutions.

---

# System Architecture

## Before Enhancement

```text
Swagger
    │
    ▼
Generate Router
    │
    ▼
Generate Service
    │
    ▼
LlamaEngine
    │
    ▼
Hardcoded TinyLlama Model
```

### Limitations

- Only one model could be loaded.
- Model path was hardcoded.
- Difficult to add additional models.
- Engine was tightly coupled with TinyLlama.

---

## After Enhancement

```text
Swagger
    │
    ▼
Generate Router
    │
    ▼
Generate Service
    │
    ▼
Model Registry
    │
    ▼
ModelInfo
    │
    ▼
LlamaEngine(model_path)
    │
    ▼
Selected GGUF Model
```

### Benefits

- Dynamic model loading
- Single source of truth for model configuration
- Easily extensible for additional LLMs
- Cleaner enterprise architecture

---

# Issue 1 - Duplicate Model Registry

## Symptom

Two different registry files existed.

```
app/core/model_registry.py
```

and

```
app/models/model_registry.py
```

This caused confusion regarding which registry was actually being used by the Runtime API.

---

## Root Cause

The first registry belonged to the initial implementation using dictionaries.

The second registry introduced:

- dataclass support
- provider information
- context length
- enabled flag
- model metadata

Both implementations coexisted.

---

## Resolution

Standardized the application to use:

```
app/models/model_registry.py
```

This became the single source of truth.

The legacy registry under `app/core` should be removed after confirming no remaining imports reference it.

---

# Issue 2 - ModelInfo Object Not Subscriptable

## Error

```
TypeError:
'ModelInfo' object is not subscriptable
```

---

## Root Cause

Earlier implementation returned a dictionary.

```python
model["path"]
model["name"]
```

After migrating to a dataclass, the registry returned a `ModelInfo` object.

Dictionary syntax was no longer valid.

---

## Investigation

Verified the returned object.

```python
print(model)
print(type(model))
```

Output:

```
MODEL = ModelInfo(...)
TYPE = <class 'ModelInfo'>
```

---

## Resolution

Updated dictionary access to dataclass attributes.

Before

```python
model["path"]
model["name"]
```

After

```python
model.model_path
model.name
```

---

# Issue 3 - Incorrect Model Path

## Error

```
FileNotFoundError

Model file not found
```

---

## Root Cause

The calculated project root pointed to

```
Enterprise-AI-Platform/services/
```

instead of

```
Enterprise-AI-Platform/
```

As a result, the application searched for

```
services/models/TinyLlama/
```

instead of

```
models/TinyLlama/
```

---

## Investigation

Printed the resolved path.

```python
print(model.model_path)
```

Compared the generated path with the actual project structure.

---

## Resolution

Updated the project root.

Before

```python
PROJECT_ROOT = Path(__file__).resolve().parents[3]
```

After

```python
PROJECT_ROOT = Path(__file__).resolve().parents[4]
```

Resulting model path

```
Enterprise-AI-Platform/
└── models/
    └── TinyLlama/
        └── tinyllama-1.1b-chat-v1.0.Q4_K_M.gguf
```

---

# Issue 4 - Llama Engine Refactoring

## Previous Implementation

The engine internally determined which model to load.

```python
engine = LlamaEngine()
```

This prevented dynamic model selection.

---

## Updated Implementation

Generate Service retrieves the model from the registry.

```python
model = get_model(model_name)

engine = LlamaEngine(model.model_path)
```

Benefits

- Dynamic loading
- Loose coupling
- Better maintainability
- Multi-model ready

---

# Issue 5 - Swagger Internal Server Error

## Error

```
500 Internal Server Error
```

---

## Investigation

The following components were verified sequentially.

- Router
- Service
- Model Registry
- ModelInfo object
- Engine
- GGUF model path
- File existence
- Llama.cpp initialization

Each issue uncovered another dependency until the root causes were fully resolved.

---

# Final Validation

## Registry Loaded

```
MODEL = ModelInfo(
    name='TinyLlama',
    provider='HuggingFace',
    ...
)
```

---

## Correct Model Path

```
Loading model from:

Enterprise-AI-Platform/models/TinyLlama/
tinyllama-1.1b-chat-v1.0.Q4_K_M.gguf
```

---

## Model Loaded

```
Model loaded successfully
```

---

## Runtime API Response

HTTP Status

```
200 OK
```

Swagger Response

```json
{
    "model": "TinyLlama",
    "response": "...generated response...",
    "status": "success"
}
```

---

# Lessons Learned

- Maintain a single source of truth for configuration.
- Avoid duplicate implementations of the same module.
- When migrating from dictionaries to dataclasses, update all object access patterns.
- Validate generated file paths before loading models.
- Print intermediate values during debugging to isolate failures quickly.
- Refactor incrementally and verify functionality after each change.

---

# Business Impact

This enhancement transformed the Runtime API from a **single-model implementation** into a **dynamic model loading framework**.

The architecture now supports:

- Dynamic model selection
- Centralized model configuration
- Easier onboarding of new LLMs
- Reduced code duplication
- Better maintainability
- Enterprise-ready extensibility

Future models such as Phi-3, Gemma, Mistral, and Llama 3 can now be integrated by updating the Model Registry without changing the Runtime Engine or Generate Service.

---

# Related Sprint

| Sprint | Description | Status |
|---------|-------------|--------|
| Sprint 6.1 | Introduced Model Registry | ✅ Completed |
| Sprint 6.2 | Dynamic Model Loading | ✅ Completed |

---

# Files Modified

```
app/models/model_registry.py

app/services/generate_service.py

app/engines/llama_engine.py
```

---

# Resolution Status

**Status:** ✅ Resolved

**Verified By**

- Runtime API started successfully
- TinyLlama model loaded successfully
- Swagger `/generate` endpoint returned HTTP 200
- Dynamic model loading validated successfully

---