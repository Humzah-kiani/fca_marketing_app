import pytest

import fca_monitor


def test_add_rulebook_section_persists_valid_fca_markdown_entry(monkeypatch):
    entry = (
        "**COBS 11 — Records and compliance monitoring** — "
        "[https://www.handbook.fca.org.uk/handbook/COBS/11/]"
        "(https://www.handbook.fca.org.uk/handbook/COBS/11/)"
    )
    inserted = {}
    monkeypatch.setattr(fca_monitor, "fetch_one", lambda *_args: None)

    def fake_execute(query, params):
        inserted.update(query=query, params=params)

    monkeypatch.setattr(fca_monitor, "execute", fake_execute)

    section_key = fca_monitor.add_rulebook_section(entry)

    assert section_key.startswith("CUSTOM_")
    assert inserted["params"] == (
        section_key,
        "COBS 11 — Records and compliance monitoring",
        "https://www.handbook.fca.org.uk/handbook/COBS/11/",
    )
    assert "INSERT INTO fca_sections" in inserted["query"]


def test_add_rulebook_section_rejects_malformed_or_non_fca_entries():
    invalid_entries = [
        "COBS 11 — Records and compliance monitoring",
        (
            "**COBS 11** — [https://www.handbook.fca.org.uk/handbook/COBS/11/]"
            "(https://example.com/)"
        ),
        "**Other rulebook** — [https://example.com/rules](https://example.com/rules)",
    ]

    for entry in invalid_entries:
        with pytest.raises(ValueError):
            fca_monitor.add_rulebook_section(entry)


def test_add_rulebook_section_rejects_duplicate_url(monkeypatch):
    entry = (
        "**COBS 11 — Records and compliance monitoring** — "
        "[https://www.handbook.fca.org.uk/handbook/COBS/11/]"
        "(https://www.handbook.fca.org.uk/handbook/COBS/11/)"
    )
    monkeypatch.setattr(
        fca_monitor,
        "fetch_one",
        lambda *_args: {"section_key": "COBS_11"},
    )
    monkeypatch.setattr(
        fca_monitor,
        "execute",
        lambda *_args: pytest.fail("Duplicate rulebook should not be inserted"),
    )

    with pytest.raises(ValueError, match="already being monitored"):
        fca_monitor.add_rulebook_section(entry)


def test_check_for_updates_bulk_flags_affected_posts(monkeypatch):
    section = {
        "id": 5,
        "section_key": "COBS_4",
        "section_name": "COBS 4",
        "url": "https://example.com/cobs",
        "content_hash": "old-hash",
    }
    statements = []
    monkeypatch.setattr(fca_monitor, "ensure_sections_seeded", lambda: None)
    monkeypatch.setattr(fca_monitor, "fetch_all", lambda *_args: [section])
    monkeypatch.setattr(fca_monitor, "_fetch_text", lambda _url: "updated guidance")

    def fake_execute(query, params=None, returning=False):
        statements.append((query, params))
        if "INSERT INTO fca_change_log" in query:
            return {"id": 23}

    monkeypatch.setattr(fca_monitor, "execute", fake_execute)

    def fake_fetch_one(query, params=None):
        statements.append((query, params))
        return {"flagged_count": 4}

    monkeypatch.setattr(fca_monitor, "fetch_one", fake_fetch_one)

    changes = fca_monitor.check_for_updates()

    assert changes == [
        {
            "section": "COBS 4",
            "url": "https://example.com/cobs",
            "change_log_id": 23,
            "flagged_count": 4,
        }
    ]
    bulk_query, params = next(
        item for item in statements if "inserted_flags AS" in item[0]
    )
    assert "fca_sections_snapshot @> jsonb_build_object(%s, %s)" in bulk_query
    assert params == ("COBS_4", "old-hash", 23)
