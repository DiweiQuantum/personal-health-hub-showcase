import Foundation

final class AnchorStore: @unchecked Sendable {
    private let defaults: UserDefaults
    private let lock = NSLock()

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    func value(for metric: MetricType) -> Data? {
        lock.lock(); defer { lock.unlock() }
        return defaults.data(forKey: key(for: metric))
    }

    func commit(_ next: [MetricType: Data]) {
        lock.lock(); defer { lock.unlock() }
        for (metric, anchor) in next {
            defaults.set(anchor, forKey: key(for: metric))
        }
    }

    func clear() {
        lock.lock(); defer { lock.unlock() }
        for metric in MetricType.allCases {
            defaults.removeObject(forKey: key(for: metric))
        }
    }

    private func key(for metric: MetricType) -> String {
        "healthkit.anchor.\(metric.rawValue)"
    }
}
