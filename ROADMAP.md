# ROADMAP

## v0.1 (現在)

- [x] 前提チェック (Tahoe / Intel / SIP / AMFI) と GPU 判定
- [x] 別パーティション計画の生成と拒否条件 (テスト済み)
- [x] GPU パック定義 (8 ファミリ)
- [x] fail-closed 安全ゲート (`--execute` は書き込み前に停止)
- [x] SwiftUI アプリ骨格、USB 作成入口 (dry-run)

## v0.2 インストーラーアプリ実行可能段階

- [x] GUI アプリの .app バンドル化 (コア同梱、build-app.sh、CI artifact)
- [x] GUI から前提チェック / 計画表示 / オプション / USB作成 / 上流チェック
- [x] 上流追随: upstream-pins.json、check-upstream、週次CIで issue 起票
- [x] コア CLI 一通りの E2E テスト

## v0.3 コンテナ対象モード

- [x] Patcher 側: 既存 ESP へのマージ (esp.py、冪等・バックアップ付き)
- [x] Patcher 側: 対象コンテナ検証 (container.py、Tahoe/非空を拒否)
- [x] Patcher 側: install/usb コマンドと options JSON、GUI オプション画面
- [ ] hao-patcher フォークへ対象束縛の書き換え
      (全体ディスク → 指定 APFS コンテナ、docs/partition.md)
- [ ] レイアウト段を既存コンテナ前提へ変更
- [ ] kit.json へ `capabilities.partition_target` を追加
- [ ] 隔離ディスクイメージでの組立検証 (実機前に必ず)

## v0.4 実機検証

- [ ] UHD 620 機 (IdeaPad 320 / G83) で別パーティションへ導入、
      rEFInd シム入口 (`EFI/OC` = rEFInd、Tahoe は `EFI/OC-Tahoe`)
      での選択起動 (OpenCore chainload は実機不可)、
      Metal 動作を実測
- [ ] RX 570 (amd-polaris) で同上
- [ ] USB 経由インストールの完走
- [ ] ESP マージと復元の実測
- [x] 標準動作 (2026-12-30): ピッカー絞り込み (対応OSのみ、
      スペースキーでも他方は出ない)、初回verbose、GG側OCは
      Tahoe構成基礎+GG差分、ESP空き自動確保 (掃除→優先順位)、
      ボリューム名 Golden Gate 系、アシスタントApp同梱
      (GG側Dataの/Applications) -- 実機確認は未検証

## v1.0

- [ ] アプリから一連の操作 (チェック→計画→実行→起動確認) を完結
- [ ] 検証結果を README の対応表へ反映 (実証済み/未検証を分ける)
