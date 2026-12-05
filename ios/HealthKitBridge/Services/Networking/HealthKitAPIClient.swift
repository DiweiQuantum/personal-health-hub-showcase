import Foundation

struct HealthKitAPIClient: SyncTransport {
    let baseURL: URL
    let credentials: KeychainStore.Credentials
    let session: URLSession

    init(baseURL: URL, credentials: KeychainStore.Credentials, session: URLSession = .shared) {
        self.baseURL = baseURL
        self.credentials = credentials
        self.session = session
    }


    func upload(samples: [HealthKitRecord], deletions: [DeletionRecord]) async throws {
        if !samples.isEmpty {
            try await post(path: "/api/v1/healthkit/samples", body: SampleBatch(samples: samples))
        }
        if !deletions.isEmpty {
            try await post(path: "/api/v1/healthkit/deletions", body: DeletionBatch(sourceRecordIDs: deletions.map(\.id)))
        }
    }

    private func post<T: Encodable>(path: String, body: T) async throws {
        var request = URLRequest(url: baseURL.appending(path: path))
        request.httpMethod = "POST"
        request.setValue(credentials.cloudflareClientID, forHTTPHeaderField: "CF-Access-Client-Id")
        request.setValue(credentials.cloudflareClientSecret, forHTTPHeaderField: "CF-Access-Client-Secret")
        request.setValue(credentials.healthKitToken, forHTTPHeaderField: "X-HealthKit-Token")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        request.httpBody = try encoder.encode(body)
        do {
            let (_, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw BridgeError.transport("Invalid response.") }
            guard (200..<300).contains(http.statusCode) else {
                switch http.statusCode {
                case 401, 403: throw BridgeError.authenticationFailed
                case 409: throw BridgeError.tombstoned
                case 422: throw BridgeError.validationFailed
                case 500...599: throw BridgeError.retryableServer
                default: throw BridgeError.transport("HealthKit upload failed (HTTP \(http.statusCode)).")
                }
            }
        } catch let error as BridgeError {
            throw error
        } catch is URLError {
            throw BridgeError.retryableNetwork
        }
    }
}

private struct SampleBatch: Encodable {
    let samples: [HealthKitRecord]
}

private struct DeletionBatch: Encodable {
    let sourceRecordIDs: [String]

    enum CodingKeys: String, CodingKey {
        case sourceRecordIDs = "source_record_ids"
    }
}
