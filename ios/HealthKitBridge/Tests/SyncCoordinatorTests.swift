import XCTest
@testable import HealthKitBridge

final class SyncCoordinatorTests: XCTestCase {
    func testAnchorAdvancesOnlyAfterTransportAcknowledges() async throws {
        let defaults = UserDefaults(suiteName: "HealthKitBridgeTests.success")!
        defaults.removePersistentDomain(forName: "HealthKitBridgeTests.success")
        let anchors = AnchorStore(defaults: defaults)
        let reader = StubReader(anchor: Data([1, 2, 3]))
        let transport = StubTransport()
        let coordinator = SyncCoordinator(reader: reader, transport: transport, anchors: anchors)

        _ = try await coordinator.sync(historyDays: 30)

        XCTAssertEqual(anchors.value(for: .restingHeartRate), Data([1, 2, 3]))
    }

    func testFailedUploadDoesNotAdvanceAnchor() async {
        let defaults = UserDefaults(suiteName: "HealthKitBridgeTests.failure")!
        defaults.removePersistentDomain(forName: "HealthKitBridgeTests.failure")
        let anchors = AnchorStore(defaults: defaults)
        let reader = StubReader(anchor: Data([9]))
        let transport = StubTransport(error: BridgeError.retryableNetwork)
        let coordinator = SyncCoordinator(reader: reader, transport: transport, anchors: anchors)

        do {
            _ = try await coordinator.sync(historyDays: 30)
            XCTFail("expected failure")
        } catch let error as BridgeError {
            XCTAssertEqual(error, .retryableNetwork)
        } catch {
            XCTFail("unexpected error: \(error)")
        }
        XCTAssertNil(anchors.value(for: .restingHeartRate))
    }
}

private struct StubReader: HealthKitReading {
    let anchor: Data

    func requestReadAuthorization() async throws {}

    func readSince(_ date: Date, anchors: AnchorStore) async throws -> HealthKitDelta {
        HealthKitDelta(samples: [], deletions: [], nextAnchors: [.restingHeartRate: anchor])
    }
}

private struct StubTransport: SyncTransport {
    let error: Error?

    init(error: Error? = nil) { self.error = error }

    func upload(samples: [HealthKitRecord], deletions: [DeletionRecord]) async throws {
        if let error { throw error }
    }
}
