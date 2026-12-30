# 安全策

- **dry-run が既定**。書き込みは `--execute` と対象の明示確認
  (`--confirm-partition diskXsY`) の両方が揃ったときだけ。
  対象は決して推測しない。
- **fail-closed ゲート**: kit がコンテナ対象モード
  (`capabilities.partition_target`) を宣言していない限り、
  `--execute` は書き込み前に rc=3 で停止する。全体ディスク消去の
  組立入口を実機へ誤って向ける事故を構造的に防ぐ。
- **Tahoe 不可侵**: 書き込み可能なのは Golden Gate 用コンテナと
  (バックアップ後の) ESP マージだけ。Tahoe のコンテナ・Preboot・
  Recovery・起動設定には書かない。
- **ESP バックアップ**: マージ前に ESP 全体をコピーし、失敗時は
  復元手順を表示する。Tahoe が起動できる状態を常に残す。
- **rEFInd 入口 (分離方式)**: 公式 SourceForge から取得し、zip と
  `refind_x64.efi` の SHA256 が pin と一致しない限り ESP へ書かない。
  ファームウェアのブートエントリが指す `\EFI\OC\OpenCore.efi`
  自体を rEFInd シムにするため、Tahoe の `EFI/OC` 一式は
  `EFI/OC-Tahoe` へリネームする (中身そのまま)。元の
  `EFI/BOOT/BOOTx64.efi` は `BOOTx64-OpenCore.efi` へ退避し
  (既存の退避を上書きしない)、`ggpatcher refind restore` で
  シム除去 + `OC-Tahoe` を `OC` へ戻す + 退避復元ができる。
  想定外のレイアウト (OC と OC-Tahoe の両方に実 OpenCore 等) は
  書き込み前に拒否する。既定起動は Tahoe (timeout 5)。
- **セキュリティ緩和の明示**: SIP 部分無効・AMFI 緩和・SSV/Secure Boot
  無効を伴う。失って困るデータを置かない。
- **秘密情報**: SMBIOS のシリアル等はリポジトリに含めない。
  パスワードはユーザ自身が入力する。
