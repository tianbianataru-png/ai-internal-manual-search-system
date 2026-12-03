"""検索精度を評価する: python -m app.eval_search 評価セット.json [--rerank]

実際に登録されているマニュアルに対して検索を行います(質問のベクトル化でOpenAIの料金が少しかかります。回答の生成はしません)。
--rerank を付けると、リランキング(AIによる並べ替え)の効果も測ります(1質問につきAI呼び出しが1回増えます)。
"""
import sys

from app.services import search_eval
from app.services.embedding import EmbeddingError, embed_query


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--rerank"]
    rerank = len(args) != len(sys.argv) - 1
    if len(args) != 1:
        print("使い方: python -m app.eval_search 評価セット.json [--rerank]  (形式は docs/eval_set.example.json を参照)")
        return 2
    try:
        cases = search_eval.load_cases(args[0])
        scores = search_eval.evaluate(cases, embed_query, rerank=rerank)
    except (search_eval.EvalSetError, EmbeddingError) as e:
        print(f"エラー: {e}")
        return 1
    print(search_eval.format_report(scores))
    return 0


if __name__ == "__main__":
    sys.exit(main())
