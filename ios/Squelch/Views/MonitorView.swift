import SwiftUI

struct MonitorView: View {
    @Environment(AppState.self) private var app
    @Environment(\.horizontalSizeClass) private var hSize
    @State private var showServer = false
    @State private var confirmLockout = false

    var body: some View {
        ScrollView {
            if hSize == .regular {
                // iPad and the open Fold: now-playing on the left, recent calls on the right.
                HStack(alignment: .top, spacing: 16) {
                    VStack(spacing: 16) { liveColumn }
                        .frame(maxWidth: .infinity)
                    VStack(spacing: 16) { RecentCallsCard() }
                        .frame(maxWidth: .infinity)
                }
                .padding()
            } else {
                VStack(spacing: 16) {
                    liveColumn
                    RecentCallsCard()
                }
                .padding()
            }
        }
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("Squelch")
        .toolbar {
            ToolbarItem(placement: .topBarLeading) { ConnectionDot() }
            ToolbarItem(placement: .topBarTrailing) {
                Button { showServer = true } label: { Image(systemName: "gearshape") }
                    .accessibilityLabel("Server settings")
            }
        }
        .sheet(isPresented: $showServer) {
            NavigationStack { ConnectView(isSheet: true) }
        }
        .confirmationDialog("Lock out this talkgroup?", isPresented: $confirmLockout, titleVisibility: .visible) {
            Button("Lock out \(app.status?.talkgroupName ?? "")", role: .destructive) { app.lockout() }
        } message: {
            Text("Squelch stops playing it. You can undo this in the web UI's Lists.")
        }
        .alert("Squelch", isPresented: Binding(get: { app.notice != nil }, set: { if !$0 { app.notice = nil } })) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(app.notice ?? "")
        }
    }

    @ViewBuilder private var liveColumn: some View {
        SourcePicker()
        StatusBanner()
        NowPlayingCard()
        ListenButton()
        controls
    }

    private var controls: some View {
        let holding = app.status?.isHolding == true
        let inCall = app.status?.callActive == true
        return HStack(spacing: 12) {
            ControlButton(title: holding ? "Release" : "Hold",
                          systemImage: holding ? "lock.open.fill" : "pause.circle.fill",
                          active: holding, busy: app.busy == .hold) { app.toggleHold() }
                .disabled(!inCall && !holding)
            ControlButton(title: "Skip", systemImage: "forward.end.fill", busy: app.busy == .skip) { app.skip() }
                .disabled(!inCall)
            ControlButton(title: "Lock out", systemImage: "nosign", tint: Theme.danger,
                          busy: app.busy == .lockout) { confirmLockout = true }
                .disabled(!inCall)
        }
    }
}

// MARK: - Pieces

private struct ConnectionDot: View {
    @Environment(AppState.self) private var app

    var body: some View {
        let (color, label): (Color, String) = {
            switch app.feedState {
            case .live: return app.op25Down ? (Theme.warn, "OP25 down") : (Theme.accent, "Live")
            case .connecting: return (Theme.warn, "Connecting")
            case .offline: return (Theme.danger, "Offline")
            case .idle: return (Theme.textDim, "Idle")
            }
        }()
        HStack(spacing: 6) {
            Circle().fill(color).frame(width: 8, height: 8)
            Text(label).font(.caption.weight(.medium)).foregroundStyle(Theme.textDim)
        }
        .accessibilityElement(children: .combine)
    }
}

/// "Listening to": the server's own radios or one of its nodes. Shown only
/// when nodes are paired.
private struct SourcePicker: View {
    @Environment(AppState.self) private var app

    var body: some View {
        if !app.nodes.isEmpty {
            HStack(spacing: 8) {
                Text("LISTENING TO").font(.caption.weight(.semibold)).foregroundStyle(Theme.textDim)
                Menu {
                    Button { app.pickSource(nil) } label: {
                        if app.sourceID == nil { Label("This server", systemImage: "checkmark") } else { Text("This server") }
                    }
                    ForEach(app.nodes) { node in
                        Button { app.pickSource(node.id) } label: {
                            let title = node.name + (node.streamURL == nil ? " (no address)" : node.online ? "" : " (offline)")
                            if app.sourceID == node.id { Label(title, systemImage: "checkmark") } else { Text(title) }
                        }
                        .disabled(node.streamURL == nil)
                    }
                } label: {
                    HStack(spacing: 4) {
                        Text(app.source?.name ?? "This server").font(.subheadline.weight(.semibold))
                        Image(systemName: "chevron.up.chevron.down").font(.caption2)
                    }
                    .foregroundStyle(Theme.accent)
                }
                .accessibilityIdentifier("source-picker")
                Spacer()
            }
        }
    }
}

private struct StatusBanner: View {
    @Environment(AppState.self) private var app

    var body: some View {
        if let text = message {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Theme.warn)
                Text(text).font(.subheadline).foregroundStyle(Theme.text)
                Spacer(minLength: 0)
            }
            .padding(12)
            .background(Theme.warn.opacity(0.12), in: RoundedRectangle(cornerRadius: 14))
        }
    }

    private var message: String? {
        if case .offline(let why) = app.feedState { return why }
        if let node = app.source, !node.online {
            return "\(node.name) isn't connected to the server right now. Its audio still plays if this phone can reach it."
        }
        if app.op25Down { return "OP25 isn't answering. The watchdog will try to bring it back." }
        if let w = app.watchdog, w.isProblem { return w.message.isEmpty ? w.state : w.message }
        return nil
    }
}

