import AVFoundation
import MediaPlayer
import Observation
import UIKit

/// Plays the live /stream (one endless MP3) and keeps playing with the screen
/// locked. The server fills the gaps between calls with silence, so to iOS
/// this is always "playing" and the app is never suspended while listening.
///
/// It reconnects on its own when the stream fails, stalls, ends, or falls
/// too far behind live (backoff 1 s doubling to 20 s), and puts the current
/// talkgroup on the lock screen, Control Center and the Dynamic Island's
/// Now Playing, with play/pause, next (skip) and previous (hold).
@MainActor
@Observable
final class LivePlayer {
    enum State: Equatable {
        case stopped
        case starting
        case playing
        case reconnecting(String)
    }

    private(set) var state: State = .stopped
    var isOn: Bool { state != .stopped }

    /// Lock-screen "next track": skip this call. "Previous": hold/release.
    @ObservationIgnored var onSkip: @MainActor () -> Void = {}
    @ObservationIgnored var onHold: @MainActor () -> Void = {}
    @ObservationIgnored var api: APIClient?
    /// A node's own /stream, when Monitor follows a node instead of the
    /// server. The server's LAN password is never sent there.
    @ObservationIgnored var streamOverride: URL?

    @ObservationIgnored private var player: AVPlayer?
    @ObservationIgnored private var observations: [NSKeyValueObservation] = []
    @ObservationIgnored private var tokens: [NSObjectProtocol] = []
    @ObservationIgnored private var retryTask: Task<Void, Never>?
    @ObservationIgnored private var healthTask: Task<Void, Never>?
    @ObservationIgnored private var backoff: Double = 1
    @ObservationIgnored private var waitingSince: Date?
    @ObservationIgnored private var nowPlaying: [String: Any] = [:]
    @ObservationIgnored private var ducked = false

    /// How far behind live we let the buffer get before reconnecting (s).
    static let maxLag: Double = 8
    /// How long the player may sit waiting for data before we reconnect (s).
    static let maxWait: Double = 12

