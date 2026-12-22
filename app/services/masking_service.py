"""機密情報のマスキング: OpenAI(外部)へ送る文章から、マイナンバー・カード番号などを伏せ字にする。

- 伏せるのは「外へ送る分」だけ。登録した原文・質問履歴・画面に出す出典は変えない。
- 伏せ字は 【マイナンバー】 のような印に置き換える。元の値は記録しない(検出した件数だけを masking_log に残す)。
- どの種類を伏せるかは .env の MASKING_CATEGORIES で決める。マニュアルには連絡先が普通に載るので、
  メールアドレス・電話番号は初期設定では伏せない(必要なら email / phone を足す)。
- 誤検出を減らすため、マイナンバーは検査用数字、カード番号は Luhn 検査に合うものだけを伏せる。
- 画像(スキャンPDFのOCR)は文字として扱えないため、マスキングできない。送りたくない場合は OCR_ENABLED=false にする。
"""
import logging
import re

from app.config import get_settings
from app.db.database import get_connection

log = logging.getLogger(__name__)

# 種類 → 画面・伏せ字に使う名前
LABELS = {
    "mynumber": "マイナンバー",
    "card": "カード番号",
    "bank": "口座番号",
    "secret": "秘密情報",
    "email": "メールアドレス",
    "phone": "電話番号",
}
DEFAULT_CATEGORIES = ("mynumber", "card", "bank", "secret")

# 外へ送る場面の名前(件数の集計に使う)
POINT_LABELS = {
    "embedding": "ベクトル化(登録・検索)",
    "answer": "回答の生成",
    "expansion": "質問の言い換え",
    "rerank": "検索結果の並べ替え",
    "draft": "マニュアルの下書き",
    "conflict": "マニュアルの矛盾の判定",
}

_D = "0-9０-９"
_SEP = r"[ \-‐－　]"
_TRANS = str.maketrans("０１２３４５６７８９", "0123456789")


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s.translate(_TRANS))


def placeholder(category: str) -> str:
    return f"【{LABELS[category]}】"


def _valid_mynumber(d: str) -> bool:
    """マイナンバー(12桁)の検査用数字(末尾1桁)が合っているか。"""
    if len(d) != 12:
        return False
    nums = [int(c) for c in d]
    total = 0
    for n in range(1, 12):  # 右から2番目(=先頭11桁の右端)が n=1
        p = nums[11 - n]
        q = n + 1 if n <= 6 else n - 5
        total += p * q
    r = total % 11
    return nums[11] == (0 if r <= 1 else 11 - r)


def _luhn(d: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(d)):
        n = int(c)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


_RE_MYNUMBER_KW = re.compile(rf"((?:マイナンバー|個人番号)[^\d０-９\n]{{0,15}})([{_D}]{{4}}{_SEP}?[{_D}]{{4}}{_SEP}?[{_D}]{{4}})(?![{_D}])")
# 前後に区切りつきで数字が続く(カード番号など長い番号の一部)ものは対象にしない
_RE_MYNUMBER = re.compile(rf"(?<![{_D}])(?<![{_D}]{_SEP})[{_D}]{{4}}{_SEP}?[{_D}]{{4}}{_SEP}?[{_D}]{{4}}(?![{_D}])(?!{_SEP}[{_D}])")
_RE_CARD = re.compile(rf"(?<![{_D}])(?:[{_D}]{_SEP}?){{12,18}}[{_D}](?![{_D}])")
_RE_BANK = re.compile(rf"(口座(?:番号)?|普通預金|当座預金|普通|当座)([^\d０-９\n]{{0,8}}?)([{_D}]{{6,8}})(?![{_D}])")
_RE_SECRET_TOKEN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|sk-[A-Za-z0-9_\-]{20,}|xox[abprs]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
)
# 「パスワード: Abc12345」のように、キーワードの直後に区切り(: = は)があり、そのあとに半角英数記号が続くもの
_RE_SECRET_KW = re.compile(
    r"((?:パスワード|暗証番号|APIキー|APIトークン|シークレット|トークン|password|passwd|pwd|secret|api[_\- ]?key|token|PIN)"
    r"\s*(?:は|が|[:：=＝]|→)\s*[「『\"'(（]?)([\x21-\x7e]{6,64})",
    re.IGNORECASE,
)
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_RE_PHONE = re.compile(
    rf"(?<![{_D}])(?:\+81[ \-]?[1-9]|0[{_D}]{{1,4}})[ \-‐－ー][{_D}]{{1,4}}[ \-‐－ー][{_D}]{{3,4}}(?![{_D}])"
    rf"|(?<![{_D}])0[5789]0[{_D}]{{8}}(?![{_D}])"
)


