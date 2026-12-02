"""学習履歴の追記イベントと、そこからの再計算。

正本は「何が起きたか」の追記ログ（jsonl）。skill_state / review_queue は
そこから再計算できる派生値として扱う。SQLite はローカルのキャッシュにすぎない。

イベントは3種類:
- session: 学習セッション
- attempt: 1回の回答。`self_confidence` は **回答時点**の値
- grade:   回答後の自己申告。attempt を書き換えず別イベントとして足す

`grade` を別にするのは、回答時の自信（mastery の根拠）と事後の自己申告（復習間隔だけに効く）
を区別するため。SQLite 側は同じ列を上書きするので、行からは区別できない
（study.grade() の docstring 参照）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from .db import now_iso
from .model import (
    _CONFIDENCE_SCALE,
    AttemptSignals,
    next_mastery,
    quality_to_grade,
    response_quality,
    sm2,
)

EVENT_TYPES = ("session", "attempt", "grade")
_ATTEMPT_FIELDS = (
    "review_id", "domain", "sub_skill", "response", "elapsed_ms", "retry_count",
    "error_cause", "edit_distance", "days_since_last", "created_at",
)


def item_ref(review_id: str, kind: str, created_at: str, payload: str) -> str:
    """問題の「版」を指す鍵。自動採番の id は環境をまたいで使えないので、内容から作る。

    同じ review_id でも、差し替えられた問題や、1バッチで同時に作られた別問題
    （例: 同じ素材の文法問題9件）があるので、本文のハッシュまで含めて一意にする。
    """
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
    return f"{review_id}@{kind}@{created_at}@{digest}"


# --- DB -> events -------------------------------------------------------------

_ATTEMPT_SQL = """
    SELECT a.*, gi.kind AS item_kind, gi.created_at AS item_created_at, gi.payload AS item_payload
    FROM attempt a JOIN generated_item gi ON gi.id = a.item_id
