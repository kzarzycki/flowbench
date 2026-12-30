# Swift (Swift 6+ `swift-testing`, zero third-party dependencies)

Target modern Swift 6+ (`Sendable`, strict concurrency) with Apple's `swift-testing` framework. Avoid XCTest-era `SwiftCheck` and immature third-party Swift 6 PBT packages by using a small, zero-dependency seeded helper in your test target.

## Seeded `Sendable` helper

```swift
import Foundation
import Testing

public enum PbtProfile: String, Sendable {
    case pr, verify, nightly

    public static var current: PbtProfile {
        guard let raw = ProcessInfo.processInfo.environment["PBT_PROFILE"], !raw.isEmpty else {
            return .pr
        }
        guard let parsed = PbtProfile(rawValue: raw) else {
            preconditionFailure("Unknown PBT_PROFILE=\(raw); expected pr, verify, or nightly")
        }
        return parsed
    }

    public var iterations: Int {
        switch self {
        case .pr: 75
        case .verify: 250
        case .nightly: 1000
        }
    }

    public var fixedSeed: UInt64? {
        self == .pr ? 0x5EED_CAFE_0000_0042 : nil
    }
}

public struct SplitMix64: RandomNumberGenerator, Sendable {
    private var state: UInt64
    public init(seed: UInt64) { self.state = seed }
    public mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }
}

public func checkProperty<T: Sendable>(
    profile: PbtProfile = .current,
    seed overrideSeed: UInt64? = nil,
    generate: (inout SplitMix64) -> T,
    shrink: (T) -> [T] = { _ in [] },
    check: (T) throws -> Bool
) {
    let envSeed: UInt64?
    if let rawSeed = ProcessInfo.processInfo.environment["PBT_SEED"], !rawSeed.isEmpty {
        guard let parsed = UInt64(rawSeed) else {
            preconditionFailure("Invalid PBT_SEED=\(rawSeed); expected UInt64")
        }
        envSeed = parsed
    } else {
        envSeed = nil
    }
    let seed = overrideSeed ?? envSeed ?? profile.fixedSeed ?? UInt64.random(in: 1...UInt64.max)
    var rng = SplitMix64(seed: seed)

    func fails(_ value: T) -> (failed: Bool, error: (any Error)?) {
        do {
            return (try !check(value), nil)
        } catch {
            return (true, error)
        }
    }

    for i in 0..<profile.iterations {
        let candidate = generate(&rng)
        var outcome = fails(candidate)
        if outcome.failed {
            var smallest = candidate
            shrinkLoop: while true {
                for next in shrink(smallest) {
                    let nextOutcome = fails(next)
                    if nextOutcome.failed {
                        smallest = next
                        outcome = nextOutcome
                        continue shrinkLoop
                    }
                }
                break
            }
            let detail = outcome.error.map { " threw \($0)" } ?? ""
            Issue.record("Property failed on iteration \(i)\(detail) (seed: \(seed)); shrunk: \(smallest). Replay: PBT_PROFILE=\(profile.rawValue) PBT_SEED=\(seed) swift test")
            return
        }
    }
}
```

## Replay and permanent regressions

- Run profiles via `PBT_PROFILE` (`swift test` defaults to `pr`; `PBT_PROFILE=verify swift test --filter <suite>` for verifier probes; `PBT_PROFILE=nightly swift test` for nightly).
- Replay any failure in one command with `PBT_PROFILE=<profile> PBT_SEED=<seed> swift test --filter <test>`.
- Commit every shrunk counterexample as a permanent `@Test` (or `@Test(arguments: [...])`) beside the property so it runs on every future PR.
- Gate heavy stateful properties behind a nightly-only test trait/tag so PR runs stay fast and deterministic.