private struct NowPlayingCard: View {
    @Environment(AppState.self) private var app

    var body: some View {
        let s = app.status
        let inCall = s?.callActive == true
        Card(background: AnyShapeStyle(Theme.heroGradient)) {
            VStack(alignment: .leading, spacing: 10) {
                Text(s?.topLine.isEmpty == false ? s!.topLine : (s?.system ?? "Waiting for status"))
                    .font(.footnote)
                    .foregroundStyle(Theme.textDim)
                    .lineLimit(1)
                Text(inCall ? s!.talkgroupName : (s?.isHolding == true ? "Holding \(s!.holdTgid)" : "Scanning"))
                    .font(.system(.largeTitle, design: .rounded).weight(.bold))
                    .foregroundStyle(inCall ? Theme.text : Theme.textDim)
                    .lineLimit(2)
                    .minimumScaleFactor(0.6)
                    .accessibilityIdentifier("talkgroup")
                HStack(spacing: 8) {
                    if inCall, let s {
                        Text(verbatim: "TG \(s.tgid)").font(.subheadline.monospacedDigit()).foregroundStyle(Theme.textDim)
                        if !s.unitName.isEmpty {
                            Text("·").foregroundStyle(Theme.textDim)
                            Label(s.unitName, systemImage: "person.wave.2")
                                .font(.subheadline)
                                .foregroundStyle(Theme.blue)
                        }
                    }
                }
                HStack(spacing: 6) {
                    if s?.emergency == true { Pill(text: "EMERGENCY", color: Theme.danger) }
                    if s?.encrypted == true { Pill(text: "Encrypted", color: Theme.warn) }
                    if s?.isHolding == true { Pill(text: "Hold", color: Theme.accent) }
                }
                SignalMeter(signal: s?.signal)
            }
        }
        .overlay {
            if s?.emergency == true {
                RoundedRectangle(cornerRadius: 20).stroke(Theme.danger, lineWidth: 2)
            }
        }
    }
}

private struct SignalMeter: View {
    var signal: Signal?

    var body: some View {
        let pct = Double(signal?.pct ?? 0) / 100
        VStack(alignment: .leading, spacing: 4) {
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Theme.border)
                    Capsule().fill(Theme.meterGradient).frame(width: max(0, geo.size.width * pct))
                }
            }
            .frame(height: 6)
            Text("Signal: \(signal?.level ?? "none")")
                .font(.caption)
                .foregroundStyle(Theme.textDim)
        }
        .accessibilityElement(children: .combine)
    }
}

private struct ListenButton: View {
    @Environment(AppState.self) private var app

    var body: some View {
        let live = app.live
        Button { live.toggle() } label: {
            HStack(spacing: 12) {
                Image(systemName: live.isOn ? "stop.fill" : "play.fill").font(.title2)
                VStack(alignment: .leading, spacing: 2) {
                    Text(live.isOn ? "Stop listening" : "Listen").font(.headline)
                    Text(subtitle(live.state)).font(.caption).opacity(0.8)
                }
                Spacer()
                if case .starting = live.state { ProgressView().tint(Theme.onAccent) }
                if case .reconnecting = live.state { ProgressView().tint(Theme.onAccent) }
            }
            .foregroundStyle(Theme.onAccent)
            .padding(16)
            .background(Theme.playGradient, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("listen")
    }

    private func subtitle(_ state: LivePlayer.State) -> String {
        switch state {
        case .stopped: return "Keeps playing with the screen locked"
        case .starting: return "Connecting to the stream…"
        case .playing: return "Live"
        case .reconnecting(let why): return "Reconnecting: \(why)"
        }
    }
}

private struct ControlButton: View {
    var title: String
    var systemImage: String
    var tint: Color = Theme.accent
    var active = false
    var busy = false
    var action: () -> Void
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        Button(action: action) {
            VStack(spacing: 6) {
                ZStack {
                    Image(systemName: systemImage).font(.title3).opacity(busy ? 0 : 1)
                    if busy { ProgressView() }
                }
                Text(title).font(.caption.weight(.semibold))
            }
            .frame(maxWidth: .infinity, minHeight: 64)
            .foregroundStyle(active ? Theme.onAccent : tint)
            .background(active ? AnyShapeStyle(tint) : AnyShapeStyle(tint.opacity(0.12)),
                        in: RoundedRectangle(cornerRadius: 16, style: .continuous))
            .opacity(enabled ? 1 : 0.4)
        }
        .buttonStyle(.plain)
    }
}

private struct RecentCallsCard: View {
    @Environment(AppState.self) private var app

    var body: some View {
        Card {
            VStack(alignment: .leading, spacing: 12) {
                Text("Recent calls").font(.headline).foregroundStyle(Theme.text)
                if app.recentCalls.isEmpty {
                    Text("Calls show up here as they end.").font(.subheadline).foregroundStyle(Theme.textDim)
                } else {
                    ForEach(app.recentCalls.prefix(8)) { call in
                        CallRow(call: call, compact: true)
                        if call.id != app.recentCalls.prefix(8).last?.id { Divider().overlay(Theme.border) }
                    }
                }
            }
        }
    }
}