"""


def _session_event(r: sqlite3.Row) -> dict:
    return {
        "type": "session",
        "uid": f"legacy-s{r['id']}",
        "course_id": r["course_id"],
        "started_at": r["started_at"],
        "ended_at": r["ended_at"],
        "note": r["note"],
    }


def _attempt_event(r: sqlite3.Row) -> dict:
    return {
        "type": "attempt",
        "uid": f"legacy-a{r['id']}",
        "session_uid": f"legacy-s{r['session_id']}",
        "item_ref": item_ref(r["review_id"], r["item_kind"], r["item_created_at"], r["item_payload"]),
        **{f: r[f] for f in _ATTEMPT_FIELDS},
        "correct": bool(r["correct"]),
        "hint_used": bool(r["hint_used"]),
        "self_confidence": None,
    }


def _grade_event(r: sqlite3.Row, created_at: str | None = None) -> dict:
    return {
        "type": "grade",
        "uid": f"legacy-a{r['id']}:grade",
        "attempt_uid": f"legacy-a{r['id']}",
        "confidence": r["self_confidence"],
        "created_at": created_at or r["created_at"],
    }


def export_events(connection: sqlite3.Connection) -> list[dict]:
    """DB の学習記録をイベント列にする（移行・検証用）。

    移行時の仮定: 既存 attempt.self_confidence は全て事後の自己申告(grade)とみなし、
    回答時の自信は null とする。実データでこの仮定の下で mastery が全件一致することを確認済み。
    uid は DB の行 id から決まるので、study.py からの追記と同じ値になる（二重に記録されない）。
    """
    events = [_session_event(r) for r in connection.execute("SELECT * FROM learning_session ORDER BY id")]
    for r in connection.execute(_ATTEMPT_SQL + " ORDER BY a.id"):
        events.append(_attempt_event(r))
        if r["self_confidence"] is not None:
            events.append(_grade_event(r))
    return events


# --- study.py の出口から呼ぶ追記 ------------------------------------------------

HISTORY_DIR_ENV = "ACENGLISH_HISTORY_DIR"


def _live_root() -> Path | None:
    value = os.environ.get(HISTORY_DIR_ENV)
    return Path(value) if value else None


def _safely(action) -> None:
    """追記の失敗で学習そのものを止めない。ただし黙って捨てず stderr に出す。"""
    root = _live_root()
    if root is None:
        return
    try:
        action(root)
    except Exception as error:  # noqa: BLE001 - 学習記録(SQLite)を優先する
        print(f"[history] 追記に失敗しました ({root}): {error}", file=sys.stderr)


def record_session(connection: sqlite3.Connection, session_id: int) -> None:
    def write(root: Path) -> None:
        row = connection.execute("SELECT * FROM learning_session WHERE id = ?", (session_id,)).fetchone()
        append_events(root, [_session_event(row)])

    _safely(write)


def record_attempt(connection: sqlite3.Connection, attempt_id: int) -> None:
    def write(root: Path) -> None:
        row = connection.execute(_ATTEMPT_SQL + " WHERE a.id = ?", (attempt_id,)).fetchone()
        append_events(root, [_attempt_event(row)])

    _safely(write)


def record_grade(connection: sqlite3.Connection, attempt_id: int) -> None:
    def write(root: Path) -> None:
        row = connection.execute("SELECT * FROM attempt WHERE id = ?", (attempt_id,)).fetchone()
        append_events(root, [_grade_event(row, created_at=now_iso())])

    _safely(write)


# --- events -> state ----------------------------------------------------------

def _median(values: list[int]) -> int:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) // 2


def _signals(event: dict, *, correct: bool | None = None, confidence: float | None = None) -> AttemptSignals:
    return AttemptSignals(
        domain=event["domain"],
        sub_skill=event["sub_skill"],
        target_ref=event["review_id"],
        correct=event["correct"] if correct is None else correct,
        elapsed_ms=event["elapsed_ms"],
        hint_used=event["hint_used"],
        retry_count=event["retry_count"],
        self_confidence=confidence,
        days_since_last=event["days_since_last"],
    )


def _schedule(prior: tuple[int, float, int], signals: AttemptSignals) -> tuple[int, float, int]:
    grade = quality_to_grade(response_quality(signals), signals.correct)
    return sm2(*prior, grade)


def event_date(event: dict) -> str:
    """イベントの日付(UTC, YYYY-MM-DD)。ファイル分割とスナップショットの境界に使う。"""
    stamp = event["started_at"] if event["type"] == "session" else event["created_at"]
    return stamp[:10]


def _new_state() -> dict:
    return {"skills": {}, "latencies": defaultdict(list), "queue": {}, "attempts": {}, "before": {}}


def replay(events: list[dict], snapshot: dict | None = None) -> tuple[dict, dict]:
    """イベント列から (skill_state, review_queue) を再計算する。

    skill_state のキーは (domain, sub_skill, review_id)、review_queue のキーは item_ref。
    ロジックは model.update_skill_state / schedule_review / study.grade と同じ。
    `snapshot` を渡すと、その時点の状態から続きのイベントだけを適用する。
    """
    state = _restore(snapshot) if snapshot else _new_state()
    _apply(state, events)
    return _finish(state)


def _apply(state: dict, events: list[dict]) -> None:
    for event in events:
        kind = event.get("type")
        if kind == "session":
            continue
        if kind == "attempt":
            state["attempts"][event["uid"]] = event
            _apply_attempt(event, state)
        elif kind == "grade":
            _apply_grade(event, state)
        else:
            raise ValueError(f"未知のイベント種別: {kind!r}")


def _finish(state: dict) -> tuple[dict, dict]:
    skills = {key: dict(value) for key, value in state["skills"].items()}
    for key, value in skills.items():
        value["latency_ms_p50"] = _median(state["latencies"][key])
    return skills, state["queue"]


# --- チェックポイント(state/snapshot.json) -------------------------------------
# 派生値のキャッシュ。壊れたり古くなったら捨ててログから作り直せる。
# 「どこまで取り込んだか」を日付で持ち、それより後の日のファイルだけを読めばよくする。
# 最終日の回答は tail として残す（直後の自己申告 grade が巻き戻せるように）。

SNAPSHOT_VERSION = 1


def build_snapshot(events: list[dict], through: str) -> dict:
    """`through`(YYYY-MM-DD, 含む)までのイベントを取り込んだ状態を作る。"""
    state = _new_state()
    _apply(state, [e for e in events if event_date(e) <= through])
    last_day = max((event_date(e) for e in events if e["type"] == "attempt" and event_date(e) <= through), default=None)
    tail = [e for e in state["attempts"].values() if event_date(e) == last_day]
    return {
        "version": SNAPSHOT_VERSION,
        "through": through,
        "skills": [{"key": list(k), **v} for k, v in state["skills"].items()],
        "latencies": [{"key": list(k), "values": v} for k, v in state["latencies"].items()],
        "queue": [{"ref": ref, **{**v, "state": list(v["state"])}} for ref, v in state["queue"].items()],
        "tail": [{"attempt": e, "before": state["before"].get(e["uid"])} for e in tail],
    }


def _restore(snapshot: dict) -> dict:
    if snapshot.get("version") != SNAPSHOT_VERSION:
        raise ValueError(f"未対応のスナップショット版: {snapshot.get('version')!r}")
    state = _new_state()
    for row in snapshot["skills"]:
        state["skills"][tuple(row["key"])] = {k: v for k, v in row.items() if k != "key"}
    for row in snapshot["latencies"]:
        state["latencies"][tuple(row["key"])] = list(row["values"])
    for row in snapshot["queue"]:
        value = {k: v for k, v in row.items() if k != "ref"}
        value["state"] = tuple(value["state"])
        state["queue"][row["ref"]] = value
    for row in snapshot["tail"]:
        state["attempts"][row["attempt"]["uid"]] = row["attempt"]
        before = row["before"]
        state["before"][row["attempt"]["uid"]] = tuple(before) if before else None
    return state


def write_snapshot(root: Path, snapshot: dict) -> Path:
    path = root / "state" / "snapshot.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return path


def load_snapshot(root: Path) -> dict | None:
    path = root / "state" / "snapshot.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _apply_attempt(event, state) -> None:
    skills, latencies, queue, before = state["skills"], state["latencies"], state["queue"], state["before"]
    signals = _signals(event, confidence=event["self_confidence"])
    key = (event["domain"], event["sub_skill"], event["review_id"])
    prev = skills.get(key, {"mastery": 0.0, "hint_rate": 0.0, "error_streak": 0, "attempts": 0, "retention_days": None})

    n = prev["attempts"] + 1
    retention = prev["retention_days"]
    if signals.correct and signals.days_since_last is not None:
        retention = max(retention or 0.0, signals.days_since_last)
    latencies[key].append(event["elapsed_ms"])
    skills[key] = {
        "mastery": next_mastery(prev["mastery"], response_quality(signals), prev["attempts"]),
        "confidence": round(n / (n + _CONFIDENCE_SCALE), 4),
        "hint_rate": round((prev["hint_rate"] * prev["attempts"] + (1 if signals.hint_used else 0)) / n, 4),
        "retention_days": retention,
        "error_streak": 0 if signals.correct else prev["error_streak"] + 1,
        "attempts": n,
        "updated_at": event["created_at"],
    }

    ref = event["item_ref"]
    prior = queue[ref]["state"] if ref in queue else (0, 2.5, 0)
    before[event["uid"]] = queue[ref]["state"] if ref in queue else None
    _store_queue(queue, ref, event["review_id"], _schedule(prior, signals), event["created_at"])


def _apply_grade(event, state) -> None:
    """study.grade(): 回答直後の地点へ巻き戻し、自己申告つきで復習間隔だけ引き直す。"""
    queue, before = state["queue"], state["before"]
    attempt = state["attempts"].get(event["attempt_uid"])
    if attempt is None:
        raise ValueError(f"自己申告の対象の回答が見つかりません(スナップショットより前か未取り込み): {event['attempt_uid']}")
    ref = attempt["item_ref"]
    prior = before[attempt["uid"]] or (0, 2.5, 0)
    confidence = event["confidence"]
    signals = _signals(attempt, correct=attempt["correct"] and confidence > 0, confidence=confidence)
    _store_queue(queue, ref, attempt["review_id"], _schedule(prior, signals), event["created_at"])


def _store_queue(queue, ref, review_id, state, at: str) -> None:
    interval, ease, reps = state
    due = datetime.fromisoformat(at) + timedelta(days=interval)
    queue[ref] = {
        "review_id": review_id,
        "state": state,
        "interval": interval,
        "ease_factor": ease,
        "repetitions": reps,
        "next_review": due.isoformat(timespec="seconds"),
        "last_reviewed_at": at,
    }


# --- jsonl --------------------------------------------------------------------

def _event_path(root: Path, event: dict) -> Path:
    day = event_date(event)
    folder = "sessions" if event["type"] == "session" else "attempts"
    return root / folder / day[:7] / f"{day[8:10]}.jsonl"


def _item_path(root: Path, item: dict) -> Path:
    return root / "items" / f"{item['created_at'][:7]}.jsonl"


def _read_folders(root: Path, folders: tuple[str, ...], since: str | None = None) -> list[dict]:
    """フォルダは指定順、日付は昇順、同じファイル内は書かれた順で読む。

    since(YYYY-MM-DD) を渡すと、それより後の日のファイルだけを読む（日単位に分けてある理由）。
    """
    records: list[dict] = []
    for folder in folders:
        for path in sorted((root / folder).glob("*/*.jsonl" if folder != "items" else "*.jsonl")):
            if since is not None and f"{path.parent.name}-{path.stem}" <= since:
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
    return records


def _append(root: Path, records: list[dict], seen: set[str], key: str, path_for) -> int:
    added = 0
    for record in records:
        if record[key] in seen:
            continue
        seen.add(record[key])
        path = path_for(root, record)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        added += 1
    return added


def load_events(root: Path, since: str | None = None) -> list[dict]:
    return _read_folders(root, ("sessions", "attempts"), since)


def append_events(root: Path, events: list[dict]) -> int:
    """未記録の uid だけを追記する。再実行しても二重に記録されない。追記した件数を返す。"""
    return _append(root, events, {e["uid"] for e in load_events(root)}, "uid", _event_path)


# --- 問題(generated_item) ------------------------------------------------------

_ITEM_FIELDS = (
    "review_id", "kind", "course_id", "payload", "difficulty", "reason", "generated_by",
    "prompt_version", "source_commit", "created_at", "verified_at", "retired_at",
)


def export_items(connection: sqlite3.Connection) -> list[dict]:
    """生成済みの問題を書き出す。再生成できない（Claude が書いた）本文なので正本に含める。

    payload は文字列のまま保つ（item_ref の SHA1 が本文のバイト列から決まるため）。
    """
    items = []
    for r in connection.execute("SELECT * FROM generated_item ORDER BY id"):
        items.append(
            {
                "item_ref": item_ref(r["review_id"], r["kind"], r["created_at"], r["payload"]),
                **{f: r[f] for f in _ITEM_FIELDS},
                "is_ephemeral": bool(r["is_ephemeral"]),
            }
        )
    return items


def load_items(root: Path) -> list[dict]:
    return _read_folders(root, ("items",))


def append_items(root: Path, items: list[dict]) -> int:
    """未記録の item_ref だけを追記する。"""
    return _append(root, items, {i["item_ref"] for i in load_items(root)}, "item_ref", _item_path)
