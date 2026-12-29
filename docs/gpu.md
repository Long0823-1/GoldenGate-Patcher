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
