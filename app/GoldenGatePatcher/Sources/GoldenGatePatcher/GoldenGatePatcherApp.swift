import SwiftUI
import UniformTypeIdentifiers

/// GoldenGate Patcher: installs macOS 27 (Golden Gate) into a
/// separate partition beside Tahoe on an Intel PC, or builds a
/// USB installer.
///
/// Wizard UI (user decision 2026-12-30): ようこそ -> 自動検出 ->
/// 設定 -> 確認 -> 進行状況. Partitions, ESP, kit and work folder
/// are auto-detected by the core (`ggpatcher autodetect`, the
/// same detection the CLI uses); nothing needs hand-typed disk
/// numbers, and anything ambiguous stays unselected with the
/// reason shown. Manual override lives under 詳細設定.
///
/// Design follows the macOS 27 (Liquid Glass) HIG: glass cards
/// and prominent glass buttons where available (macOS 26+),
/// material fallback on older systems so the app still runs on
/// Tahoe, the system it installs from.
///
/// The app is only a front end. All checks, planning and the
/// fail-closed write gate live in the ggpatcher Python core; the
/// GUI has no write path of its own, and core output (including
/// refusals) is shown verbatim in the log.
@main
struct GoldenGatePatcherApp: App {
    var body: some Scene {
        WindowGroup("GoldenGate Patcher") {
            ContentView()
        }
    }
}

/// Mirror of ggpatcher.options.Options; keys match the core JSON.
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
    var verboseBoot: Bool = true
    var bundleAssistantApp: Bool = true
    var assistantApp: String = ""
    var freshBuild: Bool = true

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
        case freshBuild = "fresh_build"
    }
}

/// `ggpatcher autodetect --json` result.
struct Detection: Decodable {
    struct Values: Decodable {
        var container: String?
        var espDevice: String?
        var kit: String?
        var work: String?
        var wholeDisk: String?
        var tahoeContainer: String?
        var tahoeContainerGiB: Int?
        var tahoeFreeGiB: Int?
        var efiDir: String?
        var ggDataDir: String?
        var ggSystemDir: String?
        var ggDevice: String?
        var runningContainer: String?
        var ggSizeGB: Double?
        var usbCandidates: [String]?
        var basesystem: String?
        struct Candidate: Decodable, Identifiable {
            var container: String
            var store: String
            var wholeDisk: String
            var sizeGB: Double
            var volumes: [String]
            var id: String { container }
            enum CodingKeys: String, CodingKey {
                case container, store, volumes
                case wholeDisk = "whole_disk"
                case sizeGB = "size_gb"
            }
        }
        var ggCandidates: [Candidate]?

        enum CodingKeys: String, CodingKey {
            case container
            case espDevice = "esp_device"
            case kit, work
            case wholeDisk = "whole_disk"
            case tahoeContainer = "tahoe_container"
            case tahoeContainerGiB = "tahoe_container_gib"
            case tahoeFreeGiB = "tahoe_free_gib"
            case efiDir = "efi_dir"
            case ggDataDir = "gg_data_dir"
            case ggSystemDir = "gg_system_dir"
            case ggDevice = "gg_device"
            case runningContainer = "running_container"
            case ggSizeGB = "gg_size_gb"
            case usbCandidates = "usb_candidates"
            case basesystem
            case ggCandidates = "gg_candidates"
        }
    }
    var values: Values
    var problems: [String]
    var notes: [String]
    var ok: Bool
}

let gpuFamilies = ["auto", "intel-ivb", "intel-skl", "intel-kbl",
                   "intel-cfl", "amd-polaris", "amd-vega",
                   "amd-navi", "generic-software"]

// MARK: - Liquid Glass styling (macOS 27 HIG, material fallback)

struct GlassCard: ViewModifier {
    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content
                .padding(18)
                .glassEffect(.regular,
                             in: RoundedRectangle(cornerRadius: 20))
        } else {
            content
                .padding(18)
                .background(.ultraThinMaterial,
                            in: RoundedRectangle(cornerRadius: 20))
                .overlay(RoundedRectangle(cornerRadius: 20)
                    .strokeBorder(.separator, lineWidth: 1))
        }
    }
}

