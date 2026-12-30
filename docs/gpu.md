# GPU 対応

VM 版は仮想 GPU (reims-vgpu) だった。実機では Tahoe が既に駆動している
実 GPU を Golden Gate でも駆動する。方式は hao-patcher の GPU パック
(OCLP patchset + Tahoe donor kext + Darwin 27 向け Metal 修復) の流用。

## パック一覧 (`packs/gpu/`)

| ファミリ | 状態 | 備考 |
|---|---|---|
| intel-ivb | **実証済み** (上流) | HD 4000、MacBookPro9,2 |
| intel-skl / intel-kbl | 定義済み・未検証 | UHD 620 が最初の実機検証対象 |
| intel-cfl | 定義済み・未検証 | hao の GPUS 語彙に無い。まず上流へ語彙追加が前提 |
| amd-polaris | 定義済み・未検証 | RX 570 が最初の実機検証対象 |
| amd-vega / amd-navi | 定義済み・未検証 | RDNA2 以降は Tahoe が駆動しないため対象外 |
| generic-software | フォールバック | ソフトウェア描画。常に使える |

判定は PCI vendor/device ID の完全一致のみ (`src/ggpatcher/gpu.py`)。
未知の GPU を推測でパックに割り当てず、ソフトウェア描画に落とす。

## 未検証である理由

Tahoe donor の GPU kext が Darwin 27 カーネル + Tahoe 由来 System KC で
bind するか、Metal フレームワーク (27 自前) が旧ドライバの
IOAccelerator プラグインを列挙するかは、実イメージで測るまで分からない。
HD 4000 では上流がこの経路を通しているため、世代が新しいほど
donor との差は小さい見込みだが、見込みは実証ではない。

## Tahoeドナー選択 (CPU/GPU世代、2026-12-30)

GPUドライバはTahoeドナーから取得し、CPU世代とGPU世代の両方で
特定して選択する (`src/ggpatcher/gpu_donor.py`、GUIピッカー
「TahoeドナーGPU driver」/ CLI `gpu-donor plan|stage` /
`boot-profile --gpu-donor auto|none`)。LSMのtahoe-donor方式
(コピー内容をSHA256 manifestへ記録し、使用前に検証) を踏襲する。

実測 (IdeaPad 320、i5-8250U 第8世代Kaby Lake-R / UHD 620
8086:5916、Tahoe 26.7.5): Darwin 27にIntel GPUドライバは無く、
GG側にAppleIntelKBLGraphicsMTLDriver本体が無いため
WindowServerがMetalDeviceを作れずGUIが出ない。Tahoe側でも
MTLDriver本体はdyld shared cache内にあり、bundleコピーだけでは
不完全である。ドナー完全性はファイル単位で判定し、不完全な
間は `-igfxvesa` + skip-helloのソフトウェア描画でGUI到達させる。
完全なドナーセット (Metal driver本体含む) が揃ったときだけ
`-igfxvesa` を外して加速を有効化する。WhateverGreenは
Darwin 27で `-wegbeta` が必要で、Lilu/WEGのMaxKernel capは
27.99.99へ引き上げる。

同世代HD 620ではTahoeドナー移植でGG上Metal 3動作の実機報告が
ある (chris1111 Golden、EliteBook 840 G4)。5916自体は未検証。
