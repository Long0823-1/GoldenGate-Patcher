# ROADMAP

## v0.1 (現在)

- [x] 前提チェック (Tahoe / Intel / SIP / AMFI) と GPU 判定
- [x] 別パーティション計画の生成と拒否条件 (テスト済み)
- [x] GPU パック定義 (8 ファミリ)
- [x] fail-closed 安全ゲート (`--execute` は書き込み前に停止)
- [x] SwiftUI アプリ骨格、USB 作成入口 (dry-run)

## v0.2 コンテナ対象モード

- [x] Patcher 側: 既存 ESP へのマージ (esp.py、冪等・バックアップ付き)
- [x] Patcher 側: 対象コンテナ検証 (container.py、Tahoe/非空を拒否)
- [x] Patcher 側: install/usb コマンドと options JSON、GUI オプション画面
- [ ] hao-patcher フォークへ対象束縛の書き換え
      (全体ディスク → 指定 APFS コンテナ、docs/partition.md)
- [ ] レイアウト段を既存コンテナ前提へ変更
- [ ] kit.json へ `capabilities.partition_target` を追加
- [ ] 隔離ディスクイメージでの組立検証 (実機前に必ず)

## v0.3 実機検証

- [ ] UHD 620 機 (IdeaPad 320 / G83) で別パーティションへ導入、
      OpenCore 選択起動、Metal 動作を実測
- [ ] RX 570 (amd-polaris) で同上
- [ ] USB 経由インストールの完走
- [ ] ESP マージと復元の実測

## v1.0

- [ ] アプリから一連の操作 (チェック→計画→実行→起動確認) を完結
- [ ] 検証結果を README の対応表へ反映 (実証済み/未検証を分ける)
