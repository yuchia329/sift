// swift-tools-version: 6.0
// SiftCore holds everything in the iOS app that can be tested without a simulator:
// the API client, the SSE parser, DTOs and the @Observable models. Foundation + Observation only.
import PackageDescription

let package = Package(
    name: "SiftCore",
    platforms: [.iOS(.v17), .macOS(.v14)],
    products: [
        .library(name: "SiftCore", targets: ["SiftCore"]),
    ],
    targets: [
        .target(name: "SiftCore"),
        .testTarget(name: "SiftCoreTests", dependencies: ["SiftCore"]),
    ]
)
