"""検索精度を評価する: python -m app.eval_search 評価セット.json|--db [--rerank] [--expand]
                          [--save-baseline 基準値.json] [--check 基準値.json] [--tolerance 0.05]

実際に登録されているマニュアルに対して検索を行います(質問のベクトル化でOpenAIの料金が少しかかります。回答の生成はしません)。
--db を付けると、ファイルの代わりに、管理画面で「採用」した評価データ(評価の自動蓄積)を使います。
--expand を付けると、質問の言い換えを使った検索の効果も測ります(併用すると言い換え+リランキングも測ります)。
--rerank を付けると、リランキング(AIによる並べ替え)の効果も測ります(1質問につきAI呼び出しが1回増えます)。
--save-baseline で、今回の結果を「基準値」として保存します(検索がうまくいっている状態で実行)。
--check で、保存した基準値と比べ、精度が --tolerance(既定 0.05 = 5ポイント)を超えて下がっていたら終了コード 1 で終わります(定期実行・変更前後の確認用)。
"""
import sys
from pathlib import Path

from app.db.database import init_db
from app.services import eval_case_service, search_eval
from app.services.embedding import EmbeddingError, embed_query, embed_texts

USAGE = (
    "使い方: python -m app.eval_search 評価セット.json|--db [--rerank] [--expand] "
    "[--save-baseline 基準値.json] [--check 基準値.json] [--tolerance 0.05]  (形式は docs/eval_set.example.json を参照)"
)


def _parse(argv: list[str]) -> dict | None:
    opts: dict = {"rerank": False, "expand": False, "save": None, "check": None, "tolerance": 0.05, "path": None, "db": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--rerank":
            opts["rerank"] = True
        elif a == "--expand":
            opts["expand"] = True
        elif a == "--db":
            opts["db"] = True
        elif a in ("--save-baseline", "--check", "--tolerance"):
            if i + 1 >= len(argv):
                return None
            i += 1
            key = {"--save-baseline": "save", "--check": "check", "--tolerance": "tolerance"}[a]
            if key == "tolerance":
                try:
                    opts[key] = float(argv[i])
                except ValueError:
                    return None
                if not 0 <= opts[key] <= 1:
                    return None
            else:
                opts[key] = argv[i]
        elif a.startswith("--") or opts["path"] is not None:
            return None
        else:
            opts["path"] = a
        i += 1
    return opts if bool(opts["path"]) != opts["db"] else None  # ファイルか --db のどちらか一方だけ


def main() -> int:
    opts = _parse(sys.argv[1:])
    if opts is None:
        print(USAGE)
        return 2
    if opts["db"]:
        init_db()
    try:
        baseline = search_eval.load_baseline(Path(opts["check"])) if opts["check"] else None
        if opts["db"]:
            cases = eval_case_service.approved_cases()
            if not cases:
                raise search_eval.EvalSetError("採用した評価データがありません(管理画面の「検索精度」タブで採用してください)。")
        else:
            cases = search_eval.load_cases(opts["path"])
        scores = search_eval.evaluate(cases, embed_query, rerank=opts["rerank"], expand=opts["expand"], embed_many=embed_texts)
    except (search_eval.EvalSetError, EmbeddingError) as e:
        print(f"エラー: {e}")
        return 1
    print(search_eval.format_report(scores))
    if opts["save"]:
        search_eval.save_baseline(scores, Path(opts["save"]))
        print(f"\n基準値を保存しました: {opts['save']}")
    if baseline is not None:
        regress, notes = search_eval.compare_baseline(scores, baseline, opts["tolerance"])
        print("\n--- 基準値との比較 ---")
        for n in notes:
            print(f"注意: {n}")
        if regress:
            print(f"精度が下がっています(許容 {opts['tolerance']:.0%} 超):")
            for r in regress:
                print(f"  - {r}")
            return 1
        print("悪化はありません。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
