# アーキテクチャ

母体は [Linux Subsystem for macOS (ARM Support)](https://github.com/Long0823-1/Linux-Subsystem-for-macOS-ARM-Support)。
VM 向けに実証済みの Golden Gate インストール方式を、実機向けに差し替える。

| 段 | LSM (VM) | GoldenGate Patcher (実機) |
|---|---|---|
| 前提 | Linux + QEMU/KVM | **Tahoe インストール済み Intel PC** |
| 入力取得 | fetch-inputs.py (IPSW / Tahoe installer / KDK 等、SHA256 検証) | 同じ |
| kit 組立 | build-installer-kit.py | 同じ |
| 組立環境 | Tahoe Recovery (VM 内) | Tahoe 本体、または USB の Tahoe Recovery |
| 組立先 | 空の仮想ディスク全体 | **別パーティションの専用 APFS コンテナ** |
| ブート | OpenCore ESP (仮想ディスク) | 既存 ESP の OpenCore に相乗り (Tahoe と選択起動) |
| GPU | reims-vgpu (仮想 GPU) | 実 GPU パック (`packs/gpu/`) |
| ARM ソフト | hao-runtime 変換 | 同じ |

## 差し替えが必要な箇所

1. **コンテナ対象モード** ([partition.md](partition.md)): 上流
   `golden-image.py` は `partitionDisk` でディスク全体を作り直し、
   `golden-layout.py` は起動中ディスクを拒否する。実機では Tahoe と
   同じディスクの別コンテナへ書く必要があるため、対象の束縛
   (bound_disk) とレイアウト段を「指定コンテナのみ」に書き換える。
2. **ESP 相乗り**: 上流は ESP を新規生成する。実機では既存 OpenCore
   config へ Golden Gate 用 kext/プロパティを MinKernel/MaxKernel
   ゲート付きでマージし、Tahoe の起動経路を壊さない。
3. **GPU パック** ([gpu.md](gpu.md)): reims-vgpu pack の代わりに
   実 GPU ファミリ別パックを使う。
4. **USB 経路** ([usb.md](usb.md)): ARM-Support の
   pack-installer-image (ESP + GGRECOVERY + GGKIT) を流用し、
   Recovery 内から内蔵ディスクの別パーティションへ入れる。
