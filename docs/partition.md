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

## config.plist の方式: 分離 (推奨) / マージ

Golden Gate と Tahoe で config.plist を分けることはできる。2方式を
インストールオプション (`config_mode`) で選ぶ。

| | 分離 (推奨) | マージ |
|---|---|---|
| Tahoe 側 | 既存 `EFI/OC/config.plist` は原則無変更。任意で `Misc>Entries` に chainload エントリ1件 (`Path: EFI\OC-GoldenGate\OpenCore.efi`) を足すだけ。UEFI ブートエントリでも代替可 | 既存 config へ Golden Gate 用 kext/プロパティを統合 |
| Golden Gate 側 | `EFI/OC-GoldenGate/` に別 OpenCore 一式 + 専用 config.plist (Tahoe config の複製から生成) | Tahoe と同じ config |
| kext の切り分け | 不要 (専用 config は Golden Gate でしか起動しない) | `MinKernel=27.0.0` ゲートで Tahoe (Darwin 25) に読ませない |
| Tahoe 起動への影響 | ほぼ無し。GG 側を壊しても Tahoe はそのまま起動する | GG 用変更が Tahoe の起動経路にも乗る |
| 管理 | config が2つ。ハードウェア変更時は両方へ反映が要る | config は1つ |

共通の注意:

- **NVRAM 変数は共有される**。`boot-args` や `csr-active-config` は
  ファームウェア側にあり config.plist では分かれない。両 OS で同じ値に
  なる前提で設定すること (hao 方式の AMFI 緩和等は Tahoe 側にも効く)。
- **SMBIOS は同一にする**。分離方式でも GG 側 config は Tahoe config の
  複製から生成し、シリアル等を変えない。変えると iServices や
  ボリューム所有者から別 Mac に見える。
- どちらの方式でも、書き込み前に ESP 全体をバックアップする。
