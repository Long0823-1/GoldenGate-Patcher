# 上流追随 (hao-patcher / hao-runtime)

GoldenGate Patcher は、上流 2 リポジトリの特定コミットに対してのみ
動作確認の対象とします。対応済みコミットは
[`upstream-pins.json`](../upstream-pins.json) に記録します。

| リポジトリ | pin の意味 |
|---|---|
| `Long0823-1/hao-patcher` | 組立本体。コンテナ対象モードの移植先ベースライン |
| `lythka/hao-runtime` | ARM 専用プログラム変換。kit manifest の `hao_runtime_commit` と照合 |

## 鮮度ルール

LSM 側と同じ思想で、古い・未記録のまま黙って進めません。

- kit の `kit.json` が `hao_runtime_commit` を記録していない、
  または pin と一致しない場合:
  - dry-run では `GATE:` 警告として表示
  - `--execute` では書き込み前に rc=3 で停止
- `hao_patcher_commit` が記録されている場合も同様に照合します。
- ネットワーク不可で上流を確認できない場合は「不明」と明示し、
  最新とはみなしません。

## 確認方法

```sh
scripts/check-upstream.sh
# または
PYTHONPATH=src python3 -m ggpatcher check-upstream [--json]
```

終了コード: `0` = pin と HEAD が一致、`1` = 更新あり (要対応、
差分コミット一覧を表示)、`2` = 確認不可 (ネットワーク等)。

GUI の「上流チェック」ボタンでも同じ結果を表示します。

GitHub Actions の週次ワークフロー
([upstream-check.yml](../.github/workflows/upstream-check.yml)) が
同じチェックを回し、更新検知時に issue を 1 件だけ起票します
(重複起票防止付き)。**自動更新・自動マージはしません。**

## 更新対応手順

1. `scripts/check-upstream.sh` で差分コミットを確認する。
2. 上流変更が組立・kit 形式・GPU 語彙・config 生成へ影響するか読む。
   影響があれば先にコードを追随させる。
3. `upstream-pins.json` の該当コミットを新しい HEAD へ更新する。
4. テストを全部通す: `python3 -m unittest discover -s tests`
   (CI の macOS ジョブで .app ビルドも確認)。
5. kit を再構築し、manifest に新しい `hao_runtime_commit`
   (と可能なら `hao_patcher_commit`) が記録されることを確認する。
6. 実機検証が済むまでは「対応済み」と書かず、pin の `status` /
   `note` に未検証である旨を残す。