struct PrimaryButton: ViewModifier {
    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content.buttonStyle(.glassProminent)
                .controlSize(.large)
        } else {
            content.buttonStyle(.borderedProminent)
                .controlSize(.large)
        }
    }
}

struct SecondaryButton: ViewModifier {
    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content.buttonStyle(.glass).controlSize(.large)
        } else {
            content.buttonStyle(.bordered).controlSize(.large)
        }
    }
}

extension View {
    func glassCard() -> some View { modifier(GlassCard()) }
    func primaryButton() -> some View { modifier(PrimaryButton()) }
    func secondaryButton() -> some View {
        modifier(SecondaryButton())
    }
}

/// One detected-value row: label, value, ok/warning icon.
struct DetectRow: View {
    let label: String
    let value: String
    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: value.isEmpty
                  ? "exclamationmark.triangle.fill"
                  : "checkmark.circle.fill")
                .foregroundStyle(value.isEmpty ? .orange : .green)
            Text(label).frame(width: 170, alignment: .leading)
            Text(value.isEmpty ? "未選択" : value)
                .foregroundStyle(value.isEmpty
                                 ? .secondary : .primary)
                .textSelection(.enabled)
            Spacer()
        }
    }
}

struct ContentView: View {
    @State private var options = InstallOptions()
    @State private var step = 0
    @State private var output = ""
    @State private var running = false
    @State private var detecting = false
    @State private var detection: Detection?
    @State private var confirmInstall = false
    @State private var confirmUSB = false
    @State private var confirmRecreate = false
    @State private var showMaintenance = false
    @State private var stageStates: [String: String] = [:]
    @State private var completion = ""
    @State private var recreateSizeGiB = 86

    private let stepTitles = ["ようこそ", "自動検出", "設定",
                              "確認", "進行状況"]
    private let pipelineStages = [
        ("preflight", "前提チェック"),
        ("fetch-inputs", "入力取得 (SHA256検証)"),
        ("place-inputs", "入力配置"),
        ("prereq-ours", "前提生成"),
        ("made-on-mac", "made-on-mac生成"),
        ("payload", "payload生成"),
        ("ours", "ours生成"),
        ("kc-link", "Boot KCリンク (管理者)"),
        ("kernel-repairs", "kernel-repairs生成"),
        ("stage-kit", "kit staging"),
        ("esp-backup", "ESPバックアップ"),
        ("gg-config", "GG側OpenCore生成 (管理者)"),
        ("refind", "rEFInd入口配置 (管理者)"),
        ("build-assemble", "hao-assembleをpinからビルド"),
        ("assemble", "対象コンテナへ組立 (管理者)"),
        ("picker", "ピッカー絞り込み・ボリューム名 (管理者)"),
        ("boot-profile", "起動プロファイル (管理者)"),
        ("assistant-app", "アシスタントApp同梱 (管理者)"),
    ]
    private var displayStages: [(String, String)] {
        stageStates["recreate"] == nil
            ? pipelineStages
            : [("recreate", "GGコンテナ削除・再作成 (管理者)")]
                + pipelineStages
    }
    private var pipelineProgress: Double {
        let done = displayStages.filter {
            ["done", "skipped"].contains(stageStates[$0.0] ?? "")
        }.count
        return Double(done) / Double(displayStages.count)
    }
    private var isUSB: Bool { options.mode == "usb" }
    /// Step 2 (検出) may proceed when the write targets are known.
    private var targetsReady: Bool {
        isUSB ? !options.usbDevice.isEmpty
              : !options.container.isEmpty
                && !options.espDevice.isEmpty
    }

