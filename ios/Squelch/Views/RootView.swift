import SwiftUI

struct RootView: View {
    @Environment(AppState.self) private var app

    var body: some View {
        Group {
            if app.profile == nil {
                NavigationStack { ConnectView() }
            } else {
                MainTabs()
            }
        }
        .background(Theme.bg.ignoresSafeArea())
    }
}

/// Tab bar on a phone (and the Fold closed); on iOS 18+ the iPad and the
/// open Fold can switch it to a sidebar.
struct MainTabs: View {
    enum Tab: Hashable { case monitor, calls, web }
    @State private var selection: Tab = .monitor

    var body: some View {
        if #available(iOS 18.0, *) {
            TabView(selection: $selection) {
                SwiftUI.Tab("Monitor", systemImage: "dot.radiowaves.left.and.right", value: Tab.monitor) {
                    NavigationStack { MonitorView() }
                }
                SwiftUI.Tab("Calls", systemImage: "list.bullet.rectangle", value: Tab.calls) {
                    NavigationStack { CallsView() }
                }
                SwiftUI.Tab("Web UI", systemImage: "safari", value: Tab.web) {
                    NavigationStack { WebUIView() }
                }
            }
            .tabViewStyle(.sidebarAdaptable)
        } else {
            TabView(selection: $selection) {
                NavigationStack { MonitorView() }
                    .tabItem { Label("Monitor", systemImage: "dot.radiowaves.left.and.right") }
                    .tag(Tab.monitor)
                NavigationStack { CallsView() }
                    .tabItem { Label("Calls", systemImage: "list.bullet.rectangle") }
                    .tag(Tab.calls)
                NavigationStack { WebUIView() }
                    .tabItem { Label("Web UI", systemImage: "safari") }
                    .tag(Tab.web)
            }
        }
    }
}
