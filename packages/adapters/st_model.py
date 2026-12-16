"""One constrained response per ST stage, using the configured compatible model.

See https://docs.vllm.ai/en/stable/features/structured_outputs/ . No tools,
conversation history, or automatic HTTP retries are sent to this endpoint.
"""

import json
import os
import re
from pathlib import Path

import httpx
from pydantic import ValidationError

from packages.adapters.model_config import PROJECT_PROVIDER, load_project_model
from packages.contracts.st_code import STProjectRepair, STRepairStage
from packages.domain.core import DomainError
from packages.workpal import configuration


def model_connection(settings):
    try:
        if settings.model_services:
            connection = next(item.connection for item in settings.model_services
                              if (item.connection.provider, item.connection.model) == (settings.provider, settings.model))
            if not connection.base_url:
                raise ValueError()
            return connection.base_url + "/chat/completions", connection.api_key
        if settings.provider == PROJECT_PROVIDER:
            project_model = load_project_model()
            if not project_model or project_model.model != settings.model:
                raise ValueError()
            return project_model.base_url + "/chat/completions", project_model.api_key
        config = json.loads(Path(os.environ["DEMO_PROVIDER_CONFIG"]).read_text())
        options = config["provider"][settings.provider]["options"]
        url = options["baseURL"].rstrip("/") + "/chat/completions"
        key = options.get("apiKey", "")
        variable = re.fullmatch(r"\{env:([A-Za-z_][A-Za-z_0-9]*)\}", key)
        if variable:
            key = os.environ[variable[1]]
        if not url.startswith(("http://", "https://")) or not key:
            raise ValueError()
        return url, key
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        raise DomainError(
            "ST_MODEL_NOT_CONFIGURED", "ST 模型服务配置不完整，请检查平台模型配置。", 503
        ) from None


