import SwiftUI

/// The call log: newest first, search, pull to refresh, load more, replay.
struct CallsView: View {
    @Environment(AppState.self) private var app
    @State private var calls: [Call] = []
    @State private var query = ""
    @State private var loading = false
    @State private var reachedEnd = false
    @State private var error: String?

    var body: some View {
        List {
            if let error {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(Theme.danger)
                    .listRowBackground(Theme.surface)
            }
            ForEach(calls) { call in
                CallRow(call: call)
                    .listRowBackground(Theme.surface)
                    .onAppear { if call.id == calls.last?.id { Task { await loadMore() } } }
            }
            if loading {
                HStack { Spacer(); ProgressView(); Spacer() }.listRowBackground(Color.clear)
            } else if calls.isEmpty && error == nil {
                Text(query.isEmpty ? "No calls logged yet." : "No calls match “\(query)”.")
                    .foregroundStyle(Theme.textDim)
                    .listRowBackground(Color.clear)
            }
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("Calls")
        .searchable(text: $query, prompt: "Talkgroup, unit or words said")
        .onSubmit(of: .search) { Task { await reload() } }
        .onChange(of: query) { _, q in if q.isEmpty { Task { await reload() } } }
        .refreshable { await reload() }
        .task { if calls.isEmpty { await reload() } }
    }

    private func reload() async {
        reachedEnd = false
        await fetch(before: nil)
    }

    private func loadMore() async {
        guard !loading, !reachedEnd, let last = calls.last else { return }
        await fetch(before: last.started)
    }

    private func fetch(before: Double?) async {
        if app.demo {
            calls = app.recentCalls
            reachedEnd = true
            return
        }
        guard let api = app.api else { return }
        loading = true
        defer { loading = false }
        do {
            let page = try await api.calls(before: before, query: query.trimmingCharacters(in: .whitespaces))
            error = nil
            if before == nil {
                calls = page
            } else {
                let seen = Set(calls.map(\.id))
                calls += page.filter { !seen.contains($0.id) }
            }
            if page.count < 50 { reachedEnd = true }
        } catch {
            self.error = error.localizedDescription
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
