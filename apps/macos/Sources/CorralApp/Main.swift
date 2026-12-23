import SwiftUI

@main
enum Main {
    @MainActor
    static func main() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments.contains("--render") {
            exit(RenderMode.run(arguments))
        }
        CorralMenuBarApp.main()
    }
}
