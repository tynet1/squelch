import SwiftUI
import WebKit

/// The full web UI (Learn, systems, talkgroups, settings, incidents) inside
/// the app, for everything the native screens don't cover yet.
struct WebUIView: View {
    @Environment(AppState.self) private var app
    @State private var reloadToken = 0

    var body: some View {
        Group {
            if let url = app.profile?.url, !app.demo {
                // .id: another server gets a fresh WKWebView, so nothing of
                // the old one (page, back/forward history) carries over.
                WebView(url: url, reloadToken: reloadToken)
                    .id(url)
                    .ignoresSafeArea(edges: .bottom)
            } else {
                ContentUnavailableView("Web UI", systemImage: "safari",
                                       description: Text("The full Squelch web UI opens here."))
            }
        }
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("Web UI")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { reloadToken += 1 } label: { Image(systemName: "arrow.clockwise") }
                    .accessibilityLabel("Reload")
            }
        }
    }
}

private struct WebView: UIViewRepresentable {
    var url: URL
    var reloadToken: Int

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        let view = WKWebView(frame: .zero, configuration: config)
        view.isOpaque = false
        view.backgroundColor = UIColor(Theme.bg)
        view.allowsBackForwardNavigationGestures = true
        view.load(URLRequest(url: url))
        context.coordinator.token = reloadToken
        context.coordinator.origin = ServerProfile.origin(of: url)
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        if context.coordinator.origin != ServerProfile.origin(of: url) {
            // Belt and braces for .id: never stay on another server's page.
            context.coordinator.origin = ServerProfile.origin(of: url)
            view.load(URLRequest(url: url))
        } else if context.coordinator.token != reloadToken {
            context.coordinator.token = reloadToken
            view.reload()
        }
    }

    final class Coordinator {
        var token = 0
        var origin = ""
    }
}
