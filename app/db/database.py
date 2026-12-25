"""SQLite の接続とテーブル定義。"""
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from app.config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',  -- admin / user
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    disabled      INTEGER NOT NULL DEFAULT 0,    -- 1=管理者が停止中(ログイン不可)
    failed_count  INTEGER NOT NULL DEFAULT 0,    -- 連続したログイン失敗の回数
    locked_until  INTEGER,                       -- 失敗が続いたときの自動ロックの解除時刻(UNIX秒)
    email         TEXT                           -- Slackなどのチャットの利用者と結びつけるためのメールアドレス(任意・小文字で保存)
);

CREATE TABLE IF NOT EXISTS sso_states (
    state      TEXT PRIMARY KEY,   -- ログイン開始時に作る使い捨ての値(ブラウザのCookieと照合する)
    nonce      TEXT NOT NULL,
    verifier   TEXT NOT NULL,      -- PKCEのcode_verifier
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,  -- トークン本体ではなくハッシュだけを保存する
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL   -- UNIX秒
);

CREATE TABLE IF NOT EXISTS manuals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    filename    TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    file_type   TEXT NOT NULL,
    file_size   INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending / ready / error
    chunk_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT,                                 -- 差し替えた日時(未更新ならNULL)
    category    TEXT NOT NULL DEFAULT '',             -- 分類(例: 経理・人事)。空なら未分類
    review_due  TEXT,                                 -- 見直し期限(YYYY-MM-DD)。未設定ならNULL
    requires_approval INTEGER NOT NULL DEFAULT 0      -- 1=このマニュアルを出典にした回答は、管理者の承認が済むまで見せない
);
CREATE INDEX IF NOT EXISTS idx_manuals_user ON manuals(user_id);

-- 差し替える前の古い版(現在の版は manuals に入っている)。元ファイルを残し、ダウンロード・復元できるようにする
CREATE TABLE IF NOT EXISTS manual_versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    manual_id   INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,             -- その版を登録した管理者
    filename    TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    file_type   TEXT NOT NULL,
    file_size   INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT NOT NULL,                -- その版が登録された日時
    replaced_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),  -- 次の版に差し替えられた日時
    UNIQUE(manual_id, version)
);

-- 部署(閲覧権限のグループ)。マニュアルに部署を付けると、その部署のメンバーと管理者だけが見られる(付けなければ全員)
CREATE TABLE IF NOT EXISTS departments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS user_departments (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    department_id INTEGER NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, department_id)
);
CREATE TABLE IF NOT EXISTS manual_departments (
    manual_id     INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    department_id INTEGER NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
    PRIMARY KEY (manual_id, department_id)
);

-- 自動取り込み(共有フォルダ監視)で見たファイルの記録。同じ内容を何度も取り込まないため、内容のハッシュを覚えておく
-- マニュアルが削除されたら manual_id は NULL になり、そのファイルが変更されるまで取り込み直さない
CREATE TABLE IF NOT EXISTS import_sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path    TEXT NOT NULL UNIQUE,                       -- 取り込みフォルダからの相対パス(/区切り)
    manual_id   INTEGER REFERENCES manuals(id) ON DELETE SET NULL,
    file_hash   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'ok',                 -- ok / error
    message     TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- FAQ(定型回答)。質問に近い質問が来たら、AIを使わずこの回答を返す。ベクトル(質問+言い換え)もここに持つ(バックアップに含まれる)
CREATE TABLE IF NOT EXISTS faqs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question    TEXT NOT NULL,
    variants    TEXT NOT NULL DEFAULT '[]',   -- 言い換えの質問(JSONの文字列の配列)
    answer      TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    embeddings  TEXT NOT NULL DEFAULT '[]',   -- 質問と言い換えのベクトル(JSON)
    hit_count   INTEGER NOT NULL DEFAULT 0,   -- 回答に使われた回数
    last_hit_at TEXT,
    created_by  INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS faq_departments (
    faq_id        INTEGER NOT NULL REFERENCES faqs(id) ON DELETE CASCADE,
    department_id INTEGER NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
    PRIMARY KEY (faq_id, department_id)
);

