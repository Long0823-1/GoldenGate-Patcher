# 別パーティションへのインストール

要件: Tahoe は消さない。Golden Gate は別パーティションに入れ、
OpenCore から選択起動できるようにする。

## レイアウト

- 専用 APFS コンテナを新規パーティションとして切る
  (System/Data/Preboot/Recovery/VM のボリュームグループはその中)。
- Tahoe のコンテナ内にボリュームを足す方式は採らない。Preboot/Recovery
  の所有が曖昧になり、Tahoe 側のアップデートで壊れるため。
- 空き GPT 領域があればそこへ、無ければ Tahoe コンテナを
  `diskutil apfs resizeContainer` で縮小してから
  `diskutil addPartition <disk> APFS "Golden Gate" <size>`。
  計画生成と拒否条件は `src/ggpatcher/plan.py` (テスト済み)。
  最小 60GiB、Tahoe コンテナは 40GiB 未満に縮小しない。

## 上流との差分 (中心作業)

上流 hao-patcher の組立は全体ディスク前提:

- `pipeline/stages/golden-image.py`: `diskutil partitionDisk <whole> GPT APFS ...`
  で GPT ごと作り直す。
- `pipeline/stages/golden-layout.py`: `bound_disk()` が「起動中システムの
  ディスク」を明示拒否する (VM では正しい安全策)。

実機版で必要な変更:

1. 対象を「全体ディスク」から「指定 APFS コンテナ」へ束縛し直す。
   書き込み可能なのはそのコンテナのボリュームだけ、という不変条件を
   各段で再検査する (上流の identity 再検査の流儀を踏襲)。
2. レイアウト段の `partitionDisk` を削除し、既存コンテナへの
   `apfs addVolume` 群 (System/Data/Preboot/Recovery/VM) から始める。
3. ESP 段を「新規生成」から「既存 ESP へのマージ」へ。
   マージ前に ESP 全体をバックアップし、失敗時は復元できるようにする。
4. bless は Golden Gate System スナップショットのみ。Tahoe の
   起動設定 (nvram / bless) は変更しない。既定起動はユーザが選ぶ。

この変更が kit に入り `kit.json` が
`capabilities.partition_target: true` を宣言するまで、
`ggpatcher install --execute` は書き込み前に rc=3 で停止する。
