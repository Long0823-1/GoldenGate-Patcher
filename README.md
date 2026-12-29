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
| 起動 | 既存 ESP の OpenCore から Tahoe / Golden Gate を選択起動 |
| USB 経由 | USB メモリにインストーラ (ESP + Tahoe Recovery + kit) を作り、そこからもインストール可能 |
| GPU | 実 GPU 対応パックで対応 (下表)。仮想 GPU (reims-vgpu) は使わない |
| macOS 本体 | 同梱しない。入力は Apple CDN 等から取得し SHA256 検証する |

## GPU 対応状況

| GPU ファミリ | 例 | 状態 |
|---|---|---|
| `intel-ivb` | HD Graphics 4000 | hao-patcher 上流で実証済み (MacBookPro9,2) |
| `intel-skl` / `intel-kbl` | HD 530 / UHD 620 | パック定義済み・実機未検証 (Tahoe donor 経路) |
| `intel-cfl` | UHD 620 / 630 (Comet Lake) | パック定義済み・実機未検証 (hao 語彙への追加が前提) |
| `amd-polaris` | Radeon RX 560 / 570 / 580 | パック定義済み・実機未検証 |
| `amd-vega` / `amd-navi` | Vega 56 / RX 5700 | パック定義済み・実機未検証 |
| `generic-software` | 上記以外 | ソフトウェア描画フォールバック |

詳細は [docs/gpu.md](docs/gpu.md)。

## 現在の状態

**まだ実機インストールは完走していません。** 正直に書きます。

- LSM 側の方式は VM (QEMU + reims-vgpu) で Golden Gate 27.2.1 の
  インストール完走・デスクトップ到達・Metal 動作まで実証済みです。
- しかし上流の組立入口 (`golden-assemble.sh` / `golden-image.py`) は
  **ディスク全体を消去する前提**で、起動中ディスクへの書き込みを拒否します。
  別パーティションへ入れるには「コンテナ対象モード」の新規実装が要ります。
  これが本プロジェクトの中心作業です ([ROADMAP.md](ROADMAP.md))。
- 本リポジトリの現行コードは、その前段として実働する部分です:
  前提チェック (Tahoe / Intel / SIP・AMFI / 空き容量 / GPU 判定)、
  パーティション計画の生成、GPU パック定義、USB インストーラ作成の入口、
  そして**書き込み前に必ず止まる安全ゲート**
  (kit がコンテナ対象モードに対応していない限り `--execute` は rc=3 で停止)。

## 使い方 (現行)

Tahoe 上で:

```sh
# 前提チェックと GPU 判定 (読み取りのみ)
python3 -m ggpatcher preflight

# 別パーティション 80GiB へのインストール計画を表示 (書き込みなし)
python3 -m ggpatcher plan --size-gib 80

# USB インストーラ作成の計画 (書き込みなし。--execute で初めて書く)
scripts/make-usb.sh --kit /path/to/kit --esp /path/to/EFI
```

`PYTHONPATH=src` を付けるか、`pip install -e .` してください。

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
