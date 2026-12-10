# Squelch for iPhone and iPad

A native SwiftUI client for the Squelch server. Phase 1: Monitor with
lock-screen audio (keeps playing with the screen locked, Now Playing on the
lock screen and in Control Center: play/pause, next = skip, previous =
hold), Calls with search and replay, and the full web UI in a tab for
everything else. It talks to the same server as the web UI; no server
changes are needed.

Scope and later phases: project notes `native-app/scope.md`.

## Install on your iPhone from a Mac (free Apple ID)

One time:
1. `brew install xcodegen`
2. In Xcode > Settings > Accounts, sign in with your Apple ID.
3. `cp ios/Config/Local.xcconfig.example ios/Config/Local.xcconfig` and put
   your Team ID in it (Xcode > Settings > Accounts > your Apple ID > Personal
   Team). If Xcode says the bundle ID is taken, change it there too.
4. On the iPhone: Settings > Privacy & Security > Developer Mode > On
   (it restarts).

Each time:
```
cd ios && xcodegen && open Squelch.xcodeproj
```
Plug in the phone (or pick it over Wi-Fi), choose it as the run
destination, press Run. The first time, trust the developer on the phone:
Settings > General > VPN & Device Management.

With a free Apple ID the app stops opening after 7 days; press Run again.
Push notifications need the paid developer account (phase 2).

## Using it

First launch asks for the box's address: the Tailscale name you open in
Safari (e.g. `gobox.tail1234.ts.net`). Tailscale must be on. In LAN mode
enter the box's IP and the LAN password instead.

## Code

- `project.yml`: XcodeGen spec (the .xcodeproj is generated, not committed).
- `Squelch/Net`: REST client and the /ws live feed.
- `Squelch/Audio`: live stream player (background audio, Now Playing,
  reconnects) and call replay.
- `Squelch/Views`: SwiftUI screens, styled like the web UI's Midnight Teal.
- Tests: `SquelchTests` (decoding, URLs); `SquelchUITests` launches with
  `-demo` canned data and saves screenshots.

Build and test from the command line:
```
cd ios && xcodegen
xcodebuild test -project Squelch.xcodeproj -scheme Squelch \
  -destination 'platform=iOS Simulator,name=iPhone 16' CODE_SIGNING_ALLOWED=NO
```
