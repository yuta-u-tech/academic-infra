"""学習履歴の追記イベント(history)。

正本はイベントの追記ログで、skill_state / review_queue はそこから再計算できる
派生値であることを、実際の study.answer()/grade() が作る DB と突き合わせて保証する。
"""

import pytest

from acenglish import history, study
from acenglish.db import connect
from acenglish.fetch import import_toeic_part5
from acenglish.items import GrammarItem

ITEM = GrammarItem.model_validate(
    {
        "sentence": "The manager ____ the report yesterday.",
        "choices": ["submit", "submits", "submitted", "submitting"],
        "answer_index": 2,
        "explanation": "過去の出来事なので過去形。",
        "point": "時制",
        "pattern": "A",
        "pattern_note": "同じ語(submit)の語形違いのみで構成しているため。",
    }
)


@pytest.fixture
def db(tmp_path):
    connection = connect(tmp_path / "english.db")
    import_toeic_part5(connection, "20260809", [ITEM])
    yield connection
    connection.close()


def _play(db):
    """正答・誤答・ヒント有り・自己申告つきを混ぜた履歴を、実コードで作る。"""
    session = study.start_session(db, "english")
    item_id = db.execute("SELECT id FROM generated_item LIMIT 1").fetchone()["id"]
    first = study.answer(db, session, item_id, "2", 4_000)
    study.grade(db, first.attempt_id, 2)
    study.answer(db, session, item_id, "0", 12_000, hint_used=True)
    study.answer(db, session, item_id, "2", 30_000, retry_count=1)
    again = study.answer(db, session, item_id, "2", 5_000)
    study.grade(db, again.attempt_id, 0)
    study.end_session(db, session)


def _assert_replay_matches_db(db):
    state, queue = history.replay(history.export_events(db))
    for row in db.execute("SELECT * FROM skill_state"):
        got = state[(row["domain"], row["sub_skill"], row["target_ref"])]
        for field in ("mastery", "hint_rate", "error_streak", "attempts", "retention_days", "latency_ms_p50", "confidence"):
            assert got[field] == pytest.approx(row[field]), field
    for row in db.execute(
        "SELECT rq.*, gi.review_id AS rid, gi.kind AS gk, gi.created_at AS gic, gi.payload AS gp FROM review_queue rq JOIN generated_item gi ON gi.id = rq.item_id"
    ):
        got = queue[history.item_ref(row["rid"], row["gk"], row["gic"], row["gp"])]
        assert (got["interval"], got["repetitions"]) == (row["interval"], row["repetitions"])
        assert got["ease_factor"] == pytest.approx(row["ease_factor"])


def test_replay_reproduces_skill_state_and_review_queue(db):
    _play(db)
    _assert_replay_matches_db(db)


def test_export_separates_answer_time_confidence_from_grade(db):
    _play(db)
    events = history.export_events(db)
    attempts = [e for e in events if e["type"] == "attempt"]
    grades = [e for e in events if e["type"] == "grade"]

    assert len(attempts) == 4 and len(grades) == 2
    # 回答時の自信は空のまま。自己申告は別イベントとして残る
    assert all(a["self_confidence"] is None for a in attempts)
    assert {g["attempt_uid"] for g in grades} <= {a["uid"] for a in attempts}


def test_events_have_stable_unique_uids(db):
    _play(db)
    uids = [e["uid"] for e in history.export_events(db) if "uid" in e]
    assert len(uids) == len(set(uids))
    assert uids == [e["uid"] for e in history.export_events(db) if "uid" in e]


def test_jsonl_roundtrip_by_month_and_dedup(tmp_path, db):
    _play(db)
    events = history.export_events(db)
    history.append_events(tmp_path, events)
    history.append_events(tmp_path, events)  # 再実行しても二重に記録されない

    loaded = history.load_events(tmp_path)
    assert loaded == events
    # 日ごとのファイル（書いたあと変わらない・sparse-checkout で日単位に絞れる）
    assert list(tmp_path.glob("attempts/????-??/??.jsonl"))
    assert list(tmp_path.glob("sessions/????-??/??.jsonl"))
    _assert_replay_matches_db_from(loaded, db)


def _assert_replay_matches_db_from(events, db):
    state, _ = history.replay(events)
    assert len(state) == db.execute("SELECT count(*) FROM skill_state").fetchone()[0]


def test_unknown_event_type_is_rejected():
    with pytest.raises(ValueError):
        history.replay([{"type": "mystery", "uid": "x"}])


# --- study.py の出口での追記 ---------------------------------------------------

