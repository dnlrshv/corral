// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "Corral",
    platforms: [.macOS(.v14)],
    targets: [
        .target(name: "CorralQuotaKit"),
        .executableTarget(name: "CorralApp", dependencies: ["CorralQuotaKit"]),
        .testTarget(name: "CorralQuotaKitTests", dependencies: ["CorralQuotaKit"]),
    ]
)
