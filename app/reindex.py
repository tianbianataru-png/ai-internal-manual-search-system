"""登録済みの全マニュアルの検索データを作り直す: python -m app.reindex

検索の方式を変えたあと(例: ファイル名を付けてベクトル化する方式)に、既存のマニュアルへ反映するために使います。
元ファイルから再ベクトル化するので、OpenAIの料金がかかります。サーバーを止めてから実行してください。
"""
import sys

from app.services import manual_service


def main() -> int:
    answer = input("全マニュアルを再ベクトル化します(OpenAIの料金がかかります)。続けますか? [y/N] ").strip().lower()
    if answer != "y":
        print("中止しました。")
        return 1
    results = manual_service.reindex_all()
    for r in results:
        print(f"{'OK ' if r['ok'] else 'NG '} [{r['id']}] {r['filename']}: {r['message']}")
    failed = sum(not r["ok"] for r in results)
    print(f"完了: 成功 {len(results) - failed}件 / 失敗 {failed}件")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
