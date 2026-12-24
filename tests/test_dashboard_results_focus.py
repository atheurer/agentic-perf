"""Regression tests for the results-first view on clean closed tickets."""

from __future__ import annotations

import subprocess
from pathlib import Path

INDEX = Path(__file__).parents[1] / "state_store" / "static" / "index.html"


def _function_source(html: str, name: str, next_name: str) -> str:
    start = html.index(name)
    end = html.index(next_name, start)
    return html[start:end]


def _helper_script() -> str:
    html = INDEX.read_text(encoding="utf-8")
    helper = _function_source(
        html,
        "// Far-right default divider position",
        "\nasync function stopTicket(ticketId, mode)",
    )
    return (
        "const TERMINAL_STATUSES = new Set(['closed']);\n"
        "function isTerminalStatus(s) { return TERMINAL_STATUSES.has(s); }\n" + helper
    )


def _run_node(script: str) -> None:
    subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )


def test_helper_qualifies_clean_closed_tickets() -> None:
    _run_node(
        _helper_script()
        + r"""
const assert = require('node:assert/strict');
const base = { id: 'PERF-1', status: 'closed',
               custom_fields: { retrospective: { stats: { total_tool_errors: 0 },
                                                 findings: [{ severity: 'medium', category: 'prompt_gap' }] } } };
assert.equal(ticketCompletedWithoutErrors(base), true);
// No telemetry at all: no evidence of errors, qualifies.
assert.equal(ticketCompletedWithoutErrors({ status: 'closed', custom_fields: {} }), true);
// Missing retrospective stats object still qualifies.
assert.equal(ticketCompletedWithoutErrors({ status: 'closed', custom_fields: { retrospective: {} } }), true);
"""
    )


def test_helper_rejects_incomplete_or_aborted_tickets() -> None:
    _run_node(
        _helper_script()
        + r"""
const assert = require('node:assert/strict');
assert.equal(ticketCompletedWithoutErrors({ status: 'analyzing', custom_fields: {} }), false);
assert.equal(ticketCompletedWithoutErrors({ status: 'retrospective_pending', custom_fields: {} }), false);
assert.equal(ticketCompletedWithoutErrors({ status: 'closed',
                                            custom_fields: { abort_requested: true,
                                                              retrospective: { stats: { total_tool_errors: 0 } } } }), false);
assert.equal(ticketCompletedWithoutErrors(null), false);
assert.equal(ticketCompletedWithoutErrors({}), false);
"""
    )


def test_helper_rejects_error_evidence() -> None:
    _run_node(
        _helper_script()
        + r"""
const assert = require('node:assert/strict');
const closed = function(cf) { return { status: 'closed', custom_fields: cf }; };
assert.equal(ticketCompletedWithoutErrors(closed({ retrospective: { stats: { total_tool_errors: 2 } } })), false);
assert.equal(ticketCompletedWithoutErrors(closed({ retrospective: { stats: { total_tool_errors: 0 },
                                                   findings: [{ severity: 'high', category: 'tool_defect' }] } })), false);
assert.equal(ticketCompletedWithoutErrors(closed({ retrospective: { stats: { total_tool_errors: 0 },
                                                   findings: [{ severity: 'low', category: 'tool_defect' }] } })), true);
assert.equal(ticketCompletedWithoutErrors(closed({ introspection_summary: { verdict: 'needs_attention' } })), false);
assert.equal(ticketCompletedWithoutErrors(closed({ introspection_summary: { verdict: 'clean',
                                                                            stats: { total_tool_errors: 1 } } })), false);
assert.equal(ticketCompletedWithoutErrors(closed({ introspection_summary: { verdict: 'clean',
                                                                            stats: { total_tool_errors: 0 } } })), true);
assert.equal(ticketCompletedWithoutErrors(closed({ introspection: { anomalies: [{ severity: 'high', type: 'excessive_iterations' }] } })), false);
assert.equal(ticketCompletedWithoutErrors(closed({ introspection: { anomalies: [{ severity: 'medium', type: 'empty_llm_response' }] } })), true);
"""
    )


def test_results_and_analysis_details_open_for_clean_closed_tickets() -> None:
    html = INDEX.read_text(encoding="utf-8")
    assert "var resultsFocus = ticketCompletedWithoutErrors(ticket);" in html
    assert "'<details' + (resultsFocus ? ' open' : '') +" in html
    assert "Results &amp; Analysis</summary>" in html


def test_panel_divider_defaults_far_right_without_overriding_preference() -> None:
    html = INDEX.read_text(encoding="utf-8")
    fn = _function_source(
        html,
        "function initPanelDivider(ticket)",
        "\nfunction stopPolling()",
    )
    script = (
        _helper_script()
        + r"""
const store = {};
const localStorage = {
  getItem: function(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
  setItem: function(k, v) { store[k] = String(v); },
};
const elements = {
  'panel-divider': { addEventListener: function() {}, classList: { add: function() {}, remove: function() {} } },
  'detail-panels': { getBoundingClientRect: function() { return { width: 1000 }; } },
  'detail-left-panel': { style: {}, getBoundingClientRect: function() { return { width: 750 }; } },
};
const rightPanel = { style: {} };
const document = {
  getElementById: function(id) { return elements[id] || null; },
  querySelector: function() { return rightPanel; },
  body: { classList: { add: function() {}, remove: function() {} } },
};
"""
        + fn
        + r"""
const assert = require('node:assert/strict');
const cleanTicket = { status: 'closed', custom_fields: { retrospective: { stats: { total_tool_errors: 0 } } } };
const dirtyTicket = { status: 'closed', custom_fields: { retrospective: { stats: { total_tool_errors: 3 } } } };
const left = elements['detail-left-panel'];

// Clean closed ticket, no saved preference: divider defaults far right,
// and nothing is persisted as a preference.
initPanelDivider(cleanTicket);
assert.equal(left.style.flex, '0 0 75%');
assert.equal(rightPanel.style.flex, '0 0 25%');
assert.equal('panelDividerPct' in store, false);

// Saved preference always wins, even on a clean closed ticket.
left.style.flex = ''; rightPanel.style.flex = '';
store['panelDividerPct'] = '40';
initPanelDivider(cleanTicket);
assert.equal(left.style.flex, '0 0 40%');
assert.equal(rightPanel.style.flex, '0 0 60%');
assert.equal(store['panelDividerPct'], '40');

// Closed ticket with errors and no saved preference: untouched default.
left.style.flex = ''; rightPanel.style.flex = '';
delete store['panelDividerPct'];
initPanelDivider(dirtyTicket);
assert.equal(left.style.flex, '');
assert.equal(rightPanel.style.flex, '');
assert.equal('panelDividerPct' in store, false);

// Ticket not closed: untouched default.
initPanelDivider({ status: 'analyzing', custom_fields: {} });
assert.equal(left.style.flex, '');
"""
    )
    _run_node(script)
