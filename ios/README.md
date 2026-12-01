# Ripper Pipeline – iPhone app

A native SwiftUI app for the pipeline: Home (now ripping / encoding, pipeline, health),
Ripping (countdown, Start now, Main Feature, Extras mode, Abandon, title check),
Encoding (progress, queue, requeue failed), More (the full web app, signed in), Settings.

## Build it (free Apple ID)
1. Install **Xcode** from the Mac App Store.
2. Xcode → File → New → Project → iOS **App**. Product name `Ripper`, Interface **SwiftUI**,
   Language **Swift**. Untick tests.
3. Delete the template's `ContentView.swift`, and replace everything in `RipperApp.swift`
   with this folder's `RipperApp.swift`.
4. Target **Ripper** → General → Minimum Deployments: **iOS 17.0**.
5. Target → **Info** tab → add:
   - `App Transport Security Settings` (dictionary) → `Allow Arbitrary Loads` = YES
     (the Ripper is plain http on your network)
   - `Privacy - Local Network Usage Description` = `Talks to the Ripper on your network`
6. Target → **Signing & Capabilities** → Team: your Apple ID (Personal Team).
7. Plug in the iPhone, turn on Settings → Privacy & Security → **Developer Mode**, pick the phone
   as the run destination, press ▶.
8. First launch: Settings → General → VPN & Device Management → trust your developer profile.

Free signing lasts 7 days – press ▶ again (or use AltStore) to renew. Data is kept.