    var body: some View {
        VStack(spacing: 16) {
            header
            stepIndicator
            ScrollView {
                stepContent
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            navigationBar
        }
        .padding(20)
        .frame(minWidth: 720, minHeight: 620)
        .onAppear { detect(force: false) }
        .sheet(isPresented: $showMaintenance) {
            MaintenanceView(options: $options, output: $output,
                            running: $running)
        }
        .confirmationDialog(
            "Golden Gate をインストールしますか？",
            isPresented: $confirmInstall) {
            Button("インストール", role: .destructive) {
                stageStates = [:]
                step = 4
                runCore(["pipeline", "run",
                         "--options", optionsFile(),
                         "--execute", "--elevate",
                         "--confirm-container", options.container])
            }
            Button("キャンセル", role: .cancel) {}
        } message: { Text(installConfirmMessage) }
        .confirmationDialog(
            "Golden Gateを再生成しますか？",
            isPresented: $confirmRecreate) {
            Button("削除して再生成", role: .destructive) {
                stageStates = [:]
                step = 4
                runCore(recreateArgs(execute: true))
            }
            Button("キャンセル", role: .cancel) {}
        } message: { Text(recreateConfirmMessage) }
        .confirmationDialog(
            "USBインストーラーを作成しますか？",
            isPresented: $confirmUSB) {
            Button("作成", role: .destructive) {
                step = 4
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
    }

    private var header: some View {
        HStack(spacing: 14) {
            Image(systemName: "sparkles")
                .font(.system(size: 34))
                .foregroundStyle(.tint)
            VStack(alignment: .leading, spacing: 2) {
                Text("GoldenGate Patcher")
                    .font(.title).bold()
                Text("Tahoeとは別パーティションへ macOS 27 "
                     + "(Golden Gate) をインストールします。"
                     + "Tahoeは消しません。")
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Button {
                showMaintenance = true
            } label: {
                Label("メンテナンス", systemImage: "wrench.and.screwdriver")
            }
            .secondaryButton()
            .disabled(running)
        }
    }

    private var stepIndicator: some View {
        HStack(spacing: 6) {
            ForEach(stepTitles.indices, id: \.self) { index in
                HStack(spacing: 6) {
                    Image(systemName: index < step
                          ? "checkmark.circle.fill"
                          : "\(index + 1).circle\(index == step ? ".fill" : "")")
                        .foregroundStyle(index <= step
                                         ? Color.accentColor
                                         : .secondary)
                    Text(stepTitles[index])
                        .fontWeight(index == step ? .bold : .regular)
                        .foregroundStyle(index == step
                                         ? .primary : .secondary)
                }
                if index < stepTitles.count - 1 {
                    Rectangle().fill(.separator)
                        .frame(height: 1).frame(maxWidth: 36)
                }
            }
            Spacer()
        }
        .font(.callout)
    }

    @ViewBuilder
    private var stepContent: some View {
        switch step {
        case 0: welcomeStep
        case 1: detectStep
        case 2: settingsStep
        case 3: confirmStep
        default: progressStep
        }
    }

    private var welcomeStep: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 10) {
                Label("インストール方法を選んでください",
                      systemImage: "internaldrive")
                    .font(.headline)
                Picker("モード", selection: $options.mode) {
                    Text("このMacへ別パーティション")
                        .tag("partition")
                    Text("USBインストーラー作成").tag("usb")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                Text(isUSB
                     ? "USBメモリにインストーラーを作ります。"
                       + "対象デバイスは消去されるため、明示選択が"
                       + "必要です (自動選択しません)。"
                     : "Golden Gate専用パーティションへ"
                       + "インストールし、起動時にTahoeと"
                       + "Golden Gateを選べるようにします。"
                       + "パーティションやESPは次の画面で"
                       + "自動検出します。手入力は不要です。")
                    .foregroundStyle(.secondary)
            }
            .glassCard()
            VStack(alignment: .leading, spacing: 8) {
                Label("標準動作", systemImage: "checkmark.shield")
                    .font(.headline)
                Text("・各ピッカーには対応OSだけ表示\n"
                     + "・Golden Gate側OpenCoreはTahoe構成が基礎\n"
                     + "・ESP空き容量は自動確保\n"
                     + "・初回起動はverbose (-v)、確認後に外せます\n"
                     + "・アシスタントAppをGolden Gate側へ同梱\n"
                     + "・管理者パスワードは開始時に1回だけ")
                    .foregroundStyle(.secondary)
            }
            .glassCard()
        }
    }

    private var detectStep: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Label("自動検出結果",
                          systemImage: "magnifyingglass")
                        .font(.headline)
                    Spacer()
                    if detecting { ProgressView().controlSize(.small) }
                    Button("再検出") { detect(force: true) }
                        .disabled(detecting || running)
                }
                Text("読み取りのみで、何も書き込んでいません。"
                     + "曖昧なものは推測せず未選択にします。")
                    .font(.callout).foregroundStyle(.secondary)
                if isUSB {
                    // Explicit selection from detected external
                    // disks; paths are never typed by hand.
                    Picker("USBデバイス (消去されます)",
                           selection: $options.usbDevice) {
                        Text("選択してください").tag("")
                        ForEach(detection?.values.usbCandidates
                                ?? [], id: \.self) { device in
                            Text(device).tag(device)
                        }
                    }
                    if (detection?.values.usbCandidates ?? [])
                        .isEmpty {
                        Label("外部USBディスクが見つかりません。"
                              + "接続して再検出してください。",
                              systemImage: "externaldrive.badge.xmark")
                            .foregroundStyle(.orange)
                    }
                    DetectRow(label: "EFIフォルダ (自動)",
                              value: options.espDir)
                    DetectRow(label: "BaseSystem.dmg (自動取得)",
                              value: options.basesystem)
                } else {
                    // The one meaningful choice: which disk to
                    // install into. Capacity is chosen next step;
                    // everything else is automatic.
                    if let candidates = detection?.values
                        .ggCandidates, candidates.count > 1 {
                        Picker("インストール先ディスク",
                               selection: $options.container) {
                            Text("選択してください").tag("")
                            ForEach(candidates) { candidate in
                                Text("\(candidate.wholeDisk) "
                                     + "(\(candidate.container), "
                                     + "\(Int(candidate.sizeGB))GB)")
                                    .tag(candidate.container)
                            }
                        }
                        .onChange(of: options.container) { _ in
                            detect(force: true)
                        }
                    }
                    DetectRow(
                        label: "対象コンテナ (Golden Gate)",
                        value: options.container)
                    DetectRow(label: "ESPデバイス",
                              value: options.espDevice)
                    DetectRow(label: "kitパス", value: options.kit)
                    DetectRow(label: "作業フォルダ",
                              value: options.work)
                    DetectRow(
                        label: "起動中Tahoe (対象にしない)",
                        value: detection?.values.runningContainer
                            ?? "")
                }
                if let detection {
                    ForEach(detection.notes, id: \.self) { note in
                        Label(note, systemImage: "info.circle")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                    }
                    ForEach(detection.problems, id: \.self) { p in
                        Label(p, systemImage:
                                "exclamationmark.triangle")
                            .font(.callout).foregroundStyle(.orange)
                    }
                }
            }
            .glassCard()
            HStack {
                Button("前提チェック") { runCore(preflightArgs()) }
                Button("上流チェック") {
                    runCore(["check-upstream"])
                }
                Spacer()
            }
            .disabled(running)
            if !targetsReady {
                Label("対象が未選択のため次へ進めません。"
                      + "接続・状態を確認して再検出してください。",
                      systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.orange)
            }
            detailSettings
        }
    }

    private var detailSettings: some View {
        // No hand-typed paths or disk numbers anywhere: values
        // come from auto-detection, folders from the picker.
        DisclosureGroup("詳細 (自動検出値の確認)") {
            VStack(alignment: .leading, spacing: 10) {
                DetectRow(label: "kit (自動取得・ビルド)",
                          value: options.kit)
                DetectRow(label: "作業フォルダ (自動)",
                          value: options.work)
                if !isUSB {
                    DetectRow(label: "パーティション名",
                              value: options.partitionName)
                    DetectRow(label: "対象コンテナ",
                              value: options.container)
                    DetectRow(label: "ESPデバイス",
                              value: options.espDevice)
                    DetectRow(label: "Tahoeのディスク",
                              value: options.wholeDisk)
                    DetectRow(label: "Tahoeコンテナ",
                              value: options.tahoeContainer)
                    DetectRow(
                        label: "Tahoeコンテナ容量",
                        value: options.tahoeContainerGiB > 0
                            ? "\(options.tahoeContainerGiB) GiB" : "")
                    DetectRow(
                        label: "Tahoe空き容量",
                        value: options.tahoeFreeGiB > 0
                            ? "\(options.tahoeFreeGiB) GiB" : "")
                }
            }
            .padding(.top, 8)
        }
        .glassCard()
    }

    private var settingsStep: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 14) {
                Label("インストール設定", systemImage: "slider.horizontal.3")
                    .font(.headline)
                HStack {
                    Text("パーティションサイズ")
                    Spacer()
                    Text("\(options.sizeGiB) GiB").bold()
                }
                Slider(value: Binding(
                    get: { Double(options.sizeGiB) },
                    set: { options.sizeGiB = Int($0) }),
                    in: 60...200, step: 10)
                Text("config方式 (分離)・GPU判定・初回verbose・"
                     + "アシスタントApp同梱・kit取得/ビルドは"
                     + "すべて自動 (標準動作) です。選ぶのは"
                     + "インストール先ディスクと容量だけです。")
                    .font(.callout).foregroundStyle(.secondary)
            }
            .glassCard()
            if !isUSB {
                VStack(alignment: .leading, spacing: 12) {
                    Label("既存のGolden Gateを作り直す場合",
                          systemImage: "arrow.triangle.2.circlepath")
                        .font(.headline)
                    Text("Golden Gateコンテナを削除し、指定サイズで"
                         + "再作成して再組立します。"
                         + "Tahoeは消えません。")
                    Toggle("全部消して一からビルド "
                           + "(kit/作業成果物を削除)",
                           isOn: $options.freshBuild)
                        .font(.callout).foregroundStyle(.secondary)
                    HStack {
                        Text("再作成サイズ")
                        Spacer()
                        Text("\(recreateSizeGiB) GB").bold()
                    }
                    Slider(value: Binding(
                        get: { Double(recreateSizeGiB) },
                        set: { recreateSizeGiB = Int($0) }),
                        in: 60...200, step: 1)
                    HStack {
                        Button("再生成計画") {
                            runCore(recreateArgs(execute: false))
                        }
                        Button("Golden Gateを再生成") {
                            confirmRecreate = true
                        }
                        .disabled(options.container.isEmpty)
                    }
                    .disabled(running)
                }
                .glassCard()
            }
            logCard
        }
    }

    private var confirmStep: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 12) {
                Label("この内容で実行します",
                      systemImage: "list.clipboard")
                    .font(.headline)
                if isUSB {
                    DetectRow(label: "USBデバイス",
                              value: options.usbDevice)
                    DetectRow(label: "EFIフォルダ",
                              value: options.espDir)
                    DetectRow(label: "BaseSystem.dmg",
                              value: options.basesystem)
                    Label("警告: USBデバイスの内容は消去されます。",
                          systemImage: "exclamationmark.triangle")
                        .foregroundStyle(.orange)
                } else {
                    DetectRow(label: "対象コンテナ",
                              value: options.container)
                    DetectRow(label: "ESPデバイス",
                              value: options.espDevice)
                    DetectRow(label: "サイズ",
                              value: "\(options.sizeGiB) GiB")
                    DetectRow(label: "config.plist方式",
                              value: options.configMode == "separate"
                                  ? "分離 (推奨)" : "マージ")
                    DetectRow(label: "初回verbose",
                              value: options.verboseBoot
                                  ? "ON" : "OFF")
                    DetectRow(label: "アシスタントApp同梱",
                              value: options.bundleAssistantApp
                                  ? "ON" : "OFF")
                }
                Text("管理者パスワードは開始時に1回だけ"
                     + "求められます。書き込みはコアの安全ゲートを"
                     + "通った場合のみ行われ、対象は実行直前に"
                     + "再特定されます。")
                    .font(.callout).foregroundStyle(.secondary)
                HStack {
                    Button("計画を表示") {
                        runCore([isUSB ? "usb" : "install",
                                 "--options", optionsFile()])
                    }
                    .secondaryButton()
                    Spacer()
                    if isUSB {
                        Button("USBインストーラーを作成") {
                            confirmUSB = true
                        }
                        .primaryButton()
                        .disabled(options.usbDevice.isEmpty)
                    } else {
                        Button("インストール開始") {
                            confirmInstall = true
                        }
                        .primaryButton()
                        .disabled(!targetsReady)
                    }
                }
                .disabled(running)
            }
            .glassCard()
            logCard
        }
    }

    private var progressStep: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 12) {
                Label(running ? "実行中" : "進行状況",
                      systemImage: running
                          ? "hourglass" : "checkmark.circle")
                    .font(.headline)
                if !stageStates.isEmpty {
                    ProgressView(value: pipelineProgress)
                    ForEach(displayStages, id: \.0) { stage in
                        HStack {
                            Image(systemName: stageIcon(stage.0))
                                .foregroundStyle(
                                    stageColor(stage.0))
                            Text(stage.1)
                            Spacer()
                            Text(stageStates[stage.0] ?? "pending")
                                .foregroundStyle(.secondary)
                        }
                        .font(.callout)
                    }
                }
                if !completion.isEmpty {
                    Text(completion).font(.headline)
                }
            }
            .glassCard()
            logCard
        }
    }

    private func stageIcon(_ name: String) -> String {
        switch stageStates[name] {
        case "done", "skipped": return "checkmark.circle.fill"
        case "running": return "hourglass.circle.fill"
        case "failed": return "xmark.circle.fill"
        default: return "circle"
        }
    }
    private func stageColor(_ name: String) -> Color {
        switch stageStates[name] {
        case "done", "skipped": return .green
        case "running": return .accentColor
        case "failed": return .red
        default: return .secondary
        }
    }

    private var logCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("ログ", systemImage: "terminal")
                .font(.headline)
            ScrollView {
                Text(output.isEmpty ? "（まだ出力はありません）"
                                     : output)
                    .font(.system(.callout, design: .monospaced))
                    .frame(maxWidth: .infinity,
                           alignment: .leading)
                    .textSelection(.enabled)
            }
            .frame(minHeight: 160, maxHeight: 260)
        }
        .glassCard()
    }

    private var navigationBar: some View {
        HStack {
            Button("戻る") { step = max(0, step - 1) }
                .secondaryButton()
                .disabled(step == 0 || running)
            Spacer()
            if step < 3 {
                Button("次へ") {
                    step += 1
                    if step == 1 { detect(force: false) }
                }
                .primaryButton()
                .disabled(running
                          || (step == 1 && !targetsReady))
            }
        }
    }

    private var installConfirmMessage: String {
        let mode = options.configMode == "separate"
            ? "分離。OC-GoldenGateを追加し、TahoeのEFI/OCは"
                + "EFI/OC-TahoeへリネームしてEFI/OCをrEFInd"
                + "シムにする（既定macOS Tahoe、timeout 5。"
                + "元のBOOTx64.efiは退避し、戻せる）"
            : "マージ。既存configへ統合"
        return "対象コンテナ: \(options.container)"
            + "（\(options.partitionName), "
            + "\(options.sizeGiB) GiB）\n"
            + "ESP: \(options.espDevice)（方式: \(mode)）\n"
            + "入力取得から組立まで全工程を実行します。"
            + "管理者パスワードは開始時に1回だけ求められます。\n"
            + "Tahoeは消えません。"
    }

    private var recreateConfirmMessage: String {
        "警告: Golden Gateコンテナ \(options.container) "
            + "を削除します。Golden Gate側のデータは消えます。\n"
            + "「\(options.partitionName)」\(recreateSizeGiB)GB"
            + "として再作成し、既存kitで再組立します。\n"
            + "対象は実行直前に再特定され、一致しなければ"
            + "停止します。Tahoeは消えません。"
            + "管理者パスワードは開始時に1回だけ求められます。"
    }

    private func recreateArgs(execute: Bool) -> [String] {
        var args = ["recreate", execute ? "run" : "plan",
                    "--options", optionsFile(sizeGiB: recreateSizeGiB)]
        if execute {
            args += ["--execute", "--elevate",
                     "--confirm-container", options.container]
        }
        return args
    }

    private func preflightArgs() -> [String] {
        var args = ["preflight", "--config-mode", options.configMode]
        if !options.espDevice.isEmpty {
            args += ["--esp-device", options.espDevice]
        }
        return args
    }

    private func optionsFile(sizeGiB: Int? = nil) -> String {
        var opts = options
        if let sizeGiB { opts.sizeGiB = sizeGiB }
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

    /// Auto-detect partitions/ESP/kit via the core and fill the
    /// fields. Explicit manual values are kept unless FORCE.
    private func detect(force: Bool) {
        guard !detecting else { return }
        detecting = true
        runCoreCapture(["autodetect", "--json",
                        "--container", options.container,
                        "--work", options.work,
                        "--partition-name", options.partitionName,
                        "--size-gib", String(recreateSizeGiB)]) { text in
            detecting = false
            guard let data = text.data(using: .utf8),
                  let found = try? JSONDecoder().decode(
                      Detection.self, from: data) else {
                output = "自動検出に失敗しました。\n" + text
                return
            }
            detection = found
            let v = found.values
            func fill(_ keyPath: WritableKeyPath<InstallOptions, String>,
                      _ value: String?) {
                guard let value, !value.isEmpty else { return }
                if force || options[keyPath: keyPath].isEmpty {
                    options[keyPath: keyPath] = value
                }
            }
            fill(\.container, v.container)
            fill(\.espDevice, v.espDevice)
            fill(\.kit, v.kit)
            fill(\.work, v.work)
            fill(\.tahoeContainer, v.tahoeContainer)
            fill(\.espDir, v.efiDir)
            fill(\.basesystem, v.basesystem)
            if let whole = v.wholeDisk,
               force || options.wholeDisk == "disk0" {
                options.wholeDisk = whole
            }
            if let gib = v.tahoeContainerGiB,
               force || options.tahoeContainerGiB == 0 {
                options.tahoeContainerGiB = gib
            }
            if let gib = v.tahoeFreeGiB,
               force || options.tahoeFreeGiB == 0 {
                options.tahoeFreeGiB = gib
            }
            if let size = v.ggSizeGB, size > 0, !force {
                recreateSizeGiB = Int(size.rounded())
            }
            MaintenanceDefaults.shared.apply(found, force: force)
        }
    }

    private func ingest(_ chunk: String) {
        output += chunk
        for line in chunk.split(separator: "\n") {
            let parts = line.split(separator: " ")
            if parts.count >= 3, parts[0] == "STAGE" {
                stageStates[String(parts[1])] = String(parts[2])
            }
            if line.hasPrefix("OK: Golden Gate assembled into") {
                completion = String(line)
                    + "\n再起動して、rEFIndメニューで"
                    + "「Golden Gate」を選択してください"
                    + "（既定は「macOS Tahoe」）。"
            }
        }
    }

    /// Run the core, streaming output into the log.
    private func runCore(_ arguments: [String]) {
        running = true
        CoreRunner.run(arguments, onChunk: { chunk in
            DispatchQueue.main.async { ingest(chunk) }
        }, onDone: { status, _ in
            DispatchQueue.main.async {
                output += "$ ggpatcher "
                    + arguments.joined(separator: " ")
                    + "\n[rc=\(status)]\n"
                running = false
            }
        })
    }

    private func runCoreCapture(_ arguments: [String],
                                then: @escaping (String) -> Void) {
        CoreRunner.run(arguments, onChunk: { _ in },
                       onDone: { _, text in
            DispatchQueue.main.async { then(text) }
        })
    }
}

