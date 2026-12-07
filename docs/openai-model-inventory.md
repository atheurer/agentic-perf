# OpenAI GPT-6+ model inventory

Status: current. Audited against the official OpenAI model and pricing pages on
2026-12-06. Scope is GPT-6 and newer text/reasoning models that can be used by
agentic-perf's OpenAI provider through the Chat Completions or Responses API.
GPT-5.x and older models remain in `providers/cost/pricing.yaml` for
compatibility and historical cost estimation but are outside this inventory's
completeness guarantee.

## Sources

- Model IDs, capabilities, and native context windows:
  <https://developers.openai.com/api/docs/models>
- Token prices and long-context thresholds:
  <https://developers.openai.com/api/docs/pricing>

## Inventory

Rates are USD per 1M tokens. All listed models use a long-context threshold of
272K input tokens. "Cache read" and "cache write" are the short-context rates.

| Model | Context | Input | Output | Cache read | Cache write | Long input | Long output | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `gpt-6.2-astra` | 1,050,000 | $8.00 | $40.00 | $0.40 | $10.00 | $16.00 | $60.00 | Flagship |
| `gpt-6.2-sol` | 1,050,000 | $2.00 | $10.00 | $0.10 | $2.50 | $4.00 | $15.00 | Balanced |
| `gpt-6.1-terra` | 1,050,000 | $1.00 | $5.00 | $0.05 | $1.25 | $2.00 | $7.50 | Fast |
| `gpt-6-astra` | 1,050,000 | $10.00 | $50.00 | $1.00 | $12.50 | $20.00 | $75.00 | Previous flagship |
| `gpt-6.1-sol` | 1,050,000 | $2.00 | $10.00 | $0.10 | $2.50 | $4.00 | $15.00 | Previous balanced |
| `gpt-6-sol` | 1,050,000 | $2.00 | $10.00 | $0.20 | $2.50 | $4.00 | $15.00 | Previous balanced |
| `gpt-6-luna` | 1,050,000 | $0.10 | $0.50 | $0.01 | $0.125 | $0.20 | $0.75 | Cost-efficient |
| `gpt-6-cyber` | 1,050,000 | $20.00 | $100.00 | $2.00 | $25.00 | $40.00 | $150.00 | Daybreak Red plus model approval |
| `gpt-6-rosalind` | 1,050,000 | $10.00 | $50.00 | $1.00 | $12.50 | $20.00 | $75.00 | GPT-Rosalind Research access |

`gpt-6-rosalind` has published token prices but no standalone OpenAI model
page. Its context window follows the GPT-6 family described in the GPT-Rosalind
access documentation.

## Access-gated variants

OpenAI publishes lower-level configurations with the same token economics as
their base model, including:

- `gpt-6.2-astra-law`
- `gpt-6.2-astra-healthcare`
- `gpt-6.2-sol-healthcare`
- `gpt-6-astra-law`
- `gpt-6-astra-healthcare`
- `gpt-6.1-sol-healthcare`

These variants inherit pricing and context metadata through the longest-prefix
match in `providers/cost/__init__.py`. `tests/test_openai_gpt6_inventory.py`
verifies that inheritance.

## Maintenance

When OpenAI adds or reprices a GPT-6-or-newer text/reasoning model:

1. Update `providers/cost/pricing.yaml` with the short-context rates, the
   272K long-context tier when documented, and the native `context_window`.
2. Add or update the model in `GPT6_PLUS_MODELS` in
   `tests/test_openai_gpt6_inventory.py`.
3. Update this table and the audit date.
4. Run `pytest -q tests/test_openai_gpt6_inventory.py`.
5. Run the broader cost and context suites before merging.

Do not use the conservative 128K fallback for a known GPT-6-or-newer model.
That fallback is only for models that cannot be identified from bundled
metadata.
