// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "SkyGravityOverlay",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "SkyGravityOverlayCore", targets: ["SkyGravityOverlayCore"]),
        .executable(name: "SkyGravityOverlay", targets: ["SkyGravityOverlay"]),
    ],
    targets: [
        .target(
            name: "SkyGravityOverlayCore"
        ),
        .executableTarget(
            name: "SkyGravityOverlay",
            dependencies: ["SkyGravityOverlayCore"],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("SwiftUI"),
                .linkedFramework("Carbon"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
            ]
        ),
        .testTarget(
            name: "SkyGravityOverlayCoreTests",
            dependencies: ["SkyGravityOverlayCore"]
        ),
    ]
)
