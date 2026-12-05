import Foundation

struct HealthKitRecord: Codable, Identifiable, Sendable {
    let id: String
    let revision: String
    let metricType: MetricType
    let start: Date
    let end: Date
    let timezone: String
    let value: Double
    let unit: String
    let sourceName: String?
    let sourceBundleID: String?
    let deviceName: String?
    let metadata: [String: String]
}

enum MetricType: String, Codable, Sendable, CaseIterable, Hashable {
    case sleepAnalysis
    case heartRateVariabilitySDNN
    case restingHeartRate
    case heartRate
    case respiratoryRate
    case oxygenSaturation
}

enum SleepStage: String, Codable, CaseIterable {
    case inBed, awake, rem, core, deep, asleep
}

struct DeletionRecord: Codable, Sendable {
    let id: String
}
