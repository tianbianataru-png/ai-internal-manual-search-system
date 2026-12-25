"""設定の読み込み。.env の値をここ経由で使う。"""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    openai_api_key: str = ""
    chat_model: str = "gpt-5.4-mini"
    embedding_model: str = "text-embedding-3-small"

    # スキャンPDFの文字の読み取り(OCR)。OpenAIの画像入力を使うので、ページ画像がOpenAIに送られ、1ページごとに料金がかかる
    ocr_enabled: bool = True
    ocr_model: str = ""  # 空なら chat_model を使う(画像入力に対応したモデルにすること)
    ocr_max_pages: int = 30  # 1ファイルでOCRするページ数の上限(想定外の料金・長時間の処理を防ぐ)

    # リランキング: 検索で rerank_candidates 件を集め、AIが関連度で並べ替えた上位だけを回答に使う(質問1回につきAI呼び出しが1回増える)
    rerank_enabled: bool = True
    rerank_model: str = ""  # 空なら chat_model を使う
    rerank_candidates: int = 12

    # 質問の言い換え: 同じ意味の別の言い方を query_expansion_count 個作って一緒に検索する(質問1回につきAI呼び出しが1回増える)
    query_expansion_enabled: bool = True
    query_expansion_model: str = ""  # 空なら chat_model を使う
    query_expansion_count: int = 2

    # 料金の目安(「利用料金」タブの概算用。100万トークンあたりの米ドル。OpenAIの料金表に合わせて .env で変更する)
    price_chat_input: float = 0.25
    price_chat_output: float = 2.00
    price_embedding: float = 0.02
    price_ocr_input: float = -1  # 負の値なら price_chat_input / price_chat_output と同じとみなす(OCR_MODELを変えたときに設定)
    price_ocr_output: float = -1
    usd_jpy: float = 150.0  # 円換算のレート
    monthly_budget_jpy: int = 0  # 月の予算の目安(円)。0なら予算なし。超えそうなら画面に警告を出す

    data_dir: Path = BASE_DIR / "data"
    sqlite_path: Path = BASE_DIR / "data" / "app.db"
    chroma_dir: Path = BASE_DIR / "data" / "chroma"
    upload_dir: Path = BASE_DIR / "data" / "uploads"

    max_upload_mb: int = 20
    allowed_extensions: str = "pdf,docx,txt,xlsx,pptx"

    # FAQ(定型回答): 質問がFAQの質問(言い換え含む)と、この距離以内の近さなら、AIを呼ばずFAQの回答を返す(0=同じ意味。小さいほど厳しい)
    faq_max_distance: float = 0.30

    # 自動取り込み(共有フォルダ監視): このフォルダ(サブフォルダ含む)のファイルを定期的に調べ、新規は登録・変更は更新する。空なら無効
    import_dir: str = ""
    import_interval_minutes: int = 10  # 調べる間隔(分)
    import_settle_seconds: int = 30  # 更新から、この秒数がたったファイルだけ取り込む(コピー途中の取り込みを防ぐ)

    # Slack連携: ボットのトークンと署名シークレットの両方を設定すると有効になる(空なら無効)
    slack_bot_token: str = ""  # xoxb- で始まるBot User OAuth Token
    slack_signing_secret: str = ""
    slack_buttons_enabled: bool = True  # 回答に評価・「担当者に聞く」のボタンを付ける(Slack側でInteractivityの設定が必要)

    # Teams連携: ボットのアプリID(Microsoft App ID)とクライアントシークレットの両方を設定すると有効になる(空なら無効)
    teams_app_id: str = ""
    teams_app_password: str = ""
    teams_tenant_id: str = ""  # ボットを作ったMicrosoft Entra(Azure AD)のテナントID(単一テナントのボットで必須)

    # 承認の結果・担当者の回答を、質問した本人にSlack/Teamsで知らせる(Slack連携かTeams連携が有効な場合のみ)
    asker_notify_enabled: bool = True

    # 見直し期限の通知: Slack / Teams の受信Webhook URL(https://…)を設定すると、期限切れ・もうすぐ期限のマニュアルを定期的に知らせる(空なら無効)
    review_notify_slack_webhook_url: str = ""
    review_notify_teams_webhook_url: str = ""
    review_notify_interval_days: int = 7  # 通知する間隔(日)。該当するマニュアルがなければ送らない

    # 週次レポート: 直近7日の利用状況の要約を、見直し期限の通知と同じSlack/Teamsに毎週送る(0=月曜…6=日曜)
    weekly_report_enabled: bool = False
    weekly_report_weekday: int = 0
    weekly_report_hour: int = 9

    # 担当者への転送: 質問の転送先のWebhook URL(https://…)。空なら、上の REVIEW_NOTIFY_* の送り先を使う(両方空なら転送は無効)
    escalate_slack_webhook_url: str = ""
    escalate_teams_webhook_url: str = ""

    # 検索精度の定期チェック: 採用した評価データで検索精度を測り、基準値より悪化したら通知する(質問ごとにベクトル化の料金がかかる。リランキング・言い換えが有効なら、AI呼び出しも増える)
    # 通知先は見直し期限の通知と同じWebhook(REVIEW_NOTIFY_*)。無効のままでも、画面から手動で実行できる
    eval_run_enabled: bool = False
    eval_run_interval_days: int = 7
    eval_run_min_cases: int = 5  # 採用した「答えがある」質問がこれ未満なら、定期実行はしない(少ないと数値が不安定)
    eval_run_tolerance: float = 0.05  # 基準値からの悪化をこの幅まで許容する

    # 操作ログ: 質問文を記録するか(false なら、質問した事実と見た資料の名前だけ残す)。
    # AUDIT_HMAC_KEY を設定すると、改ざん検知のハッシュが鍵つきになる(あとから変えると、それ以前のログの検証は失敗する)
    audit_log_questions: bool = True
    audit_hmac_key: str = ""

    # バックアップの自動化: 毎日 BACKUP_HOUR 時以降に1回作り、復元の試しに合格したものだけを BACKUP_DIR に保存する
    # BACKUP_DIR が空なら data/backups(サーバーと同じディスク。別のディスク・共有フォルダの指定をおすすめ)
    # 古いものは、直近 keep_daily 個と、直近 keep_monthly か月分の「月初めの1個」を残して消す。失敗は REVIEW_NOTIFY_* の通知先に知らせる
    backup_auto_enabled: bool = False
    backup_dir: str = ""
    backup_hour: int = 3
    backup_keep_daily: int = 7
    backup_keep_monthly: int = 6

    # マニュアル間の重複・矛盾の検出: 管理者が「矛盾・重複」タブで検査したときだけ動く。重複はベクトルの比較だけ(無料)。
    # 矛盾は「似ているが同一ではない」箇所の組をAIに判定させるので、料金がかかる(1回の検査でAIに見せる組は conflict_max_judge まで。判定済みの組は再判定しない)
    conflict_dup_similarity: float = 0.95   # この類似度以上は「重複」
    conflict_min_similarity: float = 0.80   # この類似度以上〜重複未満は「矛盾の候補」としてAIに見せる
    conflict_max_judge: int = 40
    conflict_model: str = ""  # 空なら chat_model を使う

    # 機密情報のマスキング: OpenAIへ送る文章から、次の種類を伏せ字にする(原文・画面の出典は変えない)
    # 種類: mynumber(マイナンバー) card(カード番号) bank(口座番号) secret(パスワード・APIキー等) email(メール) phone(電話番号)
    # マニュアルには連絡先が載るので、email・phone は初期設定では伏せない
    masking_enabled: bool = True
    masking_categories: str = "mynumber,card,bank,secret"

    # シングルサインオン(SSO): OpenID Connect(Google Workspace・Microsoft Entra ID・Okta・Keycloak など)でログインする。
    # SSO_ISSUER・SSO_CLIENT_ID・SSO_REDIRECT_URI を設定すると有効になる(空なら無効)。IdP側には SSO_REDIRECT_URI をリダイレクトURIとして登録する
    #   Google: https://accounts.google.com / Microsoft Entra ID: https://login.microsoftonline.com/<テナントID>/v2.0(common などは不可)
    sso_issuer: str = ""
    sso_client_id: str = ""
    sso_client_secret: str = ""
    sso_redirect_uri: str = ""  # 例: https://manual.example.co.jp/api/auth/sso/callback
    sso_scopes: str = "openid email profile"
    sso_button_label: str = "会社のアカウントでログイン"
    # 許可するメールのドメイン(カンマ区切り。例: example.co.jp)。空なら制限しない(IdPが自社専用でない場合は必ず設定する)
    sso_allowed_domains: str = ""
    # true: 初めてログインした人を一般ユーザーとして自動登録する。false: 管理者が先に登録した人(メールアドレスが一致)だけ入れる
    sso_auto_create: bool = False
    # false: 一般ユーザーはパスワードでログインできない(SSOのみ)。管理者は、IdPの障害時に備えてパスワードでも入れる
    sso_password_login: bool = True
    # IdPが email_verified を返さない場合(Entra IDなど)も、メールアドレスを本人のものとして扱う。自社専用のテナントの場合だけ true にする
    sso_trust_unverified_email: bool = False

    # ログイン
    session_hours: int = 8
    cookie_secure: bool = False  # HTTPSで公開するときは true にする


@lru_cache
def get_settings() -> Settings:
    return Settings()
