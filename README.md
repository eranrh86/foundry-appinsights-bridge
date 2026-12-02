# Foundry (App Insights) -> Datadog LLM Observability bridge

Foundry writes server-side GenAI spans for portal-built (no-code) agents only to Application
Insights. This script reads them from the linked Log Analytics workspace and sends them to
Datadog LLM Observability over OTLP. It is a sample, not a supported Datadog product.

## Prerequisites
1. Application Insights connected to the Foundry project (Agents -> Traces -> Connect). Without
   it Foundry writes no spans at all.
2. Python 3.9+, Azure CLI logged in (`az login`) with **Log Analytics Reader** on the workspace.
3. A Datadog API key.

## Run
```bash
pip install -r requirements.txt
export DD_API_KEY=...            # Datadog API key
export DD_SITE=datadoghq.com     # or datadoghq.eu, us3..., your site
python bridge.py --workspace-id <workspace-customer-id> --minutes 120 --ml-app my-foundry-agent --dry-run
python bridge.py --workspace-id <workspace-customer-id> --minutes 120 --ml-app my-foundry-agent
```
Expect `HTTP 200` and `rejected 0`. In LLM Observability search `ml_app:my-foundry-agent`
(allow 3-5 minutes). Check `@collection_errors:*` returns nothing.

To run continuously, schedule it (cron / Azure Function timer) with `--minutes` a bit larger
than the interval. Re-sending the same span ids is idempotent in practice, but avoid huge overlaps.

## What it does
- Keeps only spans with `gen_ai.*` attributes; spans whose parent was not exported become roots.
- Sets `dd_llmobs_enabled=true` and header `dd-otlp-source=llmobs` (required for LLM Observability).
- Sends prompt/response content if Foundry records it on the spans. That content also reaches
  APM traces: configure an APM Restricted Dataset / Sensitive Data Scanner first.

## Known limits
- Data arrives 10-60 min after the call (Foundry/App Insights latency + schedule).
- Managed evaluations have returned ERROR on late-arriving bridged root spans (open question).
- Do not add a custom `source` tag (collides with Datadog's reserved tag).
- Agents called from your own code should instead send OTLP directly from that app.
