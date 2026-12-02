"""Application Insights -> Datadog LLM Observability bridge for no-code Foundry agents.

Reads the GenAI spans Foundry writes to Application Insights (via the Log Analytics workspace)
and re-sends them to Datadog LLM Observability as OTLP. Essentials:
  * read Foundry's server-side GenAI spans from Log Analytics (AppDependencies / AppRequests)
  * keep only spans with gen_ai.* attributes; re-parent spans whose parent is not exported
  * rebuild them as OTLP protobuf, preserving trace/span ids and timestamps
  * resource attribute dd_llmobs_enabled=true + header dd-otlp-source=llmobs 
  * prompt/response content attached (inline gen_ai.*.messages; AppGenAIContent fallback)
  * POST to https://otlp.<site>/v1/traces and report Datadog's partial-success rejections

    pip install -r requirements.txt
    export DD_API_KEY=... DD_SITE=datadoghq.com        # your Datadog site, e.g. datadoghq.eu
    az login
    python bridge.py --workspace-id <LOG_ANALYTICS_WORKSPACE_CUSTOMER_ID> --minutes 120 --dry-run
    # or: --resource-group <rg> --workspace <name>   (looks the workspace id up for you)
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import requests
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

AZ = os.environ.get("AZ_CLI", "az")
INT_ATTRS = {"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.usage.total_tokens",
             "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.reasoning.output_tokens"}


def az_json(*args):
    out = subprocess.run([AZ, *args, "-o", "json"], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def query(workspace_id, kql):
    return az_json("monitor", "log-analytics", "query", "-w", workspace_id, "--analytics-query", kql)


def kv(key, value):
    if isinstance(value, bool):
        v = AnyValue(bool_value=value)
    elif isinstance(value, int):
        v = AnyValue(int_value=value)
    elif isinstance(value, float):
        v = AnyValue(double_value=value)
    else:
        v = AnyValue(string_value=str(value))
    return KeyValue(key=key, value=v)


def to_ns(ts):
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1e9)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=120)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ml-app", default="foundry-agent", help="becomes ml_app in LLM Observability")
    ap.add_argument("--workspace-id", help="Log Analytics workspace customerId (GUID)")
    ap.add_argument("--resource-group", help="used with --workspace to look up the workspace id")
    ap.add_argument("--workspace", help="Log Analytics workspace name")
    ap.add_argument("--env", default="prod", help="deployment.environment.name")
    args = ap.parse_args()

    api_key = os.environ["DD_API_KEY"]
    site = os.environ.get("DD_SITE", "datadoghq.com")
    ws = args.workspace_id
    if not ws:
        if not (args.resource_group and args.workspace):
            ap.error("pass --workspace-id, or --resource-group and --workspace")
        ws = az_json("monitor", "log-analytics", "workspace", "show", "-g", args.resource_group, "-n", args.workspace)["customerId"]

    rows = query(ws, f"""
        union AppDependencies, AppRequests
        | where TimeGenerated > ago({args.minutes}m)
        | where tostring(Properties['gen_ai.operation.name']) != ''
        | project TimeGenerated, Id, ParentId, OperationId, Name, DurationMs, Success, Properties, _ItemId
        | order by TimeGenerated asc""")

    # Content fallback: newer Foundry builds move prompt/response text to AppGenAIContent and
    # leave only _MS.GenAIContentId on the span. Join it back if the inline attributes are absent.
    content = {}
    try:
        for c in query(ws, f"AppGenAIContent | where TimeGenerated > ago({args.minutes}m) | project Id = tostring(Properties['_MS.GenAIContentId']), Properties"):
            content[c["Id"]] = json.loads(c["Properties"] or "{}")
    except subprocess.CalledProcessError:
        pass  # table absent: content is inline

    ids = {r["Id"] for r in rows}
    spans, reparented, content_joined = [], 0, 0
    for r in rows:
        props = json.loads(r["Properties"] or "{}")
        attrs = {k: v for k, v in props.items() if k.startswith("gen_ai.")}
        if "gen_ai.input.messages" not in attrs and props.get("_MS.GenAIContentId") in content:
            extra = content[props["_MS.GenAIContentId"]]
            attrs.update({k: v for k, v in extra.items() if k.startswith("gen_ai.")})
            content_joined += 1
        for k in list(attrs):
            if k in INT_ATTRS:
                try:
                    attrs[k] = int(float(attrs[k]))          # App Insights stores numbers as strings
                except (TypeError, ValueError):
                    attrs.pop(k)

        parent = r["ParentId"] if r["ParentId"] in ids else ""
        if r["ParentId"] and not parent:
            reparented += 1                                  # parent not exported -> becomes a root

        start = to_ns(r["TimeGenerated"])
        span = Span(
            trace_id=bytes.fromhex(r["OperationId"]),
            span_id=bytes.fromhex(r["Id"]),
            parent_span_id=bytes.fromhex(parent) if parent else b"",
            name=r["Name"],
            kind=Span.SPAN_KIND_CLIENT,
            start_time_unix_nano=start,
            end_time_unix_nano=start + int(float(r["DurationMs"] or 0) * 1e6),
            attributes=[kv(k, v) for k, v in attrs.items()]
                       + [kv("telemetry.route", "appinsights-bridge"), kv("foundry.channel", props.get("microsoft.channel.name", ""))],
            status=Status(code=Status.STATUS_CODE_OK if str(r["Success"]).lower() == "true" else Status.STATUS_CODE_ERROR),
        )
        spans.append(span)

    req = ExportTraceServiceRequest(resource_spans=[ResourceSpans(
        resource=Resource(attributes=[
            kv("service.name", args.ml_app),                 # becomes ml_app
            kv("dd_llmobs_enabled", True),                   # turns LLM Obs conversion on
            kv("deployment.environment.name", args.env),
            kv("service.version", "appinsights-bridge-1.0.0"),
        ]),
        scope_spans=[ScopeSpans(spans=spans)],
    )])
    body = req.SerializeToString()
    print(f"read {len(rows)} gen_ai spans from App Insights | re-parented {reparented} | content joined {content_joined} | {len(body)} bytes")
    if args.dry_run or not spans:
        return

    resp = requests.post(
        f"https://otlp.{site}/v1/traces",
        data=body,
        headers={"Content-Type": "application/x-protobuf", "dd-api-key": api_key, "dd-otlp-source": "llmobs"},
        timeout=60,
    )
    rejected = ""
    if resp.content:
        try:
            ps = ExportTraceServiceResponse.FromString(resp.content).partial_success
            rejected = f" | rejected {ps.rejected_spans} {ps.error_message!r}"
        except Exception:
            rejected = f" | body {resp.text[:200]!r}"
    print(f"POST otlp.{site}/v1/traces -> HTTP {resp.status_code}{rejected} | exported {len(spans)} spans")
    if resp.status_code >= 300:
        sys.exit(1)


if __name__ == "__main__":
    main()
