# 別パーティションへのインストール

要件: Tahoe は消さない。Golden Gate は別パーティションに入れ、
rEFInd 入口から選択起動できるようにする (分離方式)。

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
| Tahoe 側 | 既存 `EFI/OC` 一式を `EFI/OC-Tahoe` へリネーム (中身そのまま)。config は原則無変更。chainload エントリは足さない (既存があれば除去)。`LauncherOption` のみ `Disabled` にする (Tahoe の OpenCore が rEFInd 入口を上書きしないため) | 既存 `EFI/OC` の config へ Golden Gate 用 kext/プロパティを統合 (リネームなし) |
| 起動入口 | **rEFInd 0.14.2 シム**。ファームウェアのブートエントリが `\EFI\OC\OpenCore.efi` を直接指すため、そのパス自体を rEFInd にする: `EFI/OC/OpenCore.efi` = rEFInd + `EFI/OC/refind.conf`。`EFI/BOOT/BOOTx64.efi` = rEFInd + `EFI/BOOT/refind.conf` (元の `BOOTx64.efi` は `EFI/BOOT/BOOTx64-OpenCore.efi` へ退避、戻せる)。`EFI/refind/refind_x64.efi` + `refind.conf` にも同じメニュー (timeout 5、既定 `macOS Tahoe`、`scanfor manual`、表示名 `macOS Tahoe` → `/EFI/OC-Tahoe/OpenCore.efi` / `Golden Gate` → `/EFI/OC-GoldenGate/OpenCore.efi`) | OpenCore ピッカー (1つの config で両 OS) |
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

## なぜ rEFInd か (chainload 不可の実測)

OpenCore から OpenCore への chainload (`Misc>Entries` のデバイスパス
エントリ、`BlessOverride`、UEFI ブートエントリ経由のいずれも) は、
IdeaPad 320 実機で `Nested ReRun not supported` /
`StartImage failed - Already started` となり起動できない。
`InstanceIdentifier` を分けても回避できない (2026-12-30 実機確定)。
そのため分離方式の既定入口は rEFInd とする。ただし
`EFI/BOOT/BOOTx64.efi` だけを rEFInd にしても、ファームウェアの
ブートエントリが `\EFI\OC\OpenCore.efi` を直接指すため Tahoe の
OpenCore が直接起動し、rEFInd は表示されない (2026-12-30 実機)。
そこで Tahoe の `EFI/OC` 一式を `EFI/OC-Tahoe` へリネームし、
`EFI/OC/OpenCore.efi` + `EFI/OC/refind.conf` を rEFInd シムにする。
`EFI/BOOT/BOOTx64.efi` + `EFI/BOOT/refind.conf` と
`EFI/refind/refind_x64.efi` + `refind.conf` にも同じバイナリ・
同じメニュー (Tahoe は `/EFI/OC-Tahoe/OpenCore.efi`) を置く。
適用済み (OC-Tahoe 存在 + シムが pin 済み rEFInd) での再実行は
冪等で、想定外の状態 (OC と OC-Tahoe の両方に実 OpenCore 等) は
書き込み前に拒否する。rEFInd はインストール時に
公式 SourceForge
(`https://sourceforge.net/projects/refind/files/0.14.2/refind-bin-0.14.2.zip/download`)
から取得し、zip と `refind_x64.efi` の両方の SHA256 を pin と照合して
からでないと ESP へ書かない (不一致は書き込み前に停止)。生成と配置は
`src/ggpatcher/esp.py` (`refind_conf` / `refind_plan` / `fetch_refind` /
`install_refind` / `restore_refind_entry`)、パイプラインでは
ESP バックアップ直後の `refind` 段階 (管理者) で行う。既定が Tahoe
なので、組立が失敗しても Tahoe がそのまま起動する。入口を戻す場合は
`ggpatcher refind restore --efi-dir /Volumes/EFI/EFI --execute --confirm`
(`EFI/OC` シムを除去し、`EFI/OC-Tahoe` を `EFI/OC` へ戻し、
退避した `BOOTx64-OpenCore.efi` を `BOOTx64.efi` へ戻す。
`LauncherOption` は `Disabled` のまま)。
