import SwiftUI

/// Maintenance sheet: picker/ESP/boot-profile/GPU-donor/snapshot
/// actions for an existing Golden Gate install. Same core
/// commands as the CLI; EFI folder and GG volumes come from
/// auto-detection (MaintenanceDefaults), editable here.
struct MaintenanceView: View {
    @Binding var options: InstallOptions
    @Binding var output: String
    @Binding var running: Bool
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var defaults = MaintenanceDefaults.shared

    @State private var confirmPicker = false
    @State private var confirmCleanup = false
    @State private var confirmSeparate = false
    @State private var confirmBootProfile = false
    @State private var confirmUninstall = false
    @State private var oclpWifiBt = false
    @State private var servicesEnabled = true
    @State private var wifiAlt = "auto"
    @State private var gpuDonor = "auto"
    @State private var gpuAccelerate = false
    @State private var ericBt = true

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Label("メンテナンス", systemImage: "wrench.and.screwdriver")
                    .font(.title2).bold()
                Spacer()
                Button("閉じる") { dismiss() }
                    .secondaryButton()
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    pickerCard
                    bootProfileCard
                    gpuCard
                    uninstallCard
                    logCard
                }
            }
        }
        .padding(20)
        .frame(minWidth: 720, minHeight: 620)
        .confirmationDialog(
            "ピッカー絞り込み/verboseを適用しますか？",
            isPresented: $confirmPicker) {
            Button("適用", role: .destructive) {
                runCore(pickerArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("TahoeピッカーにはTahoeのみ、Golden Gate"
                 + "ピッカーにはGolden Gateのみ表示します。"
                 + "verbose (-v) は"
                 + (options.verboseBoot ? "ON" : "OFF")
                 + "。適用前にESP全体をバックアップします。")
        }
        .confirmationDialog(
            "ESP掃除を適用しますか？",
            isPresented: $confirmCleanup) {
            Button("掃除を適用", role: .destructive) {
                runCore(["esp-cleanup", "apply",
                         "--efi-dir", defaults.efiDir,
                         "--execute", "--confirm"])
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("OpenCoreログ・古いconfigバックアップ等を"
                 + "削除します。Tahoe起動に必要なものは"
                 + "消しません。")
        }
        .confirmationDialog(
            "起動プロファイルを適用しますか？",
            isPresented: $confirmBootProfile) {
            Button("適用", role: .destructive) {
                runCore(bootProfileArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: { Text(bootProfileConfirmMessage) }
        .confirmationDialog(
            "GG側OCを生成/更新しますか？",
            isPresented: $confirmSeparate) {
            Button("生成/更新", role: .destructive) {
                runCore(separateArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("Tahoe構成を基礎にGG必須差分だけ上書きします。"
                 + "適用前にESP全体をバックアップします。")
        }
        .confirmationDialog(
            "Golden Gateを削除してTahoeへ統合しますか？",
            isPresented: $confirmUninstall) {
            Button("削除して統合", role: .destructive) {
                runCore(uninstallArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("警告: Golden Gateコンテナ "
                 + "\(options.container) を削除します。"
                 + "Golden Gate側のデータは消えます。"
                 + "空いた容量はTahoeコンテナへ統合し、"
                 + "ESPのrEFInd入口とOC-GoldenGateも"
                 + "後始末します。対象は実行直前に再特定され、"
                 + "一致しなければ停止します。Tahoeは消えません。"
                 + "管理者パスワードは開始時に1回だけ"
                 + "求められます。")
        }
    }

    private var pickerCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("ピッカー・ESP・GG側OC（標準動作）",
                  systemImage: "list.bullet.rectangle")
                .font(.headline)
            Text("各ピッカーには対応OSだけを表示します。"
                 + "GG側OCはTahoe構成を基礎にGG差分だけ上書きし、"
                 + "ESP空きは自動確保します。")
                .font(.callout).foregroundStyle(.secondary)
            DetectRow(label: "EFIフォルダ", value: defaults.efiDir)
            HStack {
                Button("ピッカー/verbose計画") {
                    runCore(pickerArgs(execute: false))
                }
                Button("ピッカー/verboseを適用") {
                    confirmPicker = true
                }
                Button("ESP空きを自動確保（計画）") {
                    runCore(["esp-cleanup", "plan",
                             "--efi-dir", defaults.efiDir])
                }
                Button("ESP掃除を適用") { confirmCleanup = true }
            }
            HStack {
                Button("GG側OC生成計画") {
                    runCore(separateArgs(execute: false))
                }
                Button("GG側OCを生成/更新") {
                    confirmSeparate = true
                }
                Toggle("初回verbose (-v)",
                       isOn: $options.verboseBoot)
            }
        }
        .glassCard()
        .disabled(running)
    }

    private var bootProfileCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("起動プロファイル・Wi-Fi/Bluetooth",
                  systemImage: "wifi")
                .font(.headline)
            Toggle("OCLP Wi-Fi/Bluetoothパッチ",
                   isOn: $oclpWifiBt)
            Toggle("bluetoothd/searchpartyd/mds有効",
                   isOn: $servicesEnabled)
            Picker("代替Wi-Fi kext", selection: $wifiAlt) {
                Text("自動 (Tahoe構成から推測)").tag("auto")
                Text("minhnhan AirportItlwm (GGビルド)")
                    .tag("minhnhan")
                Text("なし").tag("none")
            }
            Toggle("Eric BlueToolFixup", isOn: $ericBt)
            DetectRow(label: "GG Data", value: defaults.ggDataDir)
            HStack {
                Button("起動プロファイル計画") {
                    runCore(bootProfileArgs(execute: false))
                }
                Button("起動プロファイルを適用") {
                    confirmBootProfile = true
                }
            }
        }
        .glassCard()
        .disabled(running)
    }

    private var gpuCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("GPUドライバ・snapshot",
                  systemImage: "cpu")
                .font(.headline)
            Picker("TahoeドナーGPU driver", selection: $gpuDonor) {
                Text("自動 (CPU/GPU世代で選択)").tag("auto")
                Text("なし (ソフトウェア描画)").tag("none")
            }
            Toggle("GPU加速 (デスクトップ確認後)",
                   isOn: $gpuAccelerate)
            DetectRow(label: "GG System",
                      value: defaults.ggSystemDir)
            DetectRow(label: "GG System device",
                      value: defaults.ggDevice)
            HStack {
                Button("GPU driver取得・組み込み計画") {
                    runCore(["gpu-donor", "plan",
                             "--gpu-donor", gpuDonor])
                }
                Button("GPU driverを取得して組立overlayへ") {
                    runCore(["gpu-donor", "overlay",
                             "--gpu-donor", gpuDonor])
                }
            }
            HStack {
                Button("GG snapshot一覧") {
                    runCore(["gpu-donor", "snapshots",
                             "--gg-device", defaults.ggDevice])
                }
                Button("起動snapshotを1つ前に戻す") {
                    runCore(["gpu-donor", "rollback",
                             "--gg-device", defaults.ggDevice,
                             "--gg-root", defaults.ggSystemDir,
                             "--execute", "--elevate"])
                }
            }
        }
        .glassCard()
        .disabled(running)
    }

    private var uninstallCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Golden Gate削除・Tahoe統合",
                  systemImage: "trash")
                .font(.headline)
            Text("Golden Gateコンテナを削除し、空いた容量を"
                 + "Tahoeコンテナへ統合します。ESPのrEFInd入口は"
                 + "戻し、OC-GoldenGateも削除します。"
                 + "Tahoeは消えません。")
                .font(.callout).foregroundStyle(.secondary)
            DetectRow(label: "対象コンテナ",
                      value: options.container)
            DetectRow(label: "ESP", value: options.espDevice)
            HStack {
                Button("削除・統合計画") {
                    runCore(uninstallArgs(execute: false))
                }
                Button("Golden Gateを削除してTahoeへ統合") {
                    confirmUninstall = true
                }
                .disabled(options.container.isEmpty)
            }
        }
        .glassCard()
        .disabled(running)
    }

    private var logCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("ログ", systemImage: "terminal").font(.headline)
            ScrollView {
                Text(output.isEmpty ? "（まだ出力はありません）"
                                     : output)
                    .font(.system(.callout, design: .monospaced))
                    .frame(maxWidth: .infinity,
                           alignment: .leading)
                    .textSelection(.enabled)
            }
            .frame(minHeight: 140, maxHeight: 220)
        }
        .glassCard()
    }

    private var bootProfileConfirmMessage: String {
        "Tahoe同一identity/quirks/boot-args、"
            + "TahoeドナーGPU driver (CPU/GPU世代で選択)、"
            + "ネットワーク/Bluetooth kext有効化、"
            + "OCLP Wi-Fi/Bluetoothパッチ"
            + (oclpWifiBt ? "あり" : "なし (既定)") + "、"
            + "bluetoothd/searchpartyd/mds"
            + (servicesEnabled ? "有効 (既定)" : "無効") + "、"
            + "代替Wi-Fi kext (\(wifiAlt))、"
            + "VPXFixupはGG側へ入れない (既定除外) を"
            + "適用します。適用前にESP全体をバックアップします。"
    }

    private func backupPath(_ name: String) -> String {
        let stamp = ISO8601DateFormatter().string(from: Date())
            .replacingOccurrences(of: ":", with: "")
        return NSHomeDirectory() + "/gg-build/backup/" + name
            + "-" + stamp + ".tar"
    }

    private func pickerArgs(execute: Bool) -> [String] {
        var args = ["picker", execute ? "apply" : "plan",
                    "--efi-dir", defaults.efiDir,
                    options.verboseBoot ? "--verbose-boot"
                                        : "--no-verbose-boot"]
        if execute {
            args += ["--execute", "--confirm",
                     "--backup", backupPath("esp-before-picker")]
        }
        return args
    }

    private func bootProfileArgs(execute: Bool) -> [String] {
        var args = ["boot-profile", execute ? "apply" : "plan",
                    "--efi-dir", defaults.efiDir,
                    "--gg-data-dir", defaults.ggDataDir,
                    oclpWifiBt ? "--oclp-wifi-bt"
                               : "--no-oclp-wifi-bt",
                    servicesEnabled ? "--services"
                                    : "--no-services",
                    "--wifi-alt", wifiAlt,
                    ericBt ? "--eric-bt" : "--no-eric-bt",
                    "--gpu-donor", gpuDonor,
                    gpuAccelerate ? "--gpu-accelerate"
                                  : "--no-gpu-accelerate"]
        if execute {
            args += ["--execute", "--confirm", "--elevate",
                     "--backup",
                     backupPath("esp-before-boot-profile")]
        }
        return args
    }

    private func separateArgs(execute: Bool) -> [String] {
        var args = ["separate-config", execute ? "apply" : "plan",
                    "--efi-dir", defaults.efiDir,
                    "--gpu-family",
                    options.gpuFamily == "auto"
                        ? "generic-software" : options.gpuFamily,
                    options.verboseBoot ? "--verbose-boot"
                                        : "--no-verbose-boot"]
        if execute {
            args += ["--execute", "--confirm",
                     "--backup", backupPath("esp-before-separate")]
        }
        return args
    }

    private func uninstallArgs(execute: Bool) -> [String] {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("ggpatcher-options.json")
        if let data = try? JSONEncoder().encode(options) {
            try? data.write(to: url)
        }
        var args = ["uninstall", execute ? "run" : "plan",
                    "--options", url.path]
        if execute {
            args += ["--execute", "--elevate",
                     "--confirm-container", options.container]
        }
        return args
    }

    private func runCore(_ arguments: [String]) {
        running = true
        CoreRunner.run(arguments, onChunk: { chunk in
            DispatchQueue.main.async { output += chunk }
        }, onDone: { status, _ in
            DispatchQueue.main.async {
                output += "$ ggpatcher "
                    + arguments.joined(separator: " ")
                    + "\n[rc=\(status)]\n"
                running = false
            }
        })
    }
}
