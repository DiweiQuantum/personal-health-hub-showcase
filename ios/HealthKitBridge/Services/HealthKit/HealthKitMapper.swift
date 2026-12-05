import Foundation
import HealthKit

struct HealthKitMapper: Sendable {
    func map(_ sample: HKSample) throws -> HealthKitRecord {
        let source = sample.sourceRevision
        let device = sample.device?.name
        if let category = sample as? HKCategorySample {
            guard let stage = SleepStageMapper.from(category.value) else { throw BridgeError.unauthorized }
            let value = sample.endDate.timeIntervalSince(sample.startDate) / 60.0
            return HealthKitRecord(
                id: sample.uuid.uuidString, revision: "1", metricType: .sleepAnalysis,
                start: sample.startDate, end: sample.endDate, timezone: timezone(for: sample.startDate),
                value: value, unit: "min", sourceName: source.source.name,
                sourceBundleID: source.source.bundleIdentifier, deviceName: device,
                metadata: ["sleep_stage": stage.rawValue]
            )
        }
        guard let quantity = sample as? HKQuantitySample else { throw BridgeError.unauthorized }
        let metric = try metricType(for: quantity.quantityType)
        let unit: String
        switch metric {
        case .heartRateVariabilitySDNN: unit = "ms"
        case .oxygenSaturation: unit = "%"
        case .respiratoryRate: unit = "breaths/min"
        default: unit = "bpm"
        }
        var value = quantity.quantity.doubleValue(for: unitObject(for: metric))
        if metric == .oxygenSaturation { value *= 100.0 }
        return HealthKitRecord(
            id: sample.uuid.uuidString, revision: "1", metricType: metric,
            start: sample.startDate, end: sample.endDate, timezone: timezone(for: sample.startDate),
            value: value, unit: unit, sourceName: source.source.name,
            sourceBundleID: source.source.bundleIdentifier, deviceName: device,
            metadata: [:]
        )
    }

    private func metricType(for type: HKQuantityType) throws -> MetricType {
        switch type.identifier {
        case HKQuantityTypeIdentifier.heartRateVariabilitySDNN.rawValue: return .heartRateVariabilitySDNN
        case HKQuantityTypeIdentifier.restingHeartRate.rawValue: return .restingHeartRate
        case HKQuantityTypeIdentifier.heartRate.rawValue: return .heartRate
        case HKQuantityTypeIdentifier.respiratoryRate.rawValue: return .respiratoryRate
        case HKQuantityTypeIdentifier.oxygenSaturation.rawValue: return .oxygenSaturation
        default: throw BridgeError.unauthorized
        }
    }

    private func unitObject(for metric: MetricType) -> HKUnit {
        switch metric {
        case .heartRateVariabilitySDNN: return HKUnit.secondUnit(with: .milli)
        case .oxygenSaturation: return HKUnit.percent()
        case .respiratoryRate: return HKUnit.count().unitDivided(by: .minute())
        default: return HKUnit.count().unitDivided(by: .minute())
        }
    }

    private func timezone(for date: Date) -> String {
        let seconds = TimeZone.current.secondsFromGMT(for: date)
        let sign = seconds >= 0 ? "+" : "-"
        let absolute = abs(seconds)
        return String(format: "%@%02d:%02d", sign, absolute / 3600, (absolute / 60) % 60)
    }
}

enum SleepStageMapper {
    static func from(_ value: Int) -> SleepStage? {
        switch value {
        case HKCategoryValueSleepAnalysis.inBed.rawValue: return .inBed
        case HKCategoryValueSleepAnalysis.awake.rawValue: return .awake
        case HKCategoryValueSleepAnalysis.asleepREM.rawValue: return .rem
        case HKCategoryValueSleepAnalysis.asleepCore.rawValue: return .core
        case HKCategoryValueSleepAnalysis.asleepDeep.rawValue: return .deep
        case HKCategoryValueSleepAnalysis.asleepUnspecified.rawValue: return .asleep
        default: return nil
        }
    }
}