def test_study_appends_events_when_history_dir_is_set(tmp_path, db, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("ACENGLISH_HISTORY_DIR", str(log))
    _play(db)

    logged = history.load_events(log)
    assert [e["type"] for e in logged].count("attempt") == 4
    assert [e["type"] for e in logged].count("grade") == 2
    # 実時間の追記ログから再計算しても、DB と一致する
    _assert_replay_matches_db_from_events(logged, db)


def _assert_replay_matches_db_from_events(events, db):
    state, _ = history.replay(events)
    for row in db.execute("SELECT * FROM skill_state"):
        got = state[(row["domain"], row["sub_skill"], row["target_ref"])]
        assert got["mastery"] == pytest.approx(row["mastery"])


def test_live_log_equals_export_so_migration_is_idempotent(tmp_path, db, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("ACENGLISH_HISTORY_DIR", str(log))
    _play(db)

    # 後から全件エクスポートして追記しても、同じ uid は二重にならない
    assert history.append_events(log, history.export_events(db)) == 0


def test_nothing_is_written_without_the_env_var(tmp_path, db, monkeypatch):
    monkeypatch.delenv("ACENGLISH_HISTORY_DIR", raising=False)
    _play(db)
    assert not list(tmp_path.glob("**/*.jsonl"))


def test_logging_failure_does_not_break_learning(tmp_path, db, monkeypatch, capsys):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x")
    monkeypatch.setenv("ACENGLISH_HISTORY_DIR", str(blocked))
    _play(db)  # 例外にならない

    assert db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 4
    assert "history" in capsys.readouterr().err


# --- 問題(generated_item)の書き出し -------------------------------------------

def test_items_export_keeps_payload_and_ref_matches_attempts(tmp_path, db):
    _play(db)
    items = history.export_items(db)
    refs = {i["item_ref"] for i in items}

    assert len(items) == db.execute("SELECT count(*) FROM generated_item").fetchone()[0]
    assert len(refs) == len(items)
    assert {e["item_ref"] for e in history.export_events(db) if e["type"] == "attempt"} <= refs

    assert history.append_items(tmp_path, items) == len(items)
    assert history.append_items(tmp_path, items) == 0  # 再実行は二重にならない
    assert history.load_items(tmp_path) == items


# --- 日ごとの分割とチェックポイント --------------------------------------------

def _synthetic_events():
    """3日にまたがる履歴。2日目に自己申告つき、3日目は同じ問題への再回答。"""
    base = {
        "type": "attempt", "session_uid": "s", "item_ref": "r1@vocab@t@x", "review_id": "r1",
        "domain": "vocabulary", "sub_skill": "recall", "response": "a", "elapsed_ms": 3000,
        "retry_count": 0, "error_cause": None, "edit_distance": None, "days_since_last": 1.0,
        "hint_used": False, "self_confidence": None,
    }
    def attempt(n, day, correct, ms):
        return {**base, "uid": f"a{n}", "created_at": f"2026-12-0{day}T09:00:0{n}+00:00", "correct": correct, "elapsed_ms": ms}
    return [
        {"type": "session", "uid": "s", "course_id": "english", "started_at": "2026-12-01T08:00:00+00:00", "ended_at": None, "note": None},
        attempt(1, 1, True, 2000),
        attempt(2, 2, False, 9000),
        {"type": "grade", "uid": "a2:grade", "attempt_uid": "a2", "confidence": 0.34, "created_at": "2026-12-02T09:00:05+00:00"},
        attempt(3, 3, True, 4000),
        attempt(4, 3, True, 6000),
    ]


def test_replay_from_snapshot_equals_full_replay():
    events = _synthetic_events()
    full = history.replay(events)

    snapshot = history.build_snapshot(events, through="2026-12-02")
    later = [e for e in events if history.event_date(e) > "2026-12-02"]
    assert len(later) < len(events)  # 実際に読む量が減っている

    assert history.replay(later, snapshot=snapshot) == full


def test_snapshot_survives_json_roundtrip(tmp_path):
    events = _synthetic_events()
    history.write_snapshot(tmp_path, history.build_snapshot(events, through="2026-12-02"))
    snapshot = history.load_snapshot(tmp_path)

    later = [e for e in events if history.event_date(e) > "2026-12-02"]
    assert history.replay(later, snapshot=snapshot) == history.replay(events)


def test_load_events_since_reads_only_newer_days(tmp_path):
    events = _synthetic_events()
    history.append_events(tmp_path, events)

    newer = history.load_events(tmp_path, since="2026-12-02")
    assert {history.event_date(e) for e in newer} == {"2026-12-03"}


def test_grade_for_an_attempt_before_the_snapshot_is_reported():
    events = _synthetic_events()
    snapshot = history.build_snapshot(events, through="2026-12-02")
    stray = {"type": "grade", "uid": "a1:grade", "attempt_uid": "a1", "confidence": 1.0, "created_at": "2026-12-03T00:00:00+00:00"}

    with pytest.raises(ValueError, match="a1"):
        history.replay([stray], snapshot=snapshot)