    init() {
        setUpRemoteCommands()
        let nc = NotificationCenter.default
        nc.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] n in
            MainActor.assumeIsolated { self?.handleInterruption(n) }
        }
        nc.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] n in
            MainActor.assumeIsolated { self?.handleRouteChange(n) }
        }
        nc.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.isOn else { return }
                self.activateSession()
                self.connect()
            }
        }
    }

    // MARK: Public controls

    func start() {
        guard api != nil else { return }
        backoff = 1
        activateSession()
        connect()
        updateNowPlayingRate()
    }

    func stop() {
        retryTask?.cancel()
        healthTask?.cancel()
        teardown()
        state = .stopped
        updateNowPlayingRate()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    func toggle() { isOn ? stop() : start() }

    /// Quieten the live audio while a recorded call replays.
    func duck(_ on: Bool) {
        ducked = on
        player?.volume = on ? 0.15 : 1
    }

    // MARK: Connection

    private func activateSession() {
        let s = AVAudioSession.sharedInstance()
        try? s.setCategory(.playback, mode: .spokenAudio, options: [])
        try? s.setActive(true)
    }

    private func connect() {
        guard let api else { return }
        retryTask?.cancel()
        teardown()
        state = state == .playing || state == .stopped ? .starting : state

        let asset = streamOverride.map { AVURLAsset(url: $0) }
            ?? AVURLAsset(url: api.streamURL, options: ["AVURLAssetHTTPHeaderFieldsKey": api.authHeaders])
        let item = AVPlayerItem(asset: asset)
        item.preferredForwardBufferDuration = 1
        let p = AVPlayer(playerItem: item)
        p.automaticallyWaitsToMinimizeStalling = false
        p.volume = ducked ? 0.15 : 1
        player = p

        observations.append(item.observe(\.status, options: [.new]) { [weak self] item, _ in
            let failed = item.status == .failed
            let msg = item.error?.localizedDescription ?? "Stream failed"
            Task { @MainActor in if failed { self?.retry(msg) } }
        })
        observations.append(p.observe(\.timeControlStatus, options: [.new]) { [weak self] p, _ in
            let playing = p.timeControlStatus == .playing
            Task { @MainActor in self?.playerStatusChanged(playing: playing) }
        })
        let nc = NotificationCenter.default
        for name in [AVPlayerItem.failedToPlayToEndTimeNotification, AVPlayerItem.didPlayToEndTimeNotification] {
            tokens.append(nc.addObserver(forName: name, object: item, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.retry("Stream ended") }
            })
        }
        p.play()
        startHealthCheck()
    }

    private func playerStatusChanged(playing: Bool) {
        guard isOn else { return }
        if playing {
            state = .playing
            backoff = 1
            waitingSince = nil
        } else if waitingSince == nil {
            waitingSince = Date()
        }
        updateNowPlayingRate()
    }

    private func retry(_ reason: String) {
        guard isOn else { return }
        teardown()
        state = .reconnecting(reason)
        updateNowPlayingRate()
        let delay = backoff
        backoff = min(backoff * 2, 20)
        retryTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            guard !Task.isCancelled else { return }
            self?.connect()
        }
    }

    /// Every few seconds: reconnect if the player has been stuck waiting, or
    /// if it has drifted too far behind live (a scanner should be live).
    private func startHealthCheck() {
        healthTask?.cancel()
        healthTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 4_000_000_000)
                guard let self, !Task.isCancelled else { return }
                self.checkHealth()
            }
        }
    }

    private func checkHealth() {
        guard isOn, let p = player, let item = p.currentItem else { return }
        if p.timeControlStatus != .playing, let since = waitingSince,
           Date().timeIntervalSince(since) > Self.maxWait {
            retry("No audio from the box")
            return
        }
        let now = item.currentTime().seconds
        let ahead = item.loadedTimeRanges.map { $0.timeRangeValue }
            .map { ($0.start + $0.duration).seconds }.max() ?? now
        if ahead - now > Self.maxLag {
            // Too much buffered: we're behind live. Start fresh at the live edge.
            connect()
        }
    }

    private func teardown() {
        observations.forEach { $0.invalidate() }
        observations.removeAll()
        tokens.forEach { NotificationCenter.default.removeObserver($0) }
        tokens.removeAll()
        player?.pause()
        player?.replaceCurrentItem(with: nil)
        player = nil
        waitingSince = nil
    }

    // MARK: Interruptions (phone calls, Siri, alarms) and route changes

    private func handleInterruption(_ n: Notification) {
        guard let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
        if type == .ended, isOn {
            // Reconnect rather than resume: the old buffer is stale.
            activateSession()
            connect()
        }
    }

    private func handleRouteChange(_ n: Notification) {
        guard let raw = n.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
              let reason = AVAudioSession.RouteChangeReason(rawValue: raw) else { return }
        // Headphones pulled out: stop rather than blast the speaker (iOS norm).
        if reason == .oldDeviceUnavailable, isOn { stop() }
    }

    // MARK: Now Playing (lock screen, Control Center, Dynamic Island)

    func updateNowPlaying(status: RadioStatus?, connected: Bool) {
        var info: [String: Any] = [
            MPNowPlayingInfoPropertyIsLiveStream: true,
            MPNowPlayingInfoPropertyMediaType: MPNowPlayingInfoMediaType.audio.rawValue,
        ]
        if let status, status.callActive {
            var title = status.talkgroupName
            if status.emergency { title = "🚨 " + title }
            info[MPMediaItemPropertyTitle] = title
            info[MPMediaItemPropertyArtist] = status.unitName.isEmpty ? status.system : status.unitName
        } else {
            info[MPMediaItemPropertyTitle] = !connected ? "Not connected" : (status?.isHolding == true ? "Holding" : "Scanning")
            info[MPMediaItemPropertyArtist] = status?.system ?? "Squelch"
        }
        info[MPMediaItemPropertyAlbumTitle] = status?.isHolding == true ? "Hold on" : "Squelch"
        if let image = UIImage(named: "NowPlayingArt") {
            info[MPMediaItemPropertyArtwork] = MPMediaItemArtwork(boundsSize: image.size) { _ in image }
        }
        nowPlaying = info
        updateNowPlayingRate()
    }

    private func updateNowPlayingRate() {
        guard isOn || !nowPlaying.isEmpty else { return }
        var info = nowPlaying
        info[MPNowPlayingInfoPropertyPlaybackRate] = state == .playing ? 1.0 : 0.0
        MPNowPlayingInfoCenter.default().nowPlayingInfo = isOn ? info : nil
    }

    private func setUpRemoteCommands() {
        let c = MPRemoteCommandCenter.shared()
        c.playCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.start() }
            return .success
        }
        c.pauseCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.stop() }
            return .success
        }
        c.stopCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.stop() }
            return .success
        }
        c.togglePlayPauseCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.toggle() }
            return .success
        }
        c.nextTrackCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.onSkip() }
            return .success
        }
        c.previousTrackCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.onHold() }
            return .success
        }
        c.seekForwardCommand.isEnabled = false
        c.seekBackwardCommand.isEnabled = false
        c.changePlaybackPositionCommand.isEnabled = false
    }
}
