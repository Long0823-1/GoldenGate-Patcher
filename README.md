# GoldenGate Patcher

> **⚠️ 実験的プロジェクト (Experimental)**
> [Linux Subsystem for macOS (ARM Support)](https://github.com/Long0823-1/Linux-Subsystem-for-macOS-ARM-Support)
> の Golden Gate インストール方式を応用し、**Intel 実機 PC** に
> macOS 27 (Golden Gate) をインストールするためのパッチャーです。
> 日常利用を想定していません。失って困るデータを置かないでください。

Golden Gate は Apple Silicon (ARM64) 専用で、Intel 対応は Tahoe (macOS 26) が
最後です。本プロジェクトは hao-patcher 方式
(Golden Gate System/Data + Darwin 27 x86_64 カーネル + Tahoe 由来 Intel
kext/ブートファイル + OCLP + hao-runtime による ARM 専用プログラム変換) を、
仮想マシンではなく実機へ適用します。

## 条件・仕様

| 項目 | 内容 |
|---|---|
| 前提 OS | **Tahoe (macOS 26) がインストール済み**の Intel PC (Hackintosh) |
| インストール先 | Tahoe とは**別パーティション** (専用 APFS コンテナ)。Tahoe は消さない |
| 起動 | 既存 ESP の rEFInd 入口から Tahoe (既定) / Golden Gate を選択起動 (分離方式。Tahoe は `EFI/OC-Tahoe` へリネームし、ファームウェアが指す `EFI/OC/OpenCore.efi` 自体が rEFInd シム)。OpenCore 同士の chainload は実機で不可 (`Nested ReRun` / `Already started`) |
| ピッカー | 各 OpenCore には対応 OS だけ表示 (他方 OS・Recovery 等はスペースキーでも出ない)。初回 GG 起動は verbose (`-v`、起動確認後に GUI で外せる) |
| GG 側 OC | Tahoe 構成 (Kext/ACPI/Drivers/設定) 基礎 + GG 差分のみ。ESP 空きは自動確保 (ログ/旧バックアップ掃除→優先順位 必須>GPU/入力>音声>Wi-Fi/Bluetooth>その他、削除・除外は事前表示) |
| ボリューム名 | GG 側は `Golden Gate` / `Golden Gate - Data` で Tahoe と区別 |
| アシスタント App | 初回組立時に GoldenGatePatcher.app を GG 側 Data の `/Applications` へ同梱。GG 起動後は Launchpad /「アプリケーション」から起動してパッチ作業可 |
| USB 経由 | USB メモリにインストーラ (ESP + Tahoe Recovery + kit) を作り、そこからもインストール可能 |
| GPU | 実 GPU 対応パックで対応 (下表)。仮想 GPU (reims-vgpu) は使わない |
| macOS 本体 | 同梱しない。入力は Apple CDN 等から取得し SHA256 検証する |

## GPU 対応状況

| GPU ファミリ | 例 | 状態 |
|---|---|---|
| `intel-ivb` | HD Graphics 4000 | hao-patcher 上流で実証済み (MacBookPro9,2) |
| `intel-skl` / `intel-kbl` | HD 530 / UHD 620 (8086:5916/5917) | パック定義済み・実機未検証 (Tahoe donor 経路) |
| `intel-cfl` | UHD 620 / 630 (Comet Lake) | パック定義済み・実機未検証 (hao 語彙への追加が前提) |
| `amd-polaris` | Radeon RX 560 / 570 / 580 | パック定義済み・実機未検証 |
| `amd-vega` / `amd-navi` | Vega 56 / RX 5700 | パック定義済み・実機未検証 |
| `generic-software` | 上記以外 | ソフトウェア描画フォールバック |

詳細は [docs/gpu.md](docs/gpu.md)。

## 現在の状態

**インストーラーアプリは実行できる段階です。ただし実機インストールは
まだ完走していません (実機未検証)。** 正直に書きます。

- GUI アプリ (SwiftUI) がビルドでき、`.app` バンドルとして配布・起動
  できます (コア同梱、CI で artifact 化)。前提チェック、パーティション
  計画表示、インストールオプション (モード/サイズ/GPU/config方式
  分離・マージ/kit/ESP/対象/verbose/アシスタントApp同梱)、USB
  インストーラー作成 (対象デバイス明示+確認ダイアログ必須)、
  ピッカー/verbose適用、ESP空き自動確保、GG側OC生成、上流チェックが
  GUI から動きます。
- GUI の「インストール」は全工程パイプラインを実行します: 前提
  チェック → 入力取得 (SHA256検証) → made-on-mac生成 → payload生成
  → Boot KCリンク → kit staging → ESPバックアップ → rEFInd入口配置
  (分離方式。公式 SourceForge から取得し SHA256 検証。Tahoe の
  `EFI/OC` は `EFI/OC-Tahoe` へリネームし `EFI/OC` が rEFInd シム、
  元の `BOOTx64.efi` は `BOOTx64-OpenCore.efi` へ退避) → 対象コンテナへ
  組立 → ピッカー絞り込み/ボリューム名 → アシスタントApp同梱
  (GG側Dataの `/Applications`)。**管理者パスワードは開始時に1回だけ** macOS のシステム
  ダイアログで求められます (パスワードはアプリが受け取らず保存も
  しません)。特権段階 (KCリンク・組立) はその認可で実行し、通常
  段階は元ユーザで実行されます。進捗バーと段階ログが表示され、
  失敗時は段階名と理由が出て、再実行でその段階から再開します
  (完了済み段階はスキップ)。ESP が既にマウントされていればその
  マウントを借用し (unmount しません)、未マウントなら自動で
  マウントして後片付けも自動で行います。組立途中で失敗した
  コンテナ (System/Data/Preboot/Recovery/VM 作成済み、recipes等で
  失敗した状態を含む) は、前回失敗した組立の build.json 記録
  (group UUID / 記録ボリューム位置) と照合できた場合のみ再開対象
  として認識します。照合できない OS 入りコンテナ、候補が複数ある
  場合、Tahoe 自身のコンテナは拒否します。kit 内 codeid_carrier の
  build.json hash 形式 (producer形式 carrier_o /
  hao_runtime.libhao_codeid_a) は stage-kit と組立直前に検査し、
  形式不一致・未記録・hash不一致は理由付きで組立前に停止します。
- 安全ゲートは維持されます。対象コンテナは明示確認必須、kit が
  コンテナ対象モード (`capabilities.partition_target`) を宣言して
  いない、または上流コミット記録が pin と一致しない場合、組立前に
  rc=3 で停止します。組立の書き込み先は ESP の
  `EFI/OC-GoldenGate/` のみで、Tahoe 側 `EFI/OC-Tahoe/` (未移行時は
  `EFI/OC/`) や rEFInd シム `EFI/OC/` へは書きません。
  そのため組立前に `EFI/OC-GoldenGate` が実ディレクトリ
  (config.plist 付き) として実在し、Tahoe 側やシムと別物で
  あることを確認し、無ければ rc=3 で停止します (hao-assemble
  側でも同じガードが働きます)。Tahoe を消す経路はありません。
- LSM 側の方式は VM (QEMU + reims-vgpu) で Golden Gate 27.2.1 の
  インストール完走・デスクトップ到達・Metal 動作まで実証済みです。
- hao-patcher 側のコンテナ対象モードは、新構成 (Go) への移植作業中
  です。それが接続・検証されるまで、実機への書き込みは行われません。

### できること / できないこと

| できる | できない (未検証・未接続) |
|---|---|
| 前提チェック (Tahoe/Intel/SIP/AMFI) と結果表示 | 実機への Golden Gate インストール完走 |
| 別パーティション計画の生成・表示 (拒否条件付き) | USB インストーラーからの起動・導入完走 |
| GPU パック判定、config 分離/マージ生成、rEFInd 入口生成・配置・復元 (テスト済み) | 実 GPU での Metal 動作 (intel-ivb 以外) |
| USB 作成計画の表示 (デバイス明示+確認必須) | GUI での実機インストール完走 (未検証) |
| 全工程パイプライン (入力取得〜組立、再開付き) | |
| 上流 (hao-patcher/hao-runtime) 更新チェック | |

## 実行手順

### アプリ (.app) をビルドして起動 (macOS / Tahoe 上)

```sh
git clone https://github.com/Long0823-1/GoldenGate-Patcher
cd GoldenGate-Patcher
scripts/build-app.sh            # dist/GoldenGatePatcher.app を生成
open dist/GoldenGatePatcher.app
```

- ビルドには Xcode Command Line Tools (`swift`) が必要です。
- .app には ggpatcher コアが同梱されるため、pip install は不要です
  (`python3` はシステムのものを使います)。
- ad-hoc 署名のみで、Developer ID 署名・公証はしていません。
  Gatekeeper に止められた場合は右クリック→「開く」で起動してください。
- CI (macOS) でも同じ .app をビルドし、artifact
  `GoldenGatePatcher-app` として配布しています。

### GUI の使い方 (ウィザード形式)

macOS 27 (Liquid Glass) 基準のデザインで、5ステップの
ウィザードで進みます: ようこそ → 自動検出 → 設定 → 確認 →
進行状況。メンテナンス (ピッカー/ESP/起動プロファイル/
GPUドライバ/snapshot) は右上のボタンから開きます。

1. ようこそ: モード (別パーティション / USBインストーラー作成)
   を選ぶ。
2. 自動検出: 対象コンテナ・ESP・kit・作業フォルダ・Tahoe側の
   容量を自動選択する (読み取りのみ)。手入力は不要で、曖昧な
   ものは推測せず未選択+理由表示になる。USBデバイスだけは
   消去対象のため明示選択必須 (自動選択しない)。手入力したい
   場合は「詳細設定」から上書きできる。「前提チェック」
   「上流チェック」もここで実行できる。
3. 設定: サイズ、config方式 (分離=推奨 / マージ)、GPUパック、
   初回verbose、アシスタントApp同梱を選ぶ。既存Golden Gateの
   再生成 (削除→再作成→既存kitで再組立、Tahoeは消えない) も
   ここから実行できる。
4. 確認: 内容を確認し「計画を表示」で dry-run 計画と安全ゲート
   を見てから「インストール開始」。管理者パスワードは開始時に
   1回だけ求められる。
5. 進行状況: 進捗バーと段階ログが表示され、失敗時は段階名と
   理由が出て、再実行でその段階から再開する (完了済み段階は
   スキップ)。

Tahoe構成の流用は標準生成 (`gg-config` 段階) に含まれるため、
別途の取り込み適用は不要です。Golden Gate起動後は同梱された
GoldenGatePatcher (Launchpad /「アプリケーション」) から
ピッカー/verbose切替、ESP調整、GG側OC再生成ができます。

### コア CLI のみで実行

```sh
export PYTHONPATH=src
python3 -m ggpatcher autodetect                      # 対象/ESP/kit自動検出 (読み取りのみ)
python3 -m ggpatcher preflight --esp-device disk0s2  # ESP空きも評価
python3 -m ggpatcher plan --size-gib 80 --container-gib 240 --free-gib 120
python3 -m ggpatcher install --container disk5 --esp-device disk0s1 \
    --tahoe-container-gib 240 --tahoe-free-gib 120   # dry-run
python3 -m ggpatcher usb --usb-device disk4          # dry-run
python3 -m ggpatcher pipeline status --options opts.json   # 段階状態
python3 -m ggpatcher pipeline run --options opts.json \
    --execute --elevate --confirm-container disk1    # 全工程 (認可1回)
python3 -m ggpatcher check-upstream                  # 上流更新チェック
python3 -m ggpatcher recreate plan --esp-device disk0s2  # 再生成計画 (dry-run)
python3 -m ggpatcher recreate run --options opts.json \
    --execute --elevate --confirm-container disk1    # GG削除→再作成→再組立 (認可1回)
python3 -m ggpatcher refind plan                     # rEFInd入口の計画表示
python3 -m ggpatcher refind install --efi-dir /Volumes/EFI/EFI \
    --execute --confirm                              # rEFInd入口を配置
python3 -m ggpatcher refind restore --efi-dir /Volumes/EFI/EFI \
    --execute --confirm                              # シム除去+OC-TahoeをOCへ+元のBOOTx64.efiへ戻す
# import-tahoe は診断/手動用。標準フローでは別途の取り込み適用は行わない
python3 -m ggpatcher import-tahoe list --efi-dir /Volumes/EFI/EFI
python3 -m ggpatcher import-tahoe plan --efi-dir /Volumes/EFI/EFI \
    --wifi ForbiddenItlwm.kext                       # サイズ/衝突確認
python3 -m ggpatcher import-tahoe apply --efi-dir /Volumes/EFI/EFI \
    --backup ~/gg-build/backup/esp-before-import.tar \
    --execute --confirm                              # GG起動後に適用
python3 -m ggpatcher picker plan --efi-dir /Volumes/EFI/EFI
python3 -m ggpatcher picker apply --efi-dir /Volumes/EFI/EFI \
    --no-verbose-boot --backup ~/gg-build/backup/esp.tar \
    --execute --confirm                              # 起動確認後に-vを外す
python3 -m ggpatcher esp-cleanup plan --efi-dir /Volumes/EFI/EFI
# 代替Wi-Fi: ForbiddenItlwmはTahoeビルド限定、OCLP Wi-Fiパッチは
# Broadcom向けでIntelに効かない。既定autoはTahoe構成から推測し、
# Intel Wi-Fi環境ではminhnhan AirportItlwm Golden Gateビルド
# (SHA256 pin検証) + Eric BlueToolFixup 2.8.1 (macOS 14-27) を配置
python3 -m ggpatcher boot-profile plan --efi-dir /Volumes/EFI/EFI \
    --wifi-alt auto            # auto|minhnhan|none、--eric-bt/--no-eric-bt
python3 -m ggpatcher separate-config plan --efi-dir /Volumes/EFI/EFI
python3 -m ggpatcher assistant-app plan \
    --data-volume-dir /Volumes/Data                   # GG側/Applicationsへ同梱
scripts/make-usb.sh --kit /path/to/kit --esp /path/to/EFI \
    --basesystem /path/to/BaseSystem.dmg             # dry-run
```

上流追随の仕組みと更新対応手順は [docs/upstream.md](docs/upstream.md)。

## 構成

```
GoldenGate Patcher.app (SwiftUI, Tahoe 上で実行)
  │  モード選択 (別パーティション / USB作成)、サイズ、GPUパック、
  │  kit・ESP・対象コンテナ等のオプション画面。確認ダイアログ付き。
  │  オプションは JSON でコアへ渡すだけ (GUI 独自の書き込み経路なし)
  └─ ggpatcher コア (Python): preflight / plan / GPU 判定 / ESP マージ /
     コンテナ検証 / 安全ゲート
       ├─ kit 組立: ARM-Support の fetch-inputs / build-installer-kit を流用
       ├─ 組立本体: hao-patcher の golden-assemble (コンテナ対象モードを追加予定)
       └─ USB: ARM-Support の pack-installer-image (ESP+Recovery+kit) を流用
```

依存リポジトリ (フォーク):

- [Long0823-1/Linux-Subsystem-for-macOS-ARM-Support](https://github.com/Long0823-1/Linux-Subsystem-for-macOS-ARM-Support) — 本プロジェクトの母体。kit 組立・Recovery 入口・USB 像詰め込み
- [Long0823-1/hao-patcher](https://github.com/Long0823-1/hao-patcher) — Golden Gate を Intel で起動するパッチ方式 (上流 lythka/hao-patcher)。組立本体 golden-assemble のコンテナ対象モードはここへ実装する
- [lythka/hao-runtime](https://github.com/lythka/hao-runtime) — ARM 専用プログラム変換の実体 (x86_64 launch stub + HaoExec kext)。鮮度は kit 組立時に upstream HEAD と照合する
- [lzhoang2801/OpCore-Simplify](https://github.com/lzhoang2801/OpCore-Simplify) — 実機ハードウェア判定と OpenCore EFI 生成の参考 (iGPU の AAPL,ig-platform-id 等の値はこちらを参照)。ただし本プロジェクトは既存 EFI を作り直さず、Tahoe が起動している既存 config へマージする点が差分
- OpenCore / OpenCore Legacy Patcher (Dortania)
- [rEFInd](https://www.rodsbooks.com/refind/) 0.14.2 — 分離方式の起動入口
  (`EFI/OC` シム + `EFI/BOOT` + `EFI/refind`、Tahoe は `EFI/OC-Tahoe`)。
  同梱せず、インストール時に公式 SourceForge から取得して SHA256
  (zip / `refind_x64.efi`) を検証してから配置する

## 注意

- **ライセンス**: Apple の macOS ライセンスは macOS の実行を Apple 製
  ハードウェア上に限定しています。PC 上での起動はその条件に反します。
  研究・実験目的です。
- hao 方式はセキュリティ緩和 (SIP 部分無効、AMFI 緩和、SSV/Secure Boot
  無効) を伴います。
- パーティション操作は失敗すると Tahoe ごと起動不能になり得ます。
  実行前に ESP と重要データのバックアップを取ってください
  ([docs/safety.md](docs/safety.md))。

## 支援

開発・保守活動を Ko-fi で支援できます。

[Ko-fiで支援する](https://ko-fi.com/long0823)

## ライセンス

自作コード・文書は MIT License。第三者コード、Apple コンポーネントは
各自の条件に従います。macOS 本体は含まれません。

## 実機実測メモ (IdeaPad 320, 2026-12-29)

- Tahoe 26.7.5 / x86_64 / SIP Filesystem Protections: disabled。
  boot-args は `-btleadv darkwake=0 unfairgva=4` で
  `amfi_get_out_of_my_way=1` が無く、前提チェックで不足として検出される。
- GPU は Intel UHD Graphics 620 (8086:5916, Kaby Lake) → `intel-kbl`。
- ESP (disk0s2) は 97MiB 中 35MiB 空き、既存 OC は 52M。分離方式は
  OC 一式の複製ではなく、参照されるドライバ/ACPI/kext だけの
  スリム構成で作る。前提チェック (`preflight --esp-device`) が
  空き不足を検出した場合はマージ方式を提案する。
- Tahoe コンテナ 254.4GB、空き 219.1GB で別パーティション計画は成立。
