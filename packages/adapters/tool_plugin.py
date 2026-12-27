"""Register the tool selector and authenticated WorkPAL resource tools."""

import json
from pathlib import Path

from packages.adapters.chat_context import ASSISTANT_TOOLS

BRIDGE = """
import { tool } from "@opencode-ai/plugin"
import { readFileSync } from "node:fs"
export const z = tool.schema
export function define(name, description, args) {
  return tool({
    description, args,
    async execute(input, ctx) {
      const base=process.env.INTERNAL_API_BASE_URL
      const secret=readFileSync("/turn/.tool-key", "utf8")
      if(!secret || !/^http:\\/\\/127\\.0\\.0\\.1:\\d+\\/internal\\/v1$/.test(base||'') ||
         !ctx.sessionID || !ctx.messageID || !ctx.callID || (name!=="load_tools" && ctx.agent!=="assistant")) {
        throw Error("工具缺少可验证的执行环境")
      }
      const response = await fetch(base+"/assistant/tools/"+name, {
        method:"POST", redirect:"error", signal:ctx.abort,
        headers:{"Content-Type":"application/json","X-WorkPAL-Tool-Key":secret},
        body:JSON.stringify({session_id:ctx.sessionID,assistant_id:ctx.messageID,
                             call_id:ctx.callID,arguments:input})
      })
      const data=await response.json()
      if(!response.ok) throw Error(data.error?.message||"工具调用失败")
      if (name === "inspect_visual") return {output:data.output, attachments:data.attachments}
      return JSON.stringify(data)
    }
  })
}
"""


def literal(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def shape(schema, definitions):
    required = schema.get("required", ())
    fields = []
    for name, field in schema.get("properties", {}).items():
        rule = expression(field, definitions)
        if name not in required:
            rule += ".optional()"
        fields.append(literal(name) + ":" + rule)
    return "{" + ",".join(fields) + "}"


def expression(field, definitions):
    kind = field.get("type")
    if ref := field.get("$ref"):
        rule = expression(definitions[ref.rsplit("/", 1)[1]], definitions)
    elif "anyOf" in field:
        rule = "z.union([" + ",".join(expression(v, definitions) for v in field["anyOf"]) + "])"
    elif "enum" in field:
        values = field["enum"]
        if not values:
            raise ValueError("Tool parameters must not declare an empty enum")
        # Zod's array form of enum accepts strings only. A numeric list silently
        # becomes an empty JSON Schema enum, which breaks grammar compilation.
        if all(isinstance(v, str) for v in values):
            rule = "z.enum(" + literal(values) + ")"
        else:
            rules = ["z.literal(" + literal(v) + ")" for v in values]
            rule = rules[0] if len(rules) == 1 else "z.union([" + ",".join(rules) + "])"
    elif "const" in field:
        rule = "z.literal(" + literal(field["const"]) + ")"
    elif kind == "object":
        if "properties" in field:
            rule = "z.strictObject(" + shape(field, definitions) + ")"
        else:
            inner = field.get("additionalProperties", {})
            value = expression(inner, definitions) if isinstance(inner, dict) else "z.unknown()"
            rule = "z.record(z.string()," + value + ")"
    elif kind == "array":
        rule = "z.array(" + expression(field.get("items", {}), definitions) + ")"
    else:
        rule = {
            "integer": "z.number().int()",
            "number": "z.number()",
            "string": "z.string()",
            "boolean": "z.boolean()",
            "null": "z.null()",
            None: "z.unknown()",
        }[kind]
    for key, fn in (
        ("minimum", "min"),
        ("maximum", "max"),
        ("minLength", "min"),
        ("maxLength", "max"),
        ("minItems", "min"),
        ("maxItems", "max"),
    ):
        if key in field:
            rule += f".{fn}({literal(field[key])})"
    if field.get("description"):
        rule += ".describe(" + literal(field["description"]) + ")"
    return rule


def install_tools(profile: Path):
    base = profile / ".opencode"
    target = base / "tools"
    if base.is_symlink() or target.is_symlink():
        raise ValueError("Invalid tool directory")
    target.mkdir(mode=0o700, parents=True)
    (base / "workpal.ts").write_text(BRIDGE, encoding="utf-8")
    for name, (title, description, model) in ASSISTANT_TOOLS.items():
        schema = model.model_json_schema()
        args = shape(schema, schema.get("$defs", {}))
        body = (
            'import {define,z} from "../workpal.ts"\n'
            f"export default define({literal(name)},{literal(title + '。' + description)},{args})\n"
        )
        (target / f"workpal_{name}.ts").write_text(body, encoding="utf-8")
