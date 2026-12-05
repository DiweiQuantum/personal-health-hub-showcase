import XCTest
@testable import HealthKitBridge

final class HealthKitMapperTests: XCTestCase {
    func testSleepStageValuesAreDistinct() {
        XCTAssertEqual(SleepStageMapper.from( HKCategoryValueSleepAnalysis.asleepREM.rawValue), .rem)
        XCTAssertEqual(SleepStageMapper.from( HKCategoryValueSleepAnalysis.asleepCore.rawValue), .core)
        XCTAssertEqual(SleepStageMapper.from( HKCategoryValueSleepAnalysis.asleepDeep.rawValue), .deep)
        XCTAssertEqual(SleepStageMapper.from( HKCategoryValueSleepAnalysis.inBed.rawValue), .inBed)
    }
}
