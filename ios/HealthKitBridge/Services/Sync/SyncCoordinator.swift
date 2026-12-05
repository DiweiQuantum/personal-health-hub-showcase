import Foundation

struct SyncResult: Sendable {
    let pendingCount: Int
    let completedAt: Date
}

protocol SyncTransport: Sendable {
    func upload(samples: [HealthKitRecord], deletions: [DeletionRecord]) async throws
}

final class SyncCoordinator: @unchecked Sendable {
    private let reader: HealthKitReading
    private let transport: SyncTransport?
    private let anchors: AnchorStore

    init(reader: HealthKitReading = HealthKitClient(), transport: SyncTransport? = nil, anchors: AnchorStore = AnchorStore()) {
        self.reader = reader
        self.transport = transport
        self.anchors = anchors
    }

    func sync(historyDays: Int) async throws -> SyncResult {
        guard historyDays > 0 else { throw BridgeError.notConfigured }
        let date = Calendar.current.date(byAdding: .day, value: -historyDays, to: Date()) ?? Date()
        let delta = try await reader.readSince(date, anchors: anchors)
        if let transport { try await transport.upload(samples: delta.samples, deletions: delta.deletions) }
        // Anchor advancement occurs only after upload returns successfully.
        anchors.commit(delta.nextAnchors)
        return SyncResult(pendingCount: 0, completedAt: Date())
    }
}
