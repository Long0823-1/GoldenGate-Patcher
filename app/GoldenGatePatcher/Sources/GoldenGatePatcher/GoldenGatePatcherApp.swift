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

    /// Pipeline stages in order; mirrors ggpatcher.pipeline.
    private let pipelineStages = [
        ("preflight", "前提チェック"),
        ("fetch-inputs", "入力取得 (SHA256検証)"),
        ("made-on-mac", "made-on-mac生成"),
        ("payload", "payload生成"),
        ("kc-link", "Boot KCリンク (管理者)"),
        ("stage-kit", "kit staging"),
        ("esp-backup", "ESPバックアップ"),
        ("assemble", "対象コンテナへ組立 (管理者)"),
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
            ? "分離。Tahoe側は変更せず OC-GoldenGate を追加"
            : "マージ。既存configへ統合"
        return "対象コンテナ: \(options.container)"
            + "（\(options.partitionName), \(options.sizeGiB) GiB）\n"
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
                    + "\n再起動して、OpenCoreピッカーで"
                    + "「Golden Gate」を選択してください。"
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
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("ggpatcher-options.json")
        if let data = try? JSONEncoder().encode(options) {
            try? data.write(to: url)
        }
        return url.path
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
