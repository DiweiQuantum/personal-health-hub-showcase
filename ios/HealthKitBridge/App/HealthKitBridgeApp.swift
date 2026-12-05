import SwiftUI
import Combine

@main
struct HealthKitBridgeApp: App {
    @StateObject private var model = BridgeModel()

    var body: some Scene {
        WindowGroup {
            TabView {
                DashboardView(model: model)
                    .tabItem { Label("Dashboard", systemImage: "heart.text.square") }
                PermissionsView(model: model)
                    .tabItem { Label("Permissions", systemImage: "lock.shield") }
                SyncView(model: model)
                    .tabItem { Label("Sync", systemImage: "arrow.triangle.2.circlepath") }
                SettingsView(model: model)
                    .tabItem { Label("Settings", systemImage: "gear") }
            }
        }
    }
}

@MainActor
final class BridgeModel: ObservableObject {
    @Published var healthKitStatus = "Not checked"
    @Published var connectionStatus = "Not configured"
    @Published var lastSync: Date?
    @Published var pendingCount = 0
    @Published var lastError: String?
    @Published var historyDays = 30
    @Published var serverURL = ""

    let healthKit = HealthKitClient()
    let sync = SyncCoordinator()

    func requestPermissions() async {
        do {
            try await healthKit.requestReadAuthorization()
            healthKitStatus = "Authorization request completed; individual read status remains system-controlled"
        } catch {
            lastError = error.localizedDescription
        }
    }

    func syncNow() async {
        do {
            let result = try await sync.sync(historyDays: historyDays)
            pendingCount = result.pendingCount
            lastSync = result.completedAt
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }
}
