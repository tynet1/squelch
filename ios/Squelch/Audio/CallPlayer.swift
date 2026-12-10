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
    @ObservationIgnored private var endToken: NSObjectProtocol?
    @ObservationIgnored private var timeToken: Any?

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
        endToken = NotificationCenter.default.addObserver(forName: AVPlayerItem.didPlayToEndTimeNotification,
                                                          object: item, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.stop() }
        }
        onActive(true)
        p.play()
    }

    func stop() {
        if let timeToken { player?.removeTimeObserver(timeToken) }
        if let endToken { NotificationCenter.default.removeObserver(endToken) }
        timeToken = nil
        endToken = nil
        player?.pause()
        player = nil
        if playingID != nil {
            playingID = nil
            progress = 0
            onActive(false)
        }
    }
}
