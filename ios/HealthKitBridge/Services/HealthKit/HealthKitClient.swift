import Foundation
import HealthKit

protocol HealthKitReading: Sendable {
    func requestReadAuthorization() async throws
    func readSince(_ date: Date, anchors: AnchorStore) async throws -> HealthKitDelta
}

struct HealthKitDelta: Sendable {
    let samples: [HealthKitRecord]
    let deletions: [DeletionRecord]
    let nextAnchors: [MetricType: Data]
}

final class HealthKitClient: HealthKitReading, @unchecked Sendable {
    private let store = HKHealthStore()
    private let mapper = HealthKitMapper()

    private var readTypes: Set<HKObjectType> {
        var types = Set<HKObjectType>()
        if let sleep = HKObjectType.categoryType(forIdentifier: .sleepAnalysis) { types.insert(sleep) }
        if let hrv = HKObjectType.quantityType(forIdentifier: .heartRateVariabilitySDNN) { types.insert(hrv) }
        if let resting = HKObjectType.quantityType(forIdentifier: .restingHeartRate) { types.insert(resting) }
        return types
    }

    func requestReadAuthorization() async throws {
        guard HKHealthStore.isHealthDataAvailable() else { throw BridgeError.healthKitUnavailable }
        try await store.requestAuthorization(toShare: [], read: readTypes)
    }

    func readSince(_ date: Date, anchors: AnchorStore) async throws -> HealthKitDelta {
        guard HKHealthStore.isHealthDataAvailable() else { throw BridgeError.healthKitUnavailable }
        var allSamples: [HealthKitRecord] = []
        var allDeletions: [DeletionRecord] = []
        var nextAnchors: [MetricType: Data] = [:]
        for metric in MetricType.mvp {
            let result = try await query(metric: metric, since: date, anchorData: anchors.value(for: metric))
            allSamples.append(contentsOf: result.samples)
            allDeletions.append(contentsOf: result.deletions)
            if let anchor = result.anchorData { nextAnchors[metric] = anchor }
        }
        return HealthKitDelta(samples: allSamples, deletions: allDeletions, nextAnchors: nextAnchors)
    }

    private func query(metric: MetricType, since date: Date, anchorData: Data?) async throws -> QueryResult {
        guard let type = objectType(for: metric) else { throw BridgeError.healthKitUnavailable }
        let anchor = try decodeAnchor(anchorData)
        let predicate = HKQuery.predicateForSamples(withStart: date, end: nil, options: .strictStartDate)
        return try await withCheckedThrowingContinuation { continuation in
            let query = HKAnchoredObjectQuery(
                type: type, predicate: predicate, anchor: anchor,
                limit: HKObjectQueryNoLimit
            ) { [mapper] _, samples, deleted, newAnchor, error in
                if let error {
                    continuation.resume(throwing: error)
                    return
                }
                do {
                    let records = try (samples ?? []).compactMap { try mapper.map($0) }
                    let deletions = (deleted ?? []).map { DeletionRecord(id: $0.uuid.uuidString) }
                    let data = try encodeAnchor(newAnchor)
                    continuation.resume(returning: QueryResult(samples: records, deletions: deletions, anchorData: data))
                } catch {
                    continuation.resume(throwing: error)
                }
            }
            store.execute(query)
        }
    }

    private func objectType(for metric: MetricType) -> HKSampleType? {
        switch metric {
        case .sleepAnalysis: return HKObjectType.categoryType(forIdentifier: .sleepAnalysis)
        case .heartRateVariabilitySDNN: return HKObjectType.quantityType(forIdentifier: .heartRateVariabilitySDNN)
        case .restingHeartRate: return HKObjectType.quantityType(forIdentifier: .restingHeartRate)
        default: return nil
        }
    }

    private func decodeAnchor(_ data: Data?) throws -> HKQueryAnchor? {
        guard let data else { return nil }
        return try NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: data)
    }

    private func encodeAnchor(_ anchor: HKQueryAnchor?) throws -> Data? {
        guard let anchor else { return nil }
        return try NSKeyedArchiver.archivedData(withRootObject: anchor, requiringSecureCoding: true)
    }
}

private struct QueryResult {
    let samples: [HealthKitRecord]
    let deletions: [DeletionRecord]
    let anchorData: Data?
}

enum BridgeError: LocalizedError, Equatable {
    case healthKitUnavailable
    case notConfigured
    case unauthorized
    case transport(String)
    case authenticationFailed
    case tombstoned
    case validationFailed
    case retryableServer
    case retryableNetwork

    var errorDescription: String? {
        switch self {
        case .healthKitUnavailable: return "HealthKit is unavailable on this device."
        case .notConfigured: return "Configure the private ingestion endpoint first."
        case .unauthorized: return "The bridge is not authorized to read this data type."
        case .transport(let message): return message
        case .authenticationFailed: return "The Health Hub rejected device authentication."
        case .tombstoned: return "A deleted HealthKit record was rejected and will not be retried."
        case .validationFailed: return "The Health Hub rejected the sample payload."
        case .retryableServer: return "The Health Hub is temporarily unavailable."
        case .retryableNetwork: return "The network is unavailable; the sync remains queued."
        }
    }
}

extension MetricType {
    static let mvp: [MetricType] = [.sleepAnalysis, .heartRateVariabilitySDNN, .restingHeartRate]
}
