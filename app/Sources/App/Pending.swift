// Stand-ins for the sheets and the preview that follow in the next change.

import SwiftUI

@MainActor
final class SheetController {
    init(model: AppModel) {}
    func showSettings() {}
    func showSummary() {}
    func sharingChanged(_ hidden: Bool) {}
    func applyAppearance() {}
}

@MainActor
final class PreviewController {
    init(model: AppModel) {}
    func setOn(_ on: Bool) {}
    func sharingChanged(_ hidden: Bool) {}
}
