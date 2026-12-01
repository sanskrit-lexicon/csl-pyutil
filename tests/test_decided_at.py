# -*- coding: utf-8 -*-
"""Voter-fatigue remedy card 3 (04-09-2026): record decided_at in exported
decisions.json payloads so vote latency is measurable across every export
path (download, autosave, strict, hand-in) without breaking donor parity.
"""
from test_review_sheet import _config, _items, render_review_sheet
from csl_pyutil import render_review_sheet as _render_raw


def test_decided_at_in_download_and_handin_payloads():
    out = render_review_sheet(_items(), _config())
    # downloadBtn, autosave exportPayload, and V12 handinBtn each emit a payload
    assert out.count("decided_at: new Date().toISOString(),") >= 3
    assert "sheet_id: SHEET_ID," not in out.replace(
        "sheet_id: SHEET_ID, decided_at: new Date().toISOString(),", ""
    )


def test_decided_at_coexists_with_context_and_strict():
    ctx = {"handoff": "H2707", "repo": "gasyoun/BookIndex"}
    out = render_review_sheet(
        _items(),
        _config(context=ctx, strict_review={"reviewer": "MG"}),
    )
    assert out.count("sheet_id: SHEET_ID, context: CONTEXT, decided_at: new Date().toISOString(),") >= 3
    assert "sheet_id: SHEET_ID," not in out.replace(
        "sheet_id: SHEET_ID, context: CONTEXT, decided_at: new Date().toISOString(),", ""
    )


def test_decided_at_absent_from_donor_fixture_path():
    out = _render_raw(_items(), _config(), extras=False)
    assert "decided_at" not in out