async def generate(settings, schema, payload, instruction, request_id):
    url, key = model_connection(settings)
    output_schema = schema.model_json_schema()
    if schema in (STRepairStage, STProjectRepair):
        # Keep historical checkpoints/contracts compatible while constraining new
        # model prose. The replacement code retains its existing size allowance.
        output_schema["$defs"]["STProjectEdit" if schema is STProjectRepair else "STSourceEdit"]["properties"]["explanation"]["maxLength"] = 240
        if plan := payload.get("single_edit_repair"):
            output_schema["properties"]["edits"].update(minItems=0 if schema is STProjectRepair else 1, maxItems=1)
            edit = output_schema["$defs"]["STProjectEdit" if schema is STProjectRepair else "STSourceEdit"]["properties"]
            edit["line_start"]["const"] = plan["line_start"]
            edit["line_end"]["const"] = plan["line_end"]
            edit["bug_ids"]["items"]["enum"] = plan["allowed_bug_ids"]
    if schema.__name__ in {"STProjectChunkResult", "STProjectRepair"}:
        for name in ("chunk_id", "source_sha256"):
            output_schema["properties"][name]["const"] = payload[name]
        for definition, fields in (("STProjectLocalFinding", ("line_start", "line_end")),
                                   ("STProjectComment", ("line",)),
                                   ("STProjectEdit", ("line_start", "line_end"))):
            if definition in output_schema.get("$defs", {}):
                for field in fields:
                    output_schema["$defs"][definition]["properties"][field].update(
                        minimum=payload["line_start"], maximum=payload["line_end"])
    if schema.__name__ == "STProjectChunkResult":
        actions = set(payload.get('actions', []))
        output_schema['properties']['findings']['maxItems'] = 5 if actions.intersection({'review', 'fix'}) else 0
        output_schema['properties']['comments']['maxItems'] = 12 if 'comment' in actions else 0
        finding = output_schema['$defs']['STProjectLocalFinding']
        finding['required'] = list(dict.fromkeys(finding['required'] + ['category', 'repair_scope']))
    if schema.__name__ == "STProjectIntegration":
        output_schema["$defs"]["STProjectCrossFinding"]["properties"]["path"]["enum"] = payload["allowed_paths"]
        output_schema["$defs"]["STProjectTest"]["properties"]["paths"]["items"]["enum"] = payload["allowed_paths"]
        actions = set(payload.get('actions', []))
        output_schema['properties']['findings']['maxItems'] = 4 if payload.get('dependencies') and actions.intersection({'review', 'fix'}) else 0
        output_schema['properties']['tests'].update(minItems=1 if 'test' in actions else 0, maxItems=6 if 'test' in actions else 0)
        ids = [b['id'] for b in payload.get('file_findings', [])]
        related = output_schema['$defs']['STProjectTest']['properties']['related_bug_ids']
        if ids:
            related['items']['enum'] = ids
        else:
            related['maxItems'] = 0
    body = dict(
        model=settings.model,
        temperature=0.0,
        max_tokens=6144 if schema.__name__.startswith("STProject") else 4096,
        chat_template_kwargs={"enable_thinking": False},
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "schema": output_schema,
                "strict": True,
            },
        },
        messages=[
            {"role": "system", "content": instruction},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
        ],
    )
    service = next((item for item in settings.model_services
                    if (item.connection.provider, item.connection.model) == (settings.provider, settings.model)), None)
    if service or settings.provider == PROJECT_PROVIDER:
        # The project's compatible API uses top-level extra_body fields rather
        # than the legacy vLLM chat template extension.
        body.pop("chat_template_kwargs")
        connection = service.connection if service else load_project_model()
        # Native options can include provider-specific fields. The ST contract
        # owns the target model, messages and non-streaming response schema.
        body.update({k: v for k, v in connection.extra_body.items()
                     if k not in {"model", "messages", "stream", "response_format"}})
        body["model"] = connection.api_model or connection.model
        # OpenCode's compatible SDK uses the camelCase option for this wire field.
        if "reasoningEffort" in body:
            body.setdefault("reasoning_effort", body.pop("reasoningEffort"))
        # This endpoint uses its own structured response contract, outside OpenCode.
        cap = connection.output_tokens or min(connection.context_tokens, 8192)
        body["max_tokens"] = min(cap, body["max_tokens"] + max(0, cap - 8192))
        # Structured ST stages use a non-streaming response without reasoning text.
        if service and body.get("enable_thinking"):
            body["enable_thinking"] = False
            if "reasoning_effort" in body:
                body["reasoning_effort"] = "none"
    if schema.__name__.startswith("STProject") and sum(len(m["content"].encode()) for m in body["messages"]) > 25500:
        raise DomainError("ST_CONTEXT_BUDGET", "本阶段输入超过模型上下文预算，未发送推理请求。", 422)
    try:
        async with httpx.AsyncClient(trust_env=bool(service and service.mode == "api"), timeout=configuration()["engineering"]["model_seconds"]) as client:
            async with client.stream(
                "POST",
                url,
                json=body,
                headers={"Authorization": "Bearer " + key, "X-Request-ID": request_id},
            ) as response:
                if response.status_code != 200:
                    raise DomainError(
                        "ST_MODEL_PROTOCOL_ERROR",
                        f"ST 模型服务返回 HTTP {response.status_code}，未自动重发。",
                        503,
                    )
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > 2_000_000:
                        raise DomainError(
                            "ST_MODEL_PROTOCOL_ERROR", "ST 模型响应过大，已停止读取。", 503
                        )
                    chunks.append(chunk)
        value = json.loads(b"".join(chunks))
        choice = value["choices"][0]
        if choice["finish_reason"] != "stop":
            raise DomainError(
                "ST_OUTPUT_INVALID",
                "当前阶段输出达到长度限制或未完整结束，请精简当前阶段结果。",
                503,
            )
        if choice["message"].get("tool_calls"):
            raise DomainError("ST_OUTPUT_INVALID", "本阶段不能调用工具。", 503)
        return schema.model_validate_json(choice["message"]["content"])
    except httpx.HTTPError:
        raise DomainError(
            "ST_RESULT_UNKNOWN", "ST 模型请求连接中断或超时，结果未知；未自动重发。", 503
        ) from None
    except ValidationError as exc:
        detail = "; ".join(
            ".".join(map(str, item["loc"])) + ": " + item["msg"]
            for item in exc.errors(include_input=False)[:4]
        )
        raise DomainError("ST_OUTPUT_INVALID", detail[:1500], 503) from None
    except (ValueError, KeyError, TypeError, IndexError):
        raise DomainError(
            "ST_OUTPUT_INVALID", "模型响应未返回完整的当前阶段 JSON 对象。", 503
        ) from None
