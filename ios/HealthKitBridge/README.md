# HealthKitBridge iOS source

This is the isolated SwiftUI/HealthKit source tree for H3. `HealthKitBridge.xcodeproj` now exists with app and XCTest targets, HealthKit linking, Info.plist, entitlements, and privacy manifest. It is intentionally not signed, deployed, or connected to production. Full Xcode is not installed on the Mac mini, so the project must be opened and verified on the MacBook.

## Target setup on MacBook

1. Open `HealthKitBridge.xcodeproj` in Xcode.
2. Select a local Apple Development team only if signing is needed; do not commit provisioning profiles, certificates, or tokens.
3. Confirm the HealthKit capability and read usage description; request sleep analysis, HRV SDNN, and resting heart rate only.
4. Build the app and run the `HealthKitBridgeTests` scheme on an iOS simulator.
5. Configure a private HTTPS endpoint only after separate approval; never disable ATS or certificate validation.

The source deliberately keeps HealthKit reading behind `HealthKitReading`, network upload behind `SyncTransport`, and anchors behind `AnchorStore`. `SyncCoordinator` commits anchors only after the transport returns success. `HealthKitClient.readSince` is the remaining implementation seam for production `HKAnchoredObjectQuery` instances.

Real iPhone authorization, entitlements, signing, and end-to-end sync are not claimed until the MacBook build is performed.
