import SwiftUI

/// The call log's list and search, apart from the view so it can be tested.
/// Every search or refresh gets a new generation: an answer that arrives
/// after a newer search started (slow network, typing fast) is dropped, so
/// only the latest query's results and pages are ever shown.
@MainActor
@Observable
final class CallsModel {
    enum Scope: String, CaseIterable, Identifiable {
        case who, said
        var id: String { rawValue }
        var label: String { self == .who ? "Talkgroup or unit" : "Words said" }
    }

    typealias Fetcher = @MainActor (_ before: Double?, _ query: String, _ said: String) async throws -> [Call]

    static let pageSize = 50

    private(set) var calls: [Call] = []
    private(set) var loading = false
    private(set) var reachedEnd = false
    private(set) var error: String?
    var query = ""
    var scope: Scope = .who

    @ObservationIgnored var fetcher: Fetcher = { _, _, _ in [] }
    @ObservationIgnored private var generation = 0

    func reload() async {
        generation += 1
        reachedEnd = false
        await fetch(before: nil, generation: generation)
    }

    func loadMore() async {
        guard !loading, !reachedEnd, let last = calls.last else { return }
        await fetch(before: last.started, generation: generation)
    }

    private func fetch(before: Double?, generation gen: Int) async {
        let text = query.trimmingCharacters(in: .whitespaces)
        let (q, said) = scope == .said ? ("", text) : (text, "")
        loading = true
        defer { if gen == generation { loading = false } }
        do {
            let page = try await fetcher(before, q, said)
            guard gen == generation else { return }      // a newer search owns the list
            error = nil
            if before == nil {
                calls = page
            } else {
                let seen = Set(calls.map(\.id))
                calls += page.filter { !seen.contains($0.id) }
            }
            if page.count < Self.pageSize { reachedEnd = true }
        } catch {
            guard gen == generation else { return }
            self.error = error.localizedDescription
        }
    }
}

/// The call log: newest first, search (talkgroup/unit or words said), pull to
/// refresh, load more, replay.
struct CallsView: View {
    @Environment(AppState.self) private var app
    @State private var model = CallsModel()

    var body: some View {
        @Bindable var model = model
        List {
            if let error = model.error {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(Theme.danger)
                    .listRowBackground(Theme.surface)
            }
            if let failure = app.replay.failure {
                Label(failure, systemImage: "speaker.slash.fill")
                    .foregroundStyle(Theme.textDim)
                    .listRowBackground(Theme.surface)
            }
            ForEach(model.calls) { call in
                CallRow(call: call)
                    .listRowBackground(Theme.surface)
                    .onAppear { if call.id == model.calls.last?.id { Task { await model.loadMore() } } }
            }
            if model.loading {
                HStack { Spacer(); ProgressView(); Spacer() }.listRowBackground(Color.clear)
            } else if model.calls.isEmpty && model.error == nil {
                Text(model.query.isEmpty ? "No calls logged yet." : "No calls match “\(model.query)”.")
                    .foregroundStyle(Theme.textDim)
                    .listRowBackground(Color.clear)
            }
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("Calls")
        .searchable(text: $model.query, prompt: model.scope == .said ? "Words said" : "Talkgroup or unit")
        .searchScopes($model.scope) {
            ForEach(CallsModel.Scope.allCases) { Text($0.label).tag($0) }
        }
        .onSubmit(of: .search) { Task { await model.reload() } }
        .onChange(of: model.query) { _, q in if q.isEmpty { Task { await model.reload() } } }
        .onChange(of: model.scope) { _, _ in if !model.query.isEmpty { Task { await model.reload() } } }
        .onChange(of: app.profile?.url) { _, _ in Task { await model.reload() } }
        .refreshable { await model.reload() }
        .task {
            model.fetcher = { [app] before, q, said in
                if app.demo { return app.recentCalls }
                guard let api = app.api else { return [] }
                return try await api.calls(before: before, query: q, said: said)
            }
            if model.calls.isEmpty { await model.reload() }
        }
    }
}

/// One call: talkgroup, when, how long, unit, transcript, and a replay button.
struct CallRow: View {
    @Environment(AppState.self) private var app
    var call: Call
    var compact = false

    var body: some View {
        let playing = app.replay.playingID == call.id
        HStack(alignment: .top, spacing: 12) {
            Button {
                if let api = app.api, !app.demo { app.replay.toggle(call, api: api) }
            } label: {
                ZStack {
                    Circle().fill(playing ? Theme.accent : Theme.accentDim)
                    if playing {
                        Circle().trim(from: 0, to: app.replay.progress)
                            .stroke(Theme.onAccent, lineWidth: 2)
                            .rotationEffect(.degrees(-90))
                            .padding(3)
                    }
                    Image(systemName: playing ? "stop.fill" : "play.fill")
                        .font(.footnote)
                        .foregroundStyle(playing ? Theme.onAccent : Theme.accent)
                }
                .frame(width: 36, height: 36)
            }
            .buttonStyle(.plain)
            .disabled(!call.hasAudio)
            .opacity(call.hasAudio ? 1 : 0.35)
            .accessibilityLabel(playing ? "Stop replay" : "Replay call")

            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    if call.emergency {
                        Image(systemName: "light.beacon.max.fill").foregroundStyle(Theme.danger)
                    }
                    Text(call.title).font(.subheadline.weight(.semibold)).foregroundStyle(Theme.text).lineLimit(1)
                    Spacer(minLength: 4)
                    Text(call.startDate, style: .time)
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(Theme.textDim)
                }
                HStack(spacing: 6) {
                    Text(call.durationText)
                    if let src = call.src, src != 0 { Text(verbatim: "· Unit \(src)") }
                    if !compact, !call.system.isEmpty { Text("· \(call.system)") }
                }
                .font(.caption)
                .foregroundStyle(Theme.textDim)
                .lineLimit(1)
                if let t = call.transcript, !t.isEmpty {
                    Text(t)
                        .font(.footnote)
                        .foregroundStyle(Theme.text.opacity(0.85))
                        .lineLimit(compact ? 2 : 4)
                }
            }
        }
        .padding(.vertical, compact ? 0 : 4)
    }
}