def enabled_categories() -> list[str]:
    """有効な種類(設定の順ではなく、LABELS の順)。MASKING_ENABLED=false なら空。"""
    s = get_settings()
    if not s.masking_enabled:
        return []
    want = {c.strip().lower() for c in s.masking_categories.split(",") if c.strip()}
    return [c for c in LABELS if c in want]


def _apply(text: str, cats: list[str]) -> tuple[str, dict[str, int]]:
    found: dict[str, int] = {}

    def add(cat: str) -> str:
        found[cat] = found.get(cat, 0) + 1
        return placeholder(cat)

    if "secret" in cats:  # 他の数字の規則より先に(鍵・トークンの中の数字を誤って別扱いしない)
        text = _RE_SECRET_TOKEN.sub(lambda m: add("secret"), text)
        text = _RE_SECRET_KW.sub(lambda m: m.group(1) + add("secret"), text)
    if "card" in cats:
        def card(m: re.Match) -> str:
            d = _digits(m.group(0))
            return add("card") if 13 <= len(d) <= 19 and d[0] in "23456" and _luhn(d) else m.group(0)
        text = _RE_CARD.sub(card, text)
    if "mynumber" in cats:
        text = _RE_MYNUMBER_KW.sub(lambda m: m.group(1) + add("mynumber"), text)
        text = _RE_MYNUMBER.sub(lambda m: add("mynumber") if _valid_mynumber(_digits(m.group(0))) else m.group(0), text)
    if "bank" in cats:
        text = _RE_BANK.sub(lambda m: m.group(1) + m.group(2) + add("bank"), text)
    if "email" in cats:
        text = _RE_EMAIL.sub(lambda m: add("email"), text)
    if "phone" in cats:
        text = _RE_PHONE.sub(lambda m: add("phone"), text)
    return text, found


def inspect(text: str) -> tuple[str, dict[str, int]]:
    """伏せ字にした文章と、種類ごとの検出件数を返す(件数は記録しない)。"""
    cats = enabled_categories()
    if not cats or not text:
        return text, {}
    return _apply(text, cats)


def _record(point: str, found: dict[str, int]) -> None:
    try:
        with get_connection() as conn:
            conn.executemany(
                "INSERT INTO masking_log(point, category, count) VALUES (?,?,?)",
                [(point, cat, n) for cat, n in found.items()],
            )
    except Exception:  # 記録の失敗で本来の処理を止めない
        log.exception("マスキングの記録に失敗しました")


def mask(text: str, point: str) -> str:
    """外へ送る前の文章を伏せ字にして返す。検出した件数(値は記録しない)を point 付きで記録する。"""
    out, found = inspect(text)
    if found:
        _record(point, found)
    return out


def mask_many(texts: list[str], point: str) -> list[str]:
    """複数の文章をまとめて伏せ字にする(件数の記録は1回分にまとめる)。"""
    cats = enabled_categories()
    if not cats:
        return list(texts)
    total: dict[str, int] = {}
    out = []
    for t in texts:
        m, found = _apply(t, cats) if t else (t, {})
        out.append(m)
        for k, v in found.items():
            total[k] = total.get(k, 0) + v
    if total:
        _record(point, total)
    return out


def stats(days: int = 30) -> dict:
    """直近 days 日の検出件数(種類別・場面別)。"""
    days = days if days in (7, 30, 90) else 30
    since = f"-{days} days"
    with get_connection() as conn:
        by_cat = conn.execute(
            "SELECT category, SUM(count) AS n FROM masking_log WHERE created_at >= datetime('now', 'localtime', ?) GROUP BY category",
            (since,),
        ).fetchall()
        by_point = conn.execute(
            "SELECT point, SUM(count) AS n FROM masking_log WHERE created_at >= datetime('now', 'localtime', ?) GROUP BY point",
            (since,),
        ).fetchall()
    cats = {r["category"]: r["n"] for r in by_cat}
    points = {r["point"]: r["n"] for r in by_point}
    return {
        "days": days,
        "total": sum(cats.values()),
        "by_category": [{"category": c, "label": LABELS[c], "count": cats.get(c, 0)} for c in LABELS],
        "by_point": [{"point": p, "label": POINT_LABELS[p], "count": points.get(p, 0)} for p in POINT_LABELS],
    }


def overview(days: int = 30) -> dict:
    """管理画面用: 現在の設定と検出件数。"""
    s = get_settings()
    on = set(enabled_categories())
    return {
        "enabled": s.masking_enabled,
        "categories": [{"key": c, "label": LABELS[c], "enabled": c in on} for c in LABELS],
        "ocr_enabled": s.ocr_enabled,
        "stats": stats(days),
    }
