import XCTest

/// Launches the app with canned data (-demo) and saves screenshots as test
/// attachments, so a build can be looked at without a phone.
final class ScreenshotTests: XCTestCase {
    override func setUp() { continueAfterFailure = true }

    @MainActor
    func testScreenshots() {
        let app = XCUIApplication()
        app.launchArguments = ["-demo"]
        app.launch()
        XCTAssertTrue(app.staticTexts["talkgroup"].waitForExistence(timeout: 10))
        snap("1-monitor")

        app.buttons["Calls"].firstMatch.tap()
        sleep(1)
        snap("2-calls")

        XCUIDevice.shared.orientation = .landscapeLeft
        app.buttons["Monitor"].firstMatch.tap()
        sleep(1)
        snap("3-monitor-landscape")
        XCUIDevice.shared.orientation = .portrait
    }

    private func snap(_ name: String) {
        let shot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
    }
}
