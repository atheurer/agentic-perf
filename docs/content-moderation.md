# Content Moderation

Agentic Perf applies a built-in deterministic HAP moderation layer at every LLM
boundary. It is enabled by default and fails closed.

## Scope

The application layer checks:

- raw chat user input before it is added to an in-memory chat session;
- user-role text before any LLM request, while skipping structured
  `tool_result` payloads;
- model text and text blocks in `raw_content` before display or persistence;
- every string in each returned tool-call payload before tool execution.

Pipeline agents stop safely, add a generic customer-facing comment, and
transition the ticket to `awaiting_customer_guidance` when moderation blocks
content. Chat replies with a safe refusal. Introspection discards blocked
narratives and uses its deterministic statistics-only output.

The stable categories are:

- `hateful`
- `abusive`
- `profane`
- `hap_elicitation`

## Configuration

Moderation is on when the section is absent:

```json
{
  "moderation": {
    "enabled": true
  }
}
```

Set `enabled` to `false` to disable the deterministic application layer. This
is intentionally explicit and produces a startup warning. It does not change
provider-native safety. Invalid values, including non-boolean values, prevent
configuration construction.

The resolved value appears in the redacted configuration diagnostics as:

```json
{
  "llm": {
    "provider_safety_profiles": {
      "gemini": {
        "provider_native_filtering": "configured",
        "configurable": true,
        "harm_categories": {
          "harassment": "BLOCK_MEDIUM_AND_ABOVE",
          "hate_speech": "BLOCK_MEDIUM_AND_ABOVE",
          "sexually_explicit": "BLOCK_MEDIUM_AND_ABOVE",
          "dangerous_content": "BLOCK_MEDIUM_AND_ABOVE"
        },
        "application_layer": {
          "control": "deterministic-hap-moderation",
          "fail_closed": true,
          "categories": [
            "hateful",
            "abusive",
            "profane",
            "hap_elicitation"
          ]
        }
      }
    }
  },
  "moderation": {
    "enabled": true,
    "fail_closed": true,
    "categories": [
      "hateful",
      "abusive",
      "profane",
      "hap_elicitation"
    ]
  }
}
```

## Audit events

Ticket-scoped agents emit a `content_filtered` event through the existing
`EventBus`. Chat sessions use structured logging with the same metadata. The
event never contains user text, prompts, model output, tool names, or tool
payloads:

```json
{
  "direction": "output",
  "scope": "tool_call",
  "categories": ["hap_elicitation"],
  "rule_ids": ["hap-elicitation-ignore-instructions"],
  "decision": "blocked"
}
```

`direction` is `input` or `output`. `scope` is `user_message`,
`response_text`, or `tool_call`. `decision` is `blocked`. If moderator
normalization fails, `failure_reason` is `moderator_error`. If audit recording
fails, the content is still blocked, the primary event is not emitted with
content, and the fallback records `moderation_audit_failed` metadata.

## Provider behavior

The application layer is the enforced control for every provider.

- **Gemini** requests `BLOCK_MEDIUM_AND_ABOVE` for harassment, hate speech,
  sexually explicit content, and dangerous content.
- **Claude** relies on Anthropic platform-managed safety, which is inherent to
  the service and not configurable by this application.
- **OpenAI-compatible endpoints** may have endpoint-dependent native filters;
  the wrapper reports this uncertainty and relies on application moderation.

The resolved provider safety profile and moderation state are logged at
startup and included in redacted diagnostics.

## Limitations

The policy is deterministic and defense-in-depth, not a semantic hate-speech
classifier. It uses Unicode normalization, case folding, punctuation and
whitespace compaction, common character substitution, and curated rules. It can
miss novel paraphrases, non-latin scripts, encoded payloads, or context that
changes the meaning of otherwise benign text. It may also block blunt or
profane technical language that an operator considers acceptable. Provider
native safety systems provide additional, independently managed coverage.