-- FAQの候補(自動提案)から「FAQにしない」と決めた質問。question_key は表記ゆれをならした質問
CREATE TABLE IF NOT EXISTS faq_dismissed (
    question_key TEXT PRIMARY KEY,
    question     TEXT NOT NULL,
    dismissed_by INTEGER,
    dismissed_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 「回答できなかった質問」のうち、管理者が「対応済み」にした質問。question_key は表記ゆれをならした質問。
-- resolved_at より後にまた回答できなかったときは、自動で一覧に戻る
CREATE TABLE IF NOT EXISTS unanswered_resolved (
    question_key TEXT PRIMARY KEY,
    question     TEXT NOT NULL,
    resolved_by  INTEGER,
    resolved_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 検索精度の評価データ。「役に立った」と評価された回答から候補が自動で溜まり、管理者が確認して「採用」したものだけを評価に使う
-- expect は「正解のチャンクに含まれるべき文言」(JSONの文字列の配列。資料にない質問は空)
CREATE TABLE IF NOT EXISTS eval_cases (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    question     TEXT NOT NULL,
    question_key TEXT NOT NULL UNIQUE,         -- 表記ゆれをならした質問(同じ質問は1件だけ)
    expect       TEXT NOT NULL DEFAULT '[]',
    manual_id    INTEGER,                      -- 出典になったマニュアル(参考。検索対象は絞らない)
    manual_name  TEXT NOT NULL DEFAULT '',
    context      TEXT NOT NULL DEFAULT '',     -- expect を取り出した元の文(確認用)
    origin       TEXT NOT NULL DEFAULT 'rating',  -- rating(高評価から自動) / manual(管理者が追加)
    status       TEXT NOT NULL DEFAULT 'candidate',  -- candidate(未確認) / approved(採用) / rejected(不採用)
    history_id   INTEGER,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    decided_at   TEXT
);

CREATE TABLE IF NOT EXISTS chat_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    question   TEXT NOT NULL,
    answer     TEXT NOT NULL,
    sources    TEXT NOT NULL DEFAULT '[]',  -- 出典情報(JSON文字列)
    rating     INTEGER,                     -- 回答の評価: 1=役に立った / -1=役に立たなかった / NULL=未評価
    channel    TEXT NOT NULL DEFAULT 'web', -- 質問の経路: web / slack / teams
    approval_status  TEXT,                  -- NULL=承認不要 / pending=承認待ち / approved / rejected
    approval_comment TEXT,                  -- 承認・却下のときの管理者のコメント
    approval_by      TEXT,
    approval_at      TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_chat_user ON chat_history(user_id, created_at);

-- 操作ログ。ユーザーが削除されても残すため、user_id には外部キーを付けず username も文字列で保存する
CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    username   TEXT NOT NULL DEFAULT '',
    action     TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action, id);

-- OpenAI APIの使用量(料金の目安の集計用)。1回のAPI呼び出しごとに1行
CREATE TABLE IF NOT EXISTS api_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,              -- chat(回答) / embedding(ベクトル化) / ocr(画像の文字の読み取り)
    model         TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_api_usage_created ON api_usage(created_at);

-- 小さな状態の保存(例: 見直し期限の通知を最後に送った日時)
-- Slack/Teamsのスレッド(会話)ごとのやり取り。「会話の続き」の質問に、直前の質問と回答を踏まえるために使う
CREATE TABLE IF NOT EXISTS chat_thread_turns (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_key TEXT NOT NULL,                  -- 例: slack:チャンネルID:スレッドのts / teams:会話ID
    user_id    INTEGER NOT NULL,
    history_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_thread_turns ON chat_thread_turns(thread_key, user_id, id);

-- 機密情報のマスキングで検出した件数(値は記録しない)。point は送った場面(embedding/answer/expansion/rerank/draft)
CREATE TABLE IF NOT EXISTS masking_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    point      TEXT NOT NULL,
    category   TEXT NOT NULL,
    count      INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_masking_created ON masking_log(created_at);

-- 担当者への転送。送り先の通知が失敗しても記録は残す(管理者の一覧から見られる)
CREATE TABLE IF NOT EXISTS escalations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    username    TEXT NOT NULL DEFAULT '',
    question    TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',   -- open(対応待ち) / done(対応済み)
    sent        TEXT NOT NULL DEFAULT '',       -- 送れたチャンネル(カンマ区切り)
    failed      TEXT NOT NULL DEFAULT '',       -- 送れなかったチャンネル
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    resolved_at TEXT,
    resolved_by TEXT,
    answer      TEXT NOT NULL DEFAULT '',       -- 担当者が質問者に返した回答(なしで対応済みにしたときは空)
    answered_at TEXT,
    answered_by TEXT,
    seen_at     TEXT                            -- 質問者が回答を開いた日時(NULLなら未読)
);
CREATE INDEX IF NOT EXISTS idx_escalations_status ON escalations(status, id);

-- マニュアル間の重複・矛盾の検査結果。kind=duplicate は「マニュアルの組」ごとに1件、conflict は「文章の組」ごとに1件。
-- status: open(未対応) / dismissed(問題なしにした) / resolved(次の検査で見つからなくなった) / clear(AIが問題なしと判定済み。画面には出さず、再判定を避けるために覚える)
CREATE TABLE IF NOT EXISTS manual_conflicts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    manual_a    INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    manual_b    INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    pair_key    TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL DEFAULT '',     -- 重なっている箇所の指紋(変わったら、問題なしにした項目も未対応に戻す)
    similarity  REAL NOT NULL DEFAULT 0,
    matches     INTEGER NOT NULL DEFAULT 1,   -- 重複: 重なっている文章の数
    overlap     REAL NOT NULL DEFAULT 0,      -- 重複: 小さいほうのマニュアルの何割が重なっているか
    samples     TEXT NOT NULL DEFAULT '[]',   -- 該当する文章の抜粋(JSON)
    reason      TEXT NOT NULL DEFAULT '',     -- 矛盾: AIが示した食い違いの内容
    status      TEXT NOT NULL DEFAULT 'open',
    comment     TEXT NOT NULL DEFAULT '',
    decided_by  TEXT,
    decided_at  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_conflicts_status ON manual_conflicts(status, kind);

-- 承認の結果・担当者の回答を知らせるための送り先。Slack/Teamsで聞いた質問は、元のスレッド(会話)を覚えておく
CREATE TABLE IF NOT EXISTS notify_origins (
    history_id INTEGER PRIMARY KEY REFERENCES chat_history(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,     -- slack / teams
    private    INTEGER NOT NULL,  -- 1=本人との1対1の会話
    data       TEXT NOT NULL      -- 送り先(JSON)
);
-- Teamsは、本人がボットと1対1で話したときの会話を覚えておかないと、こちらから送れない
CREATE TABLE IF NOT EXISTS teams_personal_refs (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    data    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """接続を開き、正常終了ならコミット、例外ならロールバックして閉じる。"""
    path = get_settings().sqlite_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """テーブルがなければ作る(何度呼んでも安全)。"""
    with get_connection() as conn:
        conn.executescript(SCHEMA)
        # 以前のバージョンで作られたDBには rating 列がないので追加する
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(chat_history)")]
        if "rating" not in cols:
            conn.execute("ALTER TABLE chat_history ADD COLUMN rating INTEGER")
        if "channel" not in cols:  # 質問の経路(web / slack / teams)。ダッシュボードの集計用
            conn.execute("ALTER TABLE chat_history ADD COLUMN channel TEXT NOT NULL DEFAULT 'web'")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(audit_log)")]
        if "hash" not in cols:  # 改ざん検知用のハッシュ(以前の行は空のまま=検証の対象外)
            conn.execute("ALTER TABLE audit_log ADD COLUMN hash TEXT")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)")]
        for name, ddl in (("disabled", "INTEGER NOT NULL DEFAULT 0"), ("failed_count", "INTEGER NOT NULL DEFAULT 0"),
                          ("locked_until", "INTEGER"), ("email", "TEXT"),
                          ("sso_subject", "TEXT")):  # sso_subject: SSOの利用者の識別子(発行元|sub)
            if name not in cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
        # 同じメールアドレスを2人に付けられないようにする(未設定は何人でもよい)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email IS NOT NULL")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_sso ON users(sso_subject) WHERE sso_subject IS NOT NULL")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(manuals)")]
        if "updated_at" not in cols:
            conn.execute("ALTER TABLE manuals ADD COLUMN updated_at TEXT")
        if "category" not in cols:
            conn.execute("ALTER TABLE manuals ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        if "review_due" not in cols:
            conn.execute("ALTER TABLE manuals ADD COLUMN review_due TEXT")
        if "version" not in cols:
            conn.execute("ALTER TABLE manuals ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        if "requires_approval" not in cols:  # 1なら、このマニュアルを出典にした回答は管理者の承認が済むまで見せない
            conn.execute("ALTER TABLE manuals ADD COLUMN requires_approval INTEGER NOT NULL DEFAULT 0")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(escalations)")]
        for name, ddl in (("answer", "TEXT NOT NULL DEFAULT ''"), ("answered_at", "TEXT"), ("answered_by", "TEXT"), ("seen_at", "TEXT")):
            if name not in cols:
                conn.execute(f"ALTER TABLE escalations ADD COLUMN {name} {ddl}")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(chat_history)")]
        for name, ddl in (("approval_status", "TEXT"), ("approval_comment", "TEXT"), ("approval_by", "TEXT"), ("approval_at", "TEXT")):
            if name not in cols:  # approval_status: NULL(承認不要)/ pending / approved / rejected
                conn.execute(f"ALTER TABLE chat_history ADD COLUMN {name} {ddl}")
