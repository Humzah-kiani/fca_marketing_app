import fca_monitor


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
