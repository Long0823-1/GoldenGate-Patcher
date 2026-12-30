import SwiftUI
import UniformTypeIdentifiers

/// GoldenGate Patcher: installs macOS 27 (Golden Gate) into a separate
/// partition beside Tahoe on an Intel PC, or builds a USB installer.
///
/// The app is only a front end. It collects install options, writes them
/// as JSON, and hands them to the ggpatcher Python core
/// (`python3 -m ggpatcher install|usb --options <file>`). All checks,
/// planning and the fail-closed write gate live in the core; the GUI has
/// no write path of its own, and core output (including refusals) is
/// shown verbatim.
@main
struct GoldenGatePatcherApp: App {
    var body: some Scene {
        WindowGroup("GoldenGate Patcher") {
            ContentView()
        }
    }
}

/// Mirror of ggpatcher.options.Options; keys match the core JSON schema.
struct InstallOptions: Codable {
    var mode: String = "partition"
    var sizeGiB: Int = 80
    var gpuFamily: String = "auto"
    var kit: String = ""
    var espDevice: String = ""
    var container: String = ""
    var partitionName: String = "Golden Gate"
    var usbDevice: String = ""
    var espDir: String = ""
    var basesystem: String = ""
    var work: String = ""
    var configMode: String = "separate"
    var wholeDisk: String = "disk0"
    var tahoeContainer: String = ""
    var tahoeContainerGiB: Int = 0
    var tahoeFreeGiB: Int = 0
    // First Golden Gate boot verbose (-v), default on; turn off
    // after a confirmed boot and re-apply from the picker section.
    var verboseBoot: Bool = true
    // Bundle this app into Golden Gate Data /Applications at
    // first assembly so patch work can be done inside Golden Gate.
    var bundleAssistantApp: Bool = true
    var assistantApp: String = ""

    enum CodingKeys: String, CodingKey {
        case mode
        case sizeGiB = "size_gib"
        case gpuFamily = "gpu_family"
        case kit
        case espDevice = "esp_device"
        case container
        case partitionName = "partition_name"
        case usbDevice = "usb_device"
        case espDir = "esp_dir"
        case basesystem
        case work
        case configMode = "config_mode"
        case wholeDisk = "whole_disk"
        case tahoeContainer = "tahoe_container"
        case tahoeContainerGiB = "tahoe_container_gib"
        case tahoeFreeGiB = "tahoe_free_gib"
        case verboseBoot = "verbose_boot"
        case bundleAssistantApp = "bundle_assistant_app"
        case assistantApp = "assistant_app"
    }
}

/// Mirror of ggpatcher.import_tahoe.Inventory (import-tahoe list --json).
struct TahoeKext: Codable, Identifiable {
    var bundle: String
    var enabled: Bool
    var minKernel: String
    var maxKernel: String
    var sizeBytes: Int
    var present: Bool
    var inGgTree: Bool
    var wifi: Bool
    var id: String { bundle }
    enum CodingKeys: String, CodingKey {
        case bundle, enabled, present, wifi
        case minKernel = "min_kernel"
        case maxKernel = "max_kernel"
        case sizeBytes = "size_bytes"
        case inGgTree = "in_gg_tree"
    }
}

struct TahoeAcpi: Codable, Identifiable {
    var path: String
    var enabled: Bool
    var sizeBytes: Int
    var present: Bool
    var inGgTree: Bool
    var id: String { path }
    enum CodingKeys: String, CodingKey {
        case path, enabled, present
        case sizeBytes = "size_bytes"
        case inGgTree = "in_gg_tree"
    }
}

struct WifiCandidate: Codable, Identifiable {
    var bundle: String
    var label: String
    var note: String
    var companion: String
    var presentInTahoe: Bool
    var enabledInTahoe: Bool
    var sizeBytes: Int
    var id: String { bundle }
    enum CodingKeys: String, CodingKey {
        case bundle, label, note, companion
        case presentInTahoe = "present_in_tahoe"
        case enabledInTahoe = "enabled_in_tahoe"
        case sizeBytes = "size_bytes"
    }
}

