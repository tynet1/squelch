import AVFoundation
import Observation

/// Replays one recorded call (GET /api/calls/{id}/audio). While it plays the
/// live audio is turned down, not stopped, so you don't miss what's next.
@MainActor
@Observable
final class CallPlayer {
    private(set) var playingID: Int?
    private(set) var progress: Double = 0     // 0...1

    @ObservationIgnored var onActive: @MainActor (Bool) -> Void = { _ in }
    @ObservationIgnored private var player: AVPlayer?
    @ObservationIgnored private var endTokens: [NSObjectProtocol] = []
    @ObservationIgnored private var statusObservation: NSKeyValueObservation?
    @ObservationIgnored private var timeToken: Any?
    /// Why the last replay ended early, if it failed.
    private(set) var failure: String?

    func toggle(_ call: Call, api: APIClient) {
        if playingID == call.id {
            stop()
        } else {
            play(call, api: api)
        }
    }

    func play(_ call: Call, api: APIClient) {
        stop()
        try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .spokenAudio)
        try? AVAudioSession.sharedInstance().setActive(true)
        let asset = AVURLAsset(url: api.callAudioURL(call.id),
                               options: ["AVURLAssetHTTPHeaderFieldsKey": api.authHeaders])
        let item = AVPlayerItem(asset: asset)
        let p = AVPlayer(playerItem: item)
        player = p
        playingID = call.id
        progress = 0
        let duration = max(call.duration, 0.1)
        timeToken = p.addPeriodicTimeObserver(forInterval: CMTime(seconds: 0.2, preferredTimescale: 600),
                                              queue: .main) { [weak self] t in
            MainActor.assumeIsolated { self?.progress = min(t.seconds / duration, 1) }
        }
        // Finished, failed midway, or never loaded (missing audio): each one
        // ends the replay, which also brings the live audio back up.
        let nc = NotificationCenter.default
        endTokens.append(nc.addObserver(forName: AVPlayerItem.didPlayToEndTimeNotification,
                                        object: item, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.stop() }
        })
        endTokens.append(nc.addObserver(forName: AVPlayerItem.failedToPlayToEndTimeNotification,
                                        object: item, queue: .main) { [weak self] n in
            let err = n.userInfo?[AVPlayerItemFailedToPlayToEndTimeErrorKey] as? Error
            MainActor.assumeIsolated { self?.fail(err?.localizedDescription ?? "Replay stopped") }
        })
        let id = call.id
        statusObservation = item.observe(\.status, options: [.new]) { [weak self] item, _ in
            guard item.status == .failed else { return }
            let msg = item.error?.localizedDescription ?? "Couldn't load the recording"
            Task { @MainActor in
                if self?.playingID == id { self?.fail(msg) }
            }
        }
        failure = nil
        onActive(true)
        p.play()
    }

    private func fail(_ message: String) {
        stop()
        failure = message
    }

    func stop() {
        if let timeToken { player?.removeTimeObserver(timeToken) }
        for t in endTokens { NotificationCenter.default.removeObserver(t) }
        timeToken = nil
        endTokens = []
        statusObservation?.invalidate()
        statusObservation = nil
        player?.pause()
        player = nil
        if playingID != nil {
            playingID = nil
            progress = 0
            onActive(false)
        }
    }
}
