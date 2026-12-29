import SwiftUI

/// GoldenGate Patcher: installs macOS 27 (Golden Gate) into a separate
/// partition beside Tahoe on an Intel PC. The app is a front end; all
/// checks, planning and the fail-closed write gate live in the ggpatcher
/// Python core, which the app invokes and whose output it shows verbatim.
@main
struct GoldenGatePatcherApp: App {
    var body: some Scene {
        WindowGroup("GoldenGate Patcher") {
            ContentView()
        }
    }
}

struct ContentView: View {
    @State private var output = "前提チェックを実行してください。"
    @State private var sizeGiB = 80.0

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("GoldenGate Patcher").font(.title2).bold()
            Text("Tahoe とは別パーティションへ Golden Gate をインストールします。Tahoe は消しません。")
            HStack {
                Text("サイズ: \(Int(sizeGiB)) GiB")
                Slider(value: $sizeGiB, in: 60...200, step: 10)
            }
            HStack {
                Button("前提チェック") { run(["preflight"]) }
                Button("計画を表示") {
                    run(["plan", "--size-gib", String(Int(sizeGiB)),
                         "--container-gib", "0", "--free-gib", "0"])
                }
            }
            ScrollView {
                Text(output).font(.system(.body, design: .monospaced))
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding()
        .frame(minWidth: 560, minHeight: 420)
    }

    private func run(_ arguments: [String]) {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = ["python3", "-m", "ggpatcher"] + arguments
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        do {
            try process.run()
            process.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            output = String(data: data, encoding: .utf8) ?? "(no output)"
        } catch {
            output = "実行できませんでした: \(error)"
        }
    }
}