struct TahoeInventory: Codable {
    var kexts: [TahoeKext]
    var acpi: [TahoeAcpi]
    var wifiCandidates: [WifiCandidate]
    var wifiInferred: String
    var wifiReason: String
    enum CodingKeys: String, CodingKey {
        case kexts, acpi
        case wifiCandidates = "wifi_candidates"
        case wifiInferred = "wifi_inferred"
        case wifiReason = "wifi_reason"
    }
}

let gpuFamilies = ["auto", "intel-ivb", "intel-skl", "intel-kbl",
                   "intel-cfl", "amd-polaris", "amd-vega", "amd-navi",
                   "generic-software"]

struct ContentView: View {
    @State private var options = InstallOptions()
    @State private var output = "前提チェックを実行してください。"
    @State private var running = false
    @State private var confirmInstall = false
    @State private var confirmUSB = false
    @State private var pickingKit = false
    @State private var pickingESPDir = false
    @State private var pickingBaseSystem = false
    @State private var stageStates: [String: String] = [:]
    @State private var completion = ""
    // Tahoe configuration import (after Golden Gate boots): reuse the
    // kexts/ACPI that already boot Tahoe, Wi-Fi kext selectable.
    @State private var importEfiDir = "/Volumes/EFI/EFI"
    @State private var inventory: TahoeInventory?
    @State private var selectedKexts: Set<String> = []
    @State private var selectedAcpi: Set<String> = []
    @State private var wifiChoice = "none"
    @State private var confirmImport = false
    @State private var confirmPicker = false
    @State private var confirmCleanup = false
    @State private var confirmSeparate = false

    /// Pipeline stages in order; mirrors ggpatcher.pipeline.
    private let pipelineStages = [
        ("preflight", "前提チェック"),
        ("fetch-inputs", "入力取得 (SHA256検証)"),
        ("made-on-mac", "made-on-mac生成"),
        ("payload", "payload生成"),
        ("kc-link", "Boot KCリンク (管理者)"),
        ("stage-kit", "kit staging"),
        ("esp-backup", "ESPバックアップ"),
        ("gg-config", "GG側OpenCore生成 (管理者)"),
        ("refind", "rEFInd入口配置 (管理者)"),
        ("build-assemble", "hao-assembleをpinからビルド"),
        ("assemble", "対象コンテナへ組立 (管理者)"),
        ("picker", "ピッカー絞り込み・ボリューム名 (管理者)"),
        ("assistant-app", "アシスタントApp同梱 (管理者)"),
    ]
    private var pipelineProgress: Double {
        let done = pipelineStages.filter {
            ["done", "skipped"].contains(stageStates[$0.0] ?? "")
        }.count
        return Double(done) / Double(pipelineStages.count)
    }

    private var isUSB: Bool { options.mode == "usb" }

