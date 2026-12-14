"""チャット連携(Slack/Teams)の「会話の続き」: スレッド(会話)ごとに直前のやり取りを覚えておく。

同じスレッドで、同じ人が続けて質問したとき、直前の質問と回答を踏まえて答える(「それはいつまで?」など)。
別の人の質問・古い(一定時間以上前の)やり取りは踏まえない。
"""
from app.db.database import get_connection
from app.services import qa_service

THREAD_TTL_MINUTES = 30  # 最後のやり取りからこれを過ぎたら、新しい質問として扱う(1対1のチャットは会話が続き続けるため)


def previous_ids(thread_key: str | None, user_id: int) -> list[int]:
    """このスレッドでの、その人の直前までのやり取りの履歴ID(古い順・最大 MAX_TURNS 件)。"""
    if not thread_key:
        return []
    with get_connection() as conn:
        last = conn.execute(
            "SELECT 1 FROM chat_thread_turns WHERE thread_key = ? AND user_id = ? "
            "AND created_at >= datetime('now', 'localtime', ?) LIMIT 1",
            (thread_key, user_id, f"-{THREAD_TTL_MINUTES} minutes"),
        ).fetchone()
        if last is None:
            return []
        rows = conn.execute(
            "SELECT history_id FROM chat_thread_turns WHERE thread_key = ? AND user_id = ? ORDER BY id DESC LIMIT ?",
            (thread_key, user_id, qa_service.MAX_TURNS),
        ).fetchall()
    return [r["history_id"] for r in reversed(rows)]


def record(thread_key: str | None, user_id: int, history_id: int) -> None:
    if not thread_key:
        return
    with get_connection() as conn:
        conn.execute("INSERT INTO chat_thread_turns(thread_key, user_id, history_id) VALUES (?,?,?)",
                     (thread_key, user_id, history_id))


def ask(question: str, user_id: int, thread_key: str | None) -> dict:
    """スレッドの続きとして質問し、このやり取りも記録する。"""
    channel = (thread_key or "web").split(":")[0]  # slack / teams(スレッドの鍵の先頭。利用状況の集計用)
    result = qa_service.ask(question, user_id, previous_ids=previous_ids(thread_key, user_id), channel=channel)
    record(thread_key, user_id, result["id"])
    return result