/// Shared detected defaults for the maintenance sheet.
final class MaintenanceDefaults: ObservableObject {
    static let shared = MaintenanceDefaults()
    @Published var efiDir = "/Volumes/EFI/EFI"
    @Published var ggDataDir = "/Volumes/Golden Gate - Data"
    @Published var ggSystemDir = "/Volumes/macOS 1"
    @Published var ggDevice = "disk1s2"
    func apply(_ detection: Detection, force: Bool) {
        let v = detection.values
        if let value = v.efiDir, !value.isEmpty { efiDir = value }
        if let value = v.ggDataDir, !value.isEmpty {
            ggDataDir = value
        }
        if let value = v.ggSystemDir, !value.isEmpty {
            ggSystemDir = value
        }
        if let value = v.ggDevice, !value.isEmpty {
            ggDevice = value
        }
    }
}

/// Runs the bundled ggpatcher core; streams stdout+stderr.
enum CoreRunner {
    static func run(_ arguments: [String],
                    onChunk: @escaping (String) -> Void,
                    onDone: @escaping (Int32, String) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            process.arguments = ["python3", "-m", "ggpatcher"]
                + arguments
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
                onChunk(chunk)
            }
            do {
                try process.run()
                process.waitUntilExit()
                semaphore.wait()
                status = process.terminationStatus
            } catch {
                text = "実行できませんでした: \(error)"
            }
            onDone(status, text)
        }
    }
}