    private var installConfirmMessage: String {
        let mode = options.configMode == "separate"
            ? "分離。OC-GoldenGate を追加し、Tahoe の EFI/OC は"
                + " EFI/OC-Tahoe へリネームして EFI/OC を rEFInd"
                + " シムにする（既定 macOS Tahoe、timeout 5。"
                + "元の BOOTx64.efi は BOOTx64-OpenCore.efi"
                + " へ退避、戻せる）"
            : "マージ。既存configへ統合"
        return "対象コンテナ: \(options.container)"
            + "（\(options.partitionName), \(options.sizeGiB) GiB）\n"
            + "標準動作: 各ピッカーには対応OSだけ表示、GG側OCは"
            + "Tahoe構成基礎、ESP空きは自動確保（掃除→優先順位で"
            + "絞り込み、除外は表示）、初回verbose "
            + (options.verboseBoot ? "ON" : "OFF")
            + "、アシスタントApp同梱 "
            + (options.bundleAssistantApp
               ? "ON（GG側Dataの/Applications）" : "OFF") + "\n"
            + "ESP: \(options.espDevice)（方式: \(mode)）\n"
            + "入力取得から組立まで全工程を実行します。"
            + "管理者パスワードは開始時に1回だけ求められます。\n"
            + "Tahoe は消えません。書き込みはコアの安全ゲートを"
            + "通った場合のみ行われます。"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("GoldenGate Patcher").font(.title2).bold()
            Text("Tahoe とは別パーティションへ Golden Gate をインストールします。Tahoe は消しません。")

            Picker("モード", selection: $options.mode) {
                Text("このMacへ別パーティション").tag("partition")
                Text("USBインストーラー作成").tag("usb")
            }
            .pickerStyle(.segmented)

            Form {
                HStack {
                    Text("パーティションサイズ: \(options.sizeGiB) GiB")
                    Slider(value: Binding(
                        get: { Double(options.sizeGiB) },
                        set: { options.sizeGiB = Int($0) }),
                        in: 60...200, step: 10)
                }
                Picker("config.plist方式", selection: $options.configMode) {
                    Text("分離 (推奨)").tag("separate")
                    Text("マージ").tag("merge")
                }
                Toggle("初回起動はverbose (-v)（起動確認後に外せます）",
                       isOn: $options.verboseBoot)
                Toggle("Golden Gate側にアシスタントAppを同梱"
                       + "（Dataの/Applications）",
                       isOn: $options.bundleAssistantApp)
                Picker("GPUパック", selection: $options.gpuFamily) {
                    ForEach(gpuFamilies, id: \.self) { family in
                        Text(family == "auto" ? "自動判定" : family)
                            .tag(family)
                    }
                }
                TextField("作業フォルダ (空=~/gg-build)", text: $options.work)
                HStack {
                    TextField("kit パス", text: $options.kit)
                    Button("選択…") { pickingKit = true }
                }
                if isUSB {
                    TextField("USBデバイス (例: disk4)",
                              text: $options.usbDevice)
                    HStack {
                        TextField("EFI フォルダ", text: $options.espDir)
                        Button("選択…") { pickingESPDir = true }
                    }
                    HStack {
                        TextField("BaseSystem.dmg",
                                  text: $options.basesystem)
                        Button("選択…") { pickingBaseSystem = true }
                    }
                } else {
                    TextField("パーティション名",
                              text: $options.partitionName)
                    TextField("対象コンテナ (例: disk5)",
                              text: $options.container)
                    TextField("ESPデバイス (例: disk0s1)",
                              text: $options.espDevice)
                    TextField("Tahoeのディスク (例: disk0)",
                              text: $options.wholeDisk)
                    TextField("Tahoeコンテナ (例: disk0s2)",
                              text: $options.tahoeContainer)
                    HStack {
                        Text("Tahoeコンテナ容量 GiB")
                        TextField("0=未測定", value: $options.tahoeContainerGiB,
                                  format: .number)
                    }
                    HStack {
                        Text("Tahoe空き容量 GiB")
                        TextField("0=未測定", value: $options.tahoeFreeGiB,
                                  format: .number)
                    }
                }
            }

            HStack {
                Button("前提チェック") { runCore(preflightArgs()) }
                Button("上流チェック") { runCore(["check-upstream"]) }
                Button("計画を表示") {
                    runCore([isUSB ? "usb" : "install",
                             "--options", optionsFile()])
                }
                Spacer()
                if isUSB {
                    Button("USBインストーラーを作成") { confirmUSB = true }
                        .disabled(options.usbDevice.isEmpty)
                } else {
                    Button("インストール") { confirmInstall = true }
                        .disabled(options.container.isEmpty)
                }
            }
            .disabled(running)

            Divider()
            Text("Tahoe構成の取り込み（Golden Gate起動後）")
                .font(.headline)
            Text("Tahoeで実働しているKext/ACPIを OC-GoldenGate へ"
                 + "コピーします。Tahoe側は変更しません。適用前にESPを"
                 + "バックアップし、空き不足時は自動掃除→優先順位で"
                 + "絞り込みます（削除・除外対象は計画に表示）。")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                TextField("EFIフォルダ", text: $importEfiDir)
                Button("Tahoe構成を読み込む") { loadInventory() }
            }
            .disabled(running)
            if let inv = inventory {
                Text("Wi-Fi推測: \(inv.wifiInferred)（\(inv.wifiReason)）")
                    .font(.caption)
                Picker("Wi-Fi kext", selection: $wifiChoice) {
                    ForEach(inv.wifiCandidates) { candidate in
                        Text(wifiLabel(candidate)).tag(candidate.bundle)
                    }
                }
                ScrollView {
                    VStack(alignment: .leading, spacing: 2) {
                        ForEach(inv.kexts.filter { !$0.wifi }) { kext in
                            Toggle(isOn: binding(for: kext.bundle,
                                                 in: $selectedKexts)) {
                                Text("\(kext.bundle) "
                                     + "\(mib(kext.sizeBytes))"
                                     + (kext.inGgTree ? " [GG側に既存]" : "")
                                     + (kext.present ? "" : " [実体なし]"))
                                    .font(.caption)
                            }
                        }
                        ForEach(inv.acpi) { acpi in
                            Toggle(isOn: binding(for: acpi.path,
                                                 in: $selectedAcpi)) {
                                Text("ACPI \(acpi.path) "
                                     + "\(mib(acpi.sizeBytes))"
                                     + (acpi.inGgTree ? " [GG側に既存]" : ""))
                                    .font(.caption)
                            }
                        }
                    }
                }
                .frame(maxHeight: 180)
                HStack {
                    Text("選択サイズ合計: \(mib(selectedBytes(inv)))"
                         + "（Wi-Fi含む、GG側既存は除く）")
                        .font(.caption)
                    Spacer()
                    Button("計画を表示") {
                        runCore(importArgs(execute: false))
                    }
                    Button("取り込みを適用") { confirmImport = true }
                }
                .disabled(running)
            }

