import SwiftUI

/// Where's the box? Shown on first launch, and from the gear on Monitor.
struct ConnectView: View {
    @Environment(AppState.self) private var app
    @Environment(\.dismiss) private var dismiss
    var isSheet = false

    @State private var address = ""
    @State private var password = ""
    @State private var checking = false
    @State private var error: String?
    @State private var confirmForget = false
    /// The password the app filled in, and the server it belongs to. It is
    /// cleared when the address moves to another server, and never sent there.
    @State private var filledIn: (origin: String, password: String)?

    var body: some View {
        Form {
            Section {
                TextField("gobox.tail1234.ts.net", text: $address)
                    .textContentType(.URL)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .accessibilityIdentifier("server-address")
            } header: {
                Text("Squelch address")
            } footer: {
                Text("Your box's Tailscale name, the same address you open in Safari. Tailscale needs to be on. For the go box's own Wi-Fi (LAN mode), enter its IP address instead.")
            }

            Section {
                SecureField("Only for LAN mode", text: $password)
                    .textContentType(.password)
            } header: {
                Text("LAN password")
            } footer: {
                Text("Leave empty over Tailscale. Kept in the iPhone's Keychain.")
            }

            if let error {
                Section {
                    Label(error, systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(Theme.danger)
                }
            }

            Section {
                Button {
                    Task { await connect() }
                } label: {
                    HStack {
                        Text(app.profile == nil ? "Connect" : "Save")
                        Spacer()
                        if checking { ProgressView() }
                    }
                }
                .disabled(checking || address.trimmingCharacters(in: .whitespaces).isEmpty)
                .accessibilityIdentifier("connect")
            }

            if app.profile != nil {
                Section {
                    Button("Forget this server", role: .destructive) { confirmForget = true }
                }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg)
        .navigationTitle(app.profile == nil ? "Connect to Squelch" : "Server")
        .toolbar {
            if isSheet {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
            }
        }
        .confirmationDialog("Forget this server?", isPresented: $confirmForget, titleVisibility: .visible) {
            Button("Forget", role: .destructive) {
                app.forgetServer()
                dismiss()
            }
        }
        .onAppear {
            if let p = app.profile {
                address = p.url.absoluteString
                password = p.lanPassword
                filledIn = (p.origin, p.lanPassword)
            }
        }
        .onChange(of: address) { _, new in addressChanged(new) }
    }

    /// Another server: swap a filled-in password for that server's own
    /// (usually none). A password you typed yourself is left alone.
    private func addressChanged(_ text: String) {
        guard let url = ServerProfile.normalizedURL(from: text) else { return }
        let origin = ServerProfile.origin(of: url)
        guard let f = filledIn, f.origin != origin, password == f.password else { return }
        let saved = ServerProfile.savedPassword(for: url)
        password = saved
        filledIn = (origin, saved)
    }

    private func connect() async {
        error = nil
        guard let url = ServerProfile.normalizedURL(from: address) else {
            error = "That doesn't look like an address."
            return
        }
        let profile = ServerProfile(url: url, lanPassword:
            ServerProfile.credential(typed: password, filledIn: filledIn, for: url))
        checking = true
        defer { checking = false }
        do {
            _ = try await APIClient(profile: profile).checkConnection()
            app.use(profile)
            if isSheet { dismiss() }
        } catch let e as APIError {
            error = e.detail
        } catch {
            self.error = "Couldn't reach \(url.host ?? "the box"). Is Tailscale on? (\(error.localizedDescription))"
        }
    }
}
