import SwiftUI

struct DashboardView: View {
    @ObservedObject var model: BridgeModel
    var body: some View {
        List {
            LabeledContent("HealthKit", value: model.healthKitStatus)
            LabeledContent("Mac mini", value: model.connectionStatus)
            LabeledContent("Last sync", value: model.lastSync?.formatted() ?? "Never")
            LabeledContent("Pending", value: "\(model.pendingCount)")
            if let error = model.lastError { Text(error).foregroundStyle(.red) }
        }.navigationTitle("Health Hub")
    }
}

struct PermissionsView: View {
    @ObservedObject var model: BridgeModel
    var body: some View {
        List {
            Text("The system controls individual HealthKit read permissions. A completed authorization request does not imply every type is readable.")
            ForEach(["Sleep stages", "HRV SDNN", "Resting heart rate"], id: \.self) { Text($0) }
            Button("Request HealthKit access") { Task { await model.requestPermissions() } }
        }.navigationTitle("Permissions")
    }
}

struct SyncView: View {
    @ObservedObject var model: BridgeModel
    var body: some View {
        Form {
            Stepper("History: \(model.historyDays) days", value: $model.historyDays, in: 1...365)
            Button("Sync now") { Task { await model.syncNow() } }
            if let error = model.lastError { Text(error).foregroundStyle(.red) }
        }.navigationTitle("Sync")
    }
}

struct SettingsView: View {
    @ObservedObject var model: BridgeModel
    var body: some View {
        Form {
            TextField("Private HTTPS endpoint", text: $model.serverURL)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            Button("Clear local cache", role: .destructive) { model.pendingCount = 0 }
            Button("Revoke pairing", role: .destructive) { model.connectionStatus = "Revoked" }
        }.navigationTitle("Settings")
    }
}