            Divider()
            Text("ピッカー・ESP・GG側OC（標準動作）")
                .font(.headline)
            Text("各ピッカーには対応OSだけを表示します（他方OS・"
                 + "Recovery等の補助はスペースキーでも出ません）。"
                 + "GG側OCはTahoe構成を基礎にGG差分だけ上書きし、"
                 + "ESP空きは自動確保します（OpenCoreログ・古い"
                 + "configバックアップ掃除→優先順位 必須>GPU/入力>"
                 + "音声>Wi-Fi/Bluetooth>その他 で絞り込み、"
                 + "削除・除外対象は事前に表示。Tahoe起動に必要な"
                 + "ものは消しません）。verboseは上のトグルで切替"
                 + "できます（起動確認後にOFFにして再適用）。")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                Button("ピッカー/verbose計画") {
                    runCore(pickerArgs(execute: false))
                }
                Button("ピッカー/verboseを適用") {
                    confirmPicker = true
                }
                Button("ESP空きを自動確保（計画）") {
                    runCore(["esp-cleanup", "plan",
                             "--efi-dir", importEfiDir])
                }
                Button("ESP掃除を適用") { confirmCleanup = true }
            }
            .disabled(running)
            HStack {
                Button("GG側OC生成計画") {
                    runCore(separateArgs(execute: false))
                }
                Button("GG側OCを生成/更新") { confirmSeparate = true }
                Text("EFIフォルダは上の取り込み欄と共通です。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .disabled(running)

            if !stageStates.isEmpty {
                ProgressView(value: pipelineProgress)
                ForEach(pipelineStages, id: \.0) { stage in
                    HStack {
                        Text(stage.1)
                        Spacer()
                        Text(stageStates[stage.0] ?? "pending")
                            .foregroundStyle(.secondary)
                    }
                    .font(.caption)
                }
            }

            if !completion.isEmpty {
                Text(completion)
                    .font(.headline)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }

            ScrollView {
                Text(output).font(.system(.body, design: .monospaced))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .textSelection(.enabled)
            }
        }
        .padding()
        .frame(minWidth: 640, minHeight: 560)
        .fileImporter(isPresented: $pickingKit,
                      allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { options.kit = url.path }
        }
        .fileImporter(isPresented: $pickingESPDir,
                      allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { options.espDir = url.path }
        }
        .fileImporter(isPresented: $pickingBaseSystem,
                      allowedContentTypes: [.data]) { result in
            if case .success(let url) = result {
                options.basesystem = url.path
            }
        }
        .confirmationDialog(
            "Golden Gate をインストールしますか？",
            isPresented: $confirmInstall) {
            Button("インストール", role: .destructive) {
                // Full pipeline through the core: fetch -> build ->
                // KC link -> kit -> ESP backup -> assemble. The core
                // asks for the admin password once at the start
                // (macOS system dialog via --elevate); privileged
                // stages reuse it, ordinary stages run as the user.
                // Completed stages are skipped, so re-running after
                // a failure resumes where it stopped.
                stageStates = [:]
                runCore(["pipeline", "run",
                         "--options", optionsFile(),
                         "--execute", "--elevate",
                         "--confirm-container", options.container])
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text(installConfirmMessage)
        }
        .confirmationDialog(
            "USBインストーラーを作成しますか？",
            isPresented: $confirmUSB) {
            Button("作成", role: .destructive) {
                runCore(["usb", "--options", optionsFile(),
                         "--execute",
                         "--confirm-device", options.usbDevice])
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("対象デバイス: \(options.usbDevice)\n"
                 + "警告: このデバイスの内容は消去されます。"
                 + "デバイス指定は明示必須で、コアが再確認します。")
        }
        .confirmationDialog(
            "Tahoe構成を OC-GoldenGate へ取り込みますか？",
            isPresented: $confirmImport) {
            Button("取り込みを適用", role: .destructive) {
                // Same authorization model as install: the core is
                // the only write path; ESP backup precedes any copy
                // and Tahoe's OC/ is never written.
                runCore(importArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("Wi-Fi kext: \(wifiChoice)\n"
                 + "選択したKext/ACPIをコピーし、GG側configへ"
                 + "エントリを追加します。適用前にESP全体を"
                 + "~/gg-build/backup/ へバックアップします。"
                 + "空き不足時は自動掃除→優先順位で絞り込みます。")
        }
        .confirmationDialog(
            "ピッカー絞り込み/verboseを適用しますか？",
            isPresented: $confirmPicker) {
            Button("適用", role: .destructive) {
                runCore(pickerArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("TahoeピッカーにはTahoeのみ、Golden Gateピッカー"
                 + "にはGolden Gateのみ表示します。verbose (-v) は"
                 + (options.verboseBoot ? "ON" : "OFF")
                 + "。適用前にESP全体をバックアップします。"
                 + "Preboot/Recovery側の絞り込みはインストール時の"
                 + "picker段階で適用されます。")
        }
        .confirmationDialog(
            "ESP掃除を適用しますか？",
            isPresented: $confirmCleanup) {
            Button("掃除を適用", role: .destructive) {
                runCore(["esp-cleanup", "apply",
                         "--efi-dir", importEfiDir,
                         "--execute", "--confirm"])
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("OpenCoreログ・古いconfigバックアップ（最新は保持）"
                 + "・GG側の未参照ファイル等を削除します。削除対象は"
                 + "計画表示で事前に確認できます。Tahoe起動に必要な"
                 + "ものは消しません。")
        }
        .confirmationDialog(
            "GG側OCを生成/更新しますか？",
            isPresented: $confirmSeparate) {
            Button("生成/更新", role: .destructive) {
                runCore(separateArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("Tahoe構成を基礎にGG必須差分だけ上書きします。"
                 + "ESP空きは自動確保し、優先順位で除外したものは"
                 + "表示されます。適用前にESP全体をバックアップします。")
        }
    }

    private func pickerArgs(execute: Bool) -> [String] {
        var args = ["picker", execute ? "apply" : "plan",
                    "--efi-dir", importEfiDir,
                    options.verboseBoot ? "--verbose-boot"
                                        : "--no-verbose-boot"]
        if execute {
            let stamp = ISO8601DateFormatter().string(from: Date())
                .replacingOccurrences(of: ":", with: "")
            args += ["--execute", "--confirm",
                     "--backup", NSHomeDirectory()
                        + "/gg-build/backup/esp-before-picker-"
                        + stamp + ".tar"]
        }
        return args
    }

    private func separateArgs(execute: Bool) -> [String] {
        var args = ["separate-config", execute ? "apply" : "plan",
                    "--efi-dir", importEfiDir,
                    "--gpu-family",
                    options.gpuFamily == "auto"
                        ? "generic-software" : options.gpuFamily,
                    options.verboseBoot ? "--verbose-boot"
                                        : "--no-verbose-boot"]
        if execute {
            let stamp = ISO8601DateFormatter().string(from: Date())
                .replacingOccurrences(of: ":", with: "")
            args += ["--execute", "--confirm",
                     "--backup", NSHomeDirectory()
                        + "/gg-build/backup/esp-before-separate-"
                        + stamp + ".tar"]
        }
        return args
    }

    private func wifiLabel(_ candidate: WifiCandidate) -> String {
        var label = candidate.label
        if !candidate.presentInTahoe && candidate.bundle != "none" {
            label += "（Tahoeに無し・要入手）"
        }
        label += " — " + candidate.note
        if !candidate.companion.isEmpty {
            label += " / " + candidate.companion
        }
        return label
    }

    private func mib(_ bytes: Int) -> String {
        String(format: "%.1fMiB", Double(bytes) / 1048576.0)
    }

    private func binding(for key: String,
                         in set: Binding<Set<String>>) -> Binding<Bool> {
        Binding(get: { set.wrappedValue.contains(key) },
                set: { on in
                    if on { set.wrappedValue.insert(key) }
                    else { set.wrappedValue.remove(key) }
                })
    }

    private func selectedBytes(_ inv: TahoeInventory) -> Int {
        var total = inv.kexts
            .filter { selectedKexts.contains($0.bundle) && !$0.inGgTree }
            .reduce(0) { $0 + $1.sizeBytes }
        total += inv.acpi
            .filter { selectedAcpi.contains($0.path) && !$0.inGgTree }
            .reduce(0) { $0 + $1.sizeBytes }
        if let wifi = inv.wifiCandidates.first(
            where: { $0.bundle == wifiChoice }) {
            total += wifi.sizeBytes
        }
        return total
    }

    private func importArgs(execute: Bool) -> [String] {
        var args = ["import-tahoe", execute ? "apply" : "plan",
                    "--efi-dir", importEfiDir,
                    "--wifi", wifiChoice,
                    "--select-kext",
                    selectedKexts.sorted().joined(separator: ","),
                    "--select-acpi",
                    selectedAcpi.sorted().joined(separator: ",")]
        if execute {
            let stamp = ISO8601DateFormatter().string(from: Date())
                .replacingOccurrences(of: ":", with: "")
            args += ["--execute", "--confirm",
                     "--backup", NSHomeDirectory()
                        + "/gg-build/backup/esp-before-import-"
                        + stamp + ".tar"]
        }
        return args
    }

    /// Load the Tahoe inventory through the core (read-only) and
    /// pre-select what Tahoe has enabled.
    private func loadInventory() {
        runCoreCapture(["import-tahoe", "list", "--json",
                        "--efi-dir", importEfiDir]) { text in
            guard let data = text.data(using: .utf8),
                  let inv = try? JSONDecoder().decode(
                      TahoeInventory.self, from: data) else {
                output = "Tahoe構成を読み込めませんでした:\n" + text
                return
            }
            inventory = inv
            selectedKexts = Set(inv.kexts
                .filter { $0.enabled && !$0.wifi }
                .map(\.bundle))
            selectedAcpi = Set(inv.acpi.filter(\.enabled).map(\.path))
            wifiChoice = inv.wifiInferred
            output = "Tahoe構成を読み込みました。Wi-Fi推測: "
                + "\(inv.wifiInferred)（\(inv.wifiReason)）"
        }
    }

    /// Append streamed core output; parse `STAGE <name> <status>`
    /// progress lines into the stage list / progress bar.
    private func ingest(_ chunk: String) {
        output = output.hasPrefix("前提チェック") ? chunk : output + chunk
        for line in chunk.split(separator: "\n") {
            let parts = line.split(separator: " ")
            if parts.count >= 3, parts[0] == "STAGE" {
                stageStates[String(parts[1])] = String(parts[2])
            }
            if line.hasPrefix("OK: Golden Gate assembled into") {
                completion = String(line)
                    + (options.configMode == "separate"
                        ? "\n再起動して、rEFIndメニューで"
                            + "「Golden Gate」を選択してください"
                            + "（既定は「macOS Tahoe」、各ピッカーには"
                            + "対応OSのみ表示、初回verbose）。"
                            + "Golden Gate起動後はLaunchpad / "
                            + "「アプリケーション」の"
                            + "GoldenGatePatcherでパッチ作業ができます。"
                        : "\n再起動して、OpenCoreピッカーで"
                            + "「Golden Gate」を選択してください。")
            }
        }
    }

    private func preflightArgs() -> [String] {
        var args = ["preflight", "--config-mode", options.configMode]
        if !options.espDevice.isEmpty {
            args += ["--esp-device", options.espDevice]
        }
        return args
    }

    /// Write the current options as JSON for the core; returns the path.
    private func optionsFile() -> String {
        var opts = options
        // Bundle this very app into Golden Gate Data /Applications.
        if opts.bundleAssistantApp {
            opts.assistantApp = Bundle.main.bundlePath
        }
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("ggpatcher-options.json")
        if let data = try? JSONEncoder().encode(opts) {
            try? data.write(to: url)
        }
        return url.path
    }

    /// Run the core and hand its whole stdout to a handler (JSON
    /// inventory load); output is not streamed into the log view.
    private func runCoreCapture(_ arguments: [String],
                                handler: @escaping (String) -> Void) {
        running = true
        DispatchQueue.global(qos: .userInitiated).async {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            process.arguments = ["python3", "-m", "ggpatcher"] + arguments
            if let resources = Bundle.main.resourceURL,
               FileManager.default.fileExists(
                   atPath: resources.appendingPathComponent(
                       "ggpatcher/__main__.py").path) {
                var env = ProcessInfo.processInfo.environment
                env["PYTHONPATH"] = resources.path
                process.environment = env
                process.currentDirectoryURL = resources
            }
            let pipe = Pipe()
            process.standardOutput = pipe
            process.standardError = pipe
            var text = ""
            do {
                try process.run()
                let data = pipe.fileHandleForReading
                    .readDataToEndOfFile()
                process.waitUntilExit()
                text = String(data: data, encoding: .utf8) ?? ""
            } catch {
                text = "実行できませんでした: \(error)"
            }
            DispatchQueue.main.async {
                running = false
                handler(text)
            }
        }
    }

    private func runCore(_ arguments: [String],
                         then next: (() -> Void)? = nil) {
        running = true
        DispatchQueue.global(qos: .userInitiated).async {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            process.arguments = ["python3", "-m", "ggpatcher"] + arguments
            // Prefer the core bundled in the .app (Contents/Resources);
            // fall back to whatever PYTHONPATH the environment has
            // (repo checkout during development).
            if let resources = Bundle.main.resourceURL,
               FileManager.default.fileExists(
                   atPath: resources.appendingPathComponent(
                       "ggpatcher/__main__.py").path) {
                var env = ProcessInfo.processInfo.environment
                env["PYTHONPATH"] = resources.path
                process.environment = env
                process.currentDirectoryURL = resources
            }
            let pipe = Pipe()
            process.standardOutput = pipe
            process.standardError = pipe
            var text = ""
            var status: Int32 = -1
            // Stream output so stage progress and logs appear live
            // during the multi-hour pipeline.
            let handle = pipe.fileHandleForReading
            let semaphore = DispatchSemaphore(value: 0)
            handle.readabilityHandler = { fileHandle in
                let data = fileHandle.availableData
                if data.isEmpty {
                    handle.readabilityHandler = nil
                    semaphore.signal()
                    return
                }
                let chunk = String(data: data, encoding: .utf8) ?? ""
                text += chunk
                DispatchQueue.main.async { ingest(chunk) }
            }
            do {
                try process.run()
                process.waitUntilExit()
                semaphore.wait()
                status = process.terminationStatus
            } catch {
                text = "実行できませんでした: \(error)"
            }
            DispatchQueue.main.async {
                let entry = "$ ggpatcher "
                    + arguments.joined(separator: " ")
                    + "\n[rc=\(status)]\n"
                if text.isEmpty || output.hasPrefix("前提チェック") {
                    output = entry + text
                } else {
                    output += entry
                }
                running = false
                if status == 0 { next?() }
            }
        }
    }
}
