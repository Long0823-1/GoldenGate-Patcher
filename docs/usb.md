# USB メモリ経由のインストール

Tahoe 本体から実行する経路に加え、USB メモリからもインストールできる。

## 構成

ARM-Support の `pack-installer-image.py` を流用する。GPT 像 1 本に
3 パーティション (全 FAT32):

| # | 名前 | 内容 |
|---|---|---|
| 1 | ESP | OpenCore (実機 GPU パック込み config) |
| 2 | GGRECOVERY | Tahoe Recovery (BaseSystem.dmg + chunklist) |
| 3 | GGKIT | kit ディレクトリ (FAT32 の 4GiB 制限は分割+再結合) |

## 手順

1. Tahoe 上で `scripts/make-usb.sh --kit <kit> --esp <EFI>` で像を作り、
   USB メモリへ書く (書く前にデバイスの明示確認が必須。既定は dry-run)。
2. USB から OpenCore → Tahoe Recovery を起動する。
3. Recovery Terminal で kit 内の patcher を実行し、内蔵ディスクの
   別パーティション (無ければその場で切る) へインストールする。
4. 再起動し、内蔵 ESP の rEFInd メニュー (分離方式。`EFI/OC`
   シム経由、Tahoe は `EFI/OC-Tahoe`、既定は macOS Tahoe) から
   Golden Gate を選ぶ。

USB 経路の利点は、Tahoe 本体の SIP/AMFI 状態に依存せず組立環境を
用意できることと、失敗時に Tahoe へそのまま戻れること。
