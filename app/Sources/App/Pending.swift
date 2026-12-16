// Stand-ins for the views and sheets that follow in the next changes.

import SwiftUI

struct LiveTab: View {
    var model: AppModel
    var body: some View { NowCard(model: model, compact: false) }
}

struct NowCard: View {
    var model: AppModel
    var compact: Bool
    var body: some View { EmptyNote(text: model.currentAnswer?.say ?? "Listening.") }
}

struct BriefView: View {
    var model: AppModel
    var body: some View { EmptyNote(text: model.meeting.brief?.title ?? "No brief yet.") }
}

struct AnswersView: View {
    var model: AppModel
    var body: some View { EmptyNote(text: "\(model.meeting.history.count) answers") }
}

struct TodosView: View {
    var model: AppModel
    var body: some View { EmptyNote(text: "\(model.meeting.todos.count) to-dos") }
}

struct TranscriptView: View {
    var model: AppModel
    var proxy: ScrollViewProxy
    var body: some View { EmptyNote(text: "\(model.meeting.lines.count) lines") }
}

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
