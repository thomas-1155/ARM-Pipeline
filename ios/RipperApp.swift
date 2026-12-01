// Ripper Pipeline – native iPhone app for the Ripper's pipeline app.
// One file: replace the template's <Name>App.swift and ContentView.swift with this.
// Talks to the same API the web app uses (http://10.10.1.77:8090 at home).

import SwiftUI
import Combine
import WebKit
import Security

// MARK: - Loose JSON helpers (the API is a moving target, so read it forgivingly)

typealias J = [String: Any]
extension Dictionary where Key == String, Value == Any {
    func s(_ k: String) -> String? { if let v = self[k] as? String { return v }; if let n = self[k] as? NSNumber { return n.stringValue }; return nil }
    func d(_ k: String) -> Double? { if let n = self[k] as? NSNumber { return n.doubleValue }; if let v = self[k] as? String { return Double(v) }; return nil }
    func i(_ k: String) -> Int? { d(k).map { Int($0) } }
    func b(_ k: String) -> Bool { (self[k] as? Bool) ?? ((self[k] as? NSNumber)?.boolValue ?? false) }
    func o(_ k: String) -> J? { self[k] as? J }
    func a(_ k: String) -> [J] { (self[k] as? [J]) ?? [] }
}

func hms(_ sec: Double?) -> String {
    let s = Int(max(0, sec ?? 0))
    return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s % 3600 / 60, s % 60) : String(format: "%d:%02d", s / 60, s % 60)
}
func baseName(_ p: String?) -> String { (p ?? "").split(separator: "/").last.map(String.init) ?? "" }

// MARK: - Keychain (the app password never sits in plain settings)

enum Keychain {
    static let service = "RipperPipeline"
    static func save(_ value: String) {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service]
        SecItemDelete(q as CFDictionary)
        var add = q; add[kSecValueData as String] = Data(value.utf8)
        SecItemAdd(add as CFDictionary, nil)
    }
    static func load() -> String? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecReturnData as String: true, kSecMatchLimit as String: kSecMatchLimitOne]
        var out: AnyObject?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        return String(data: d, encoding: .utf8)
    }
}

// MARK: - API client

enum APIError: LocalizedError {
    case login, http(Int, String), bad
    var errorDescription: String? {
        switch self {
        case .login: return "Wrong password, or too many tries – wait 10 minutes."
        case .http(let c, let m): return m.isEmpty ? "Server error \(c)" : m
        case .bad: return "Unexpected answer from the Ripper"
        }
    }
}

@MainActor
final class API: ObservableObject {
    @AppStorage("server") var server = "http://10.10.1.77:8090"
    @Published var loggedIn = false
    @Published var status: J = [:]
    @Published var lastError: String?
    @Published var updated: Date?
    private var timer: Timer?

    var baseURL: URL? { URL(string: server.trimmingCharacters(in: .whitespaces).trimmingCharacters(in: CharacterSet(charactersIn: "/"))) }

    func login(password: String) async throws {
        guard let base = baseURL else { throw APIError.bad }
        var req = URLRequest(url: base.appendingPathComponent("login"))
        req.httpMethod = "POST"
        req.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        let enc = password.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        req.httpBody = "password=\(enc)".data(using: .utf8)
        let (_, resp) = try await URLSession.shared.data(for: req)   // follows the redirect, keeps the cookie
        guard let url = resp.url, !url.path.hasPrefix("/login") else { throw APIError.login }
        Keychain.save(password)
        loggedIn = true
        await refresh()
    }

    func autoLogin() async {
        if let pw = Keychain.load(), !pw.isEmpty { try? await login(password: pw) }
    }

    func get(_ path: String) async throws -> J {
        guard let url = URL(string: path, relativeTo: baseURL) else { throw APIError.bad }
        let (data, resp) = try await URLSession.shared.data(from: url)
        return try handle(data, resp)
    }

    @discardableResult
    func post(_ path: String, _ body: J = [:]) async throws -> J {
        guard let url = URL(string: path, relativeTo: baseURL) else { throw APIError.bad }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let out = try handle(data, resp)
        await refresh()
        return out
    }

    private func handle(_ data: Data, _ resp: URLResponse) throws -> J {
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? J ?? [:]
        if code == 401 {
            loggedIn = false
            throw APIError.login
        }
        if code >= 400 { throw APIError.http(code, obj.s("error") ?? "") }
        return obj
    }

    func refresh() async {
        guard loggedIn else { return }
        do {
            status = try await get("/api/status")
            updated = Date()
            lastError = nil
        } catch APIError.login {
            await autoLogin()          // session expired – sign in again with the saved password
        } catch {
            if loggedIn { lastError = error.localizedDescription }
        }
    }

    func startPolling() {
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            Task { await self?.refresh() }
        }
    }
    func stopPolling() { timer?.invalidate(); timer = nil }

    func logout() {
        HTTPCookieStorage.shared.cookies?.forEach { HTTPCookieStorage.shared.deleteCookie($0) }
        Keychain.save("")
        loggedIn = false
        status = [:]
    }

    // convenience views of the status payload
    var activeJob: J? { (status.o("arm")?.a("jobs") ?? []).first { $0.b("active") } }
    var worker: J? { let w = status.o("tdarr")?.a("workers") ?? []; return w.first { $0["percentage"] != nil } ?? w.first }
    var alerts: [J] { status.a("alerts") }
    func stage(_ key: String) -> J? { status.a("stages").first { $0.s("key") == key } }
}

// MARK: - App

@main
struct RipperApp: App {
    @StateObject private var api = API()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            Group {
                if api.loggedIn { MainTabs() } else { LoginView() }
            }
            .environmentObject(api)
            .preferredColorScheme(.dark)
            .task { await api.autoLogin() }
            .onChange(of: phase) { _, p in
                if p == .active { api.startPolling(); Task { await api.refresh() } } else { api.stopPolling() }
            }
        }
    }
}

struct MainTabs: View {
    @EnvironmentObject var api: API
    var body: some View {
        TabView {
            OverviewView().tabItem { Label("Home", systemImage: "house.fill") }
            ARMView().tabItem { Label("Ripping", systemImage: "opticaldisc") }
            TdarrView().tabItem { Label("Encoding", systemImage: "film.stack") }
            WebTab().tabItem { Label("More", systemImage: "square.grid.2x2") }
            SettingsView().tabItem { Label("Settings", systemImage: "gearshape") }
        }
        .onAppear { api.startPolling() }
    }
}

// MARK: - Login

struct LoginView: View {
    @EnvironmentObject var api: API
    @State private var password = ""
    @State private var busy = false
    @State private var error: String?
    var body: some View {
        NavigationStack {
            Form {
                Section("Ripper") {
                    TextField("Server", text: $api.server).keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField("App password", text: $password)
                }
                if let error { Section { Text(error).foregroundStyle(.red) } }
                Section {
                    Button { Task { await go() } } label: { busy ? AnyView(ProgressView()) : AnyView(Text("Sign in").bold()) }
                        .disabled(password.isEmpty || busy)
                } footer: { Text("At home use http://10.10.1.77:8090. Away from home you'll need the remote address once it's set up.") }
            }
            .navigationTitle("Ripper Pipeline")
        }
    }
    func go() async {
        busy = true; defer { busy = false }
        do { try await api.login(password: password); error = nil } catch { self.error = error.localizedDescription }
    }
}

// MARK: - Shared bits

struct Poster: View {
    let url: String?
    var body: some View {
        Group {
            if let u = url, let url = URL(string: u), u.hasPrefix("http") {
                AsyncImage(url: url) { img in img.resizable().scaledToFill() } placeholder: { Color.gray.opacity(0.2) }
            } else {
                ZStack { Color.gray.opacity(0.2); Image(systemName: "film").foregroundStyle(.secondary) }
            }
        }
        .frame(width: 70, height: 105).clipShape(RoundedRectangle(cornerRadius: 8))
    }
}

struct Ring: View {
    let pct: Double; var color: Color = .blue
    var body: some View {
        ZStack {
            Circle().stroke(Color.white.opacity(0.12), lineWidth: 6)
            Circle().trim(from: 0, to: max(0, min(1, pct / 100))).stroke(color, style: StrokeStyle(lineWidth: 6, lineCap: .round))
                .rotationEffect(.degrees(-90)).animation(.easeInOut, value: pct)
            Text("\(Int(pct))%").font(.system(size: 15, weight: .bold))
        }.frame(width: 64, height: 64)
    }
}

struct Chip: View {
    let text: String
    var body: some View {
        Text(text).font(.caption2).padding(.horizontal, 8).padding(.vertical, 3)
            .background(Color.white.opacity(0.08)).clipShape(Capsule())
    }
}

/// Poster lookups via the server's TMDb proxy, cached for the session.
@MainActor final class Posters: ObservableObject {
    static let shared = Posters()
    @Published var cache: [String: String] = [:]
    private var asked = Set<String>()
    func poster(_ api: API, title: String, year: String?, kind: String) -> String? {
        let key = "\(kind)|\(title)|\(year ?? "")"
        if let c = cache[key] { return c }
        if !asked.contains(key) {
            asked.insert(key)
            Task {
                let q = "title=\(title.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? "")&year=\(year ?? "")&kind=\(kind)"
                if let r = try? await api.get("/api/poster?\(q)"), let p = r.s("poster") { cache[key] = p }
            }
        }
        return nil
    }
}

func titleOf(_ path: String?) -> (title: String, year: String?, kind: String, sub: String) {
    let p = path ?? ""
    if let m = p.range(of: #"/([^/]+?) \((\d{4})\)/Season (\d+)/([^/]+)$"#, options: .regularExpression) {
        let parts = String(p[m]).split(separator: "/").map(String.init)
        let show = parts[0].replacingOccurrences(of: #" \(\d{4}\)$"#, with: "", options: .regularExpression)
        let year = parts[0].range(of: #"\d{4}"#, options: .regularExpression).map { String(parts[0][$0]) }
        return (show, year, "tv", parts.count > 1 ? parts[1] : "")
    }
    if let m = p.range(of: #"/([^/]+?) \((\d{4})\)/[^/]+$"#, options: .regularExpression) {
        let folder = String(p[m]).split(separator: "/").first.map(String.init) ?? ""
        let year = folder.range(of: #"\(\d{4}\)"#, options: .regularExpression).map { String(folder[$0]).trimmingCharacters(in: CharacterSet(charactersIn: "()")) }
        let t = folder.replacingOccurrences(of: #" \(\d{4}\)$"#, with: "", options: .regularExpression).replacingOccurrences(of: "-", with: " ")
        return (t, year, "movie", p.contains("2160p") ? "4K" : "1080p")
    }
    return (baseName(p), nil, "", "")
}

struct ErrorBanner: View {
    @EnvironmentObject var api: API
    var body: some View {
        if let e = api.lastError {
            Label(e, systemImage: "wifi.exclamationmark").font(.footnote).foregroundStyle(.orange)
                .padding(10).frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.1)).clipShape(RoundedRectangle(cornerRadius: 10))
        }
    }
}

// MARK: - Home

struct OverviewView: View {
    @EnvironmentObject var api: API
    @ObservedObject var posters = Posters.shared
    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    ErrorBanner()
                    Text(headline).font(.title2.bold())
                    ForEach(Array(api.alerts.enumerated()), id: \.offset) { _, a in
                        Text(a.s("text") ?? "").font(.footnote).padding(10).frame(maxWidth: .infinity, alignment: .leading)
                            .background((a.s("level") == "error" ? Color.red : a.s("level") == "warn" ? Color.orange : Color.blue).opacity(0.12))
                            .clipShape(RoundedRectangle(cornerRadius: 10))
                    }
                    ripCard
                    encodeCard
                    pipeline
                    health
                }.padding()
            }
            .refreshable { await api.refresh() }
            .navigationTitle("Ripper")
            .toolbar { if let u = api.updated { ToolbarItem(placement: .topBarTrailing) { Text(u, style: .time).font(.caption).foregroundStyle(.secondary) } } }
        }
    }

    var headline: String {
        let n = api.alerts.count
        if n > 0 { return "\(n) thing\(n == 1 ? "" : "s") need\(n == 1 ? "s" : "") you" }
        var busy: [String] = []
        if api.activeJob != nil { busy.append("ripping") }
        if api.worker != nil { busy.append("encoding") }
        return busy.isEmpty ? "All quiet" : "Busy " + busy.joined(separator: " and ")
    }

    @ViewBuilder var ripCard: some View {
        if let j = api.activeJob {
            let waiting = (j.s("status") ?? "").lowercased().contains("wait")
            let title = (j.s("title") ?? "").replacingOccurrences(of: "-", with: " ")
            let poster = (j.s("poster_url")?.hasPrefix("http") == true) ? j.s("poster_url") :
                posters.poster(api, title: title, year: j.s("year"), kind: j.s("video_type") == "series" ? "tv" : "movie")
            HStack(alignment: .top, spacing: 12) {
                Poster(url: poster)
                VStack(alignment: .leading, spacing: 6) {
                    Text(waiting ? "DISC IN – WAITING" : "RIPPING").font(.caption.bold()).foregroundStyle(waiting ? .orange : .blue)
                    HStack(alignment: .firstTextBaseline, spacing: 4) { Text(title).font(.headline); Text(j.s("year") ?? "").foregroundStyle(.secondary) }
                    if waiting, let until = j.d("wait_until") {
                        Text(timerInterval: Date()...Date(timeIntervalSince1970: max(until, Date().timeIntervalSince1970 + 1)), countsDown: true)
                            .font(.title3.monospacedDigit().bold())
                        Text("Controls are on the Ripping tab").font(.caption).foregroundStyle(.secondary)
                    } else if let t = j.o("progress")?.s("task") {
                        Text(t).font(.caption).foregroundStyle(.secondary)
                    }
                    if let pc = j.o("precheck"), pc.b("wrong") {
                        Text("⚠️ ARM would rip the wrong title – see Ripping tab").font(.caption).foregroundStyle(.red)
                    }
                }
                Spacer()
                if !waiting, let pct = j.o("progress")?.d("overall") { Ring(pct: pct) }
            }
            .padding().background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 16))
        } else {
            Label(trayText, systemImage: "opticaldisc").foregroundStyle(.secondary)
                .padding().frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 16))
        }
    }
    var trayText: String {
        switch api.status.i("tray") { case 1: return "Drive empty – pop a disc in"; case 2: return "Tray is open"; case 3: return "Drive is reading…"; case 4: return "Disc loaded"; default: return "Drive idle" }
    }

    @ViewBuilder var encodeCard: some View {
        let td = api.status.o("tdarr") ?? [:]
        let queue = td.a("queue").count
        if let w = api.worker {
            let t = titleOf(w.s("output").map { "/" + $0 } ?? w.s("file"))
            HStack(alignment: .top, spacing: 12) {
                Poster(url: posters.poster(api, title: t.title, year: t.year, kind: t.kind))
                VStack(alignment: .leading, spacing: 6) {
                    Text("ENCODING").font(.caption.bold()).foregroundStyle(.green)
                    HStack(alignment: .firstTextBaseline, spacing: 4) { Text(t.title).font(.headline); Text(t.year ?? "").foregroundStyle(.secondary) }
                    Text(t.sub).font(.caption).foregroundStyle(.secondary)
                    HStack {
                        if let f = w.s("fps") { Chip(text: "\(f) fps") }
                        if let e = w.s("eta") { Chip(text: "⏱ \(e)") }
                        if queue > 0 { Chip(text: "\(queue) queued") }
                    }
                    if let fin = td.o("eta")?.d("finish"), queue > 0 {
                        Text("All done \(Date(timeIntervalSince1970: fin).formatted(date: .omitted, time: .shortened))").font(.caption2).foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Ring(pct: w.d("percentage") ?? 0, color: .green)
            }
            .padding().background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 16))
        } else {
            Label(queue > 0 ? "\(queue) waiting to encode" : "Encoder idle", systemImage: "film.stack").foregroundStyle(.secondary)
                .padding().frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 16))
        }
    }

    var pipeline: some View {
        let un = api.stage("unmatched")?.i("count") ?? 0
        let inbox = (api.stage("tvinbox")?.i("count") ?? 0) + (api.stage("work")?.i("count") ?? 0)
        let q = api.status.o("tdarr")?.a("queue").count ?? 0
        return HStack {
            step("opticaldisc", "Rip", api.stage("rip")?.i("count") ?? 0)
            step("tv", "Match TV", inbox, warn: un > 0)
            step("film", "Encode", q)
            step("exclamationmark.triangle", "Needs you", un, warn: un > 0)
        }
    }
    func step(_ icon: String, _ label: String, _ n: Int, warn: Bool = false) -> some View {
        VStack(spacing: 4) {
            Image(systemName: icon).font(.title3).foregroundStyle(warn ? .orange : .blue)
            Text("\(n)").font(.title3.bold())
            Text(label).font(.caption2).foregroundStyle(.secondary)
        }.frame(maxWidth: .infinity).padding(.vertical, 10)
            .background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 12))
    }

    var health: some View {
        let h = api.status.o("health") ?? [:]
        let scratch = h.o("scratch") ?? [:], nas = h.o("nas") ?? [:]
        return VStack(alignment: .leading, spacing: 8) {
            Text("RIPPER HEALTH").font(.caption.bold()).foregroundStyle(.secondary)
            gauge("Scratch SSD", scratch)
            gauge("NAS", nas)
            HStack {
                if let t = h.d("cpu_temp") { Chip(text: "CPU \(Int(t)) °C") }
                if let l = (h["load"] as? [Any])?.first { Chip(text: "Load \(l)") }
            }
        }.padding().background(Color.white.opacity(0.05)).clipShape(RoundedRectangle(cornerRadius: 16))
    }
    func gauge(_ label: String, _ d: J) -> some View {
        let used = d.d("used_pct") ?? 0
        return VStack(alignment: .leading, spacing: 3) {
            HStack { Text(label).font(.caption); Spacer(); Text("\(Int((d.d("free") ?? 0) / 1e9)) GB free").font(.caption).foregroundStyle(.secondary) }
            ProgressView(value: used, total: 100).tint(used > 90 ? .red : used > 80 ? .orange : .blue)
        }
    }
}

// MARK: - Ripping (ARM)

struct ARMView: View {
    @EnvironmentObject var api: API
    @State private var message: String?
    @State private var confirmAbandon = false
    @State private var confirmExtras = false

    var body: some View {
        NavigationStack {
            List {
                if let j = api.activeJob {
                    let st = (j.s("status") ?? "").lowercased()
                    let waiting = st.contains("wait")
                    let id = j.i("job_id") ?? 0
                    Section {
                        VStack(alignment: .leading, spacing: 4) {
                            Text((j.s("title") ?? "").replacingOccurrences(of: "-", with: " ")).font(.headline)
                            Text("\(j.s("year") ?? "") · \(j.s("video_type") ?? "") · \(j.s("disctype") ?? "") · #\(id)").font(.caption).foregroundStyle(.secondary)
                        }
                        if waiting, let until = j.d("wait_until") {
                            HStack { Text("Ripping starts in"); Spacer()
                                Text(timerInterval: Date()...Date(timeIntervalSince1970: max(until, Date().timeIntervalSince1970 + 1)), countsDown: true).monospacedDigit().bold() }
                        } else if let pct = j.o("progress")?.d("overall") {
                            ProgressView(value: pct, total: 100) { Text(j.o("progress")?.s("task") ?? "Ripping").font(.caption) }
                        }
                        if let dup = j.o("duplicate") { Label("Already in your library: \(dup.s("folder") ?? "")", systemImage: "exclamationmark.circle").foregroundStyle(.orange).font(.footnote) }
                        if let x = j.s("extras") { Label("Extras mode: \(x)", systemImage: "film.stack").foregroundStyle(.blue).font(.footnote) }
                    }
                    if let pc = j.o("precheck") { precheck(pc, id: id) }
                    if waiting {
                        Section("Before it starts") {
                            Toggle("Main feature only", isOn: Binding(get: { j.b("mainfeature") },
                                                                     set: { v in run { try await api.post("/api/arm/mainfeature", ["job_id": id, "value": v]) } }))
                            if j.s("extras") == nil && j.s("video_type") != "series" {
                                Button("🎞 Extras mode") { confirmExtras = true }
                            }
                            Button("▶ Start rip now") { run { try await api.post("/api/arm/start", ["job_id": id]); message = "Starting – ARM picks it up within ~5 s" } }
                        }
                    }
                    Section { Button("Abandon & eject", role: .destructive) { confirmAbandon = true } }
                        .confirmationDialog("Stop this rip and eject the disc?", isPresented: $confirmAbandon, titleVisibility: .visible) {
                            Button("Abandon", role: .destructive) { run { try await api.post("/api/arm/abandon", ["job_id": id]); message = "Abandoned" } }
                        }
                        .confirmationDialog("Rip every title on the disc and review them in the app before anything goes to Tdarr?", isPresented: $confirmExtras, titleVisibility: .visible) {
                            Button("Switch to Extras mode") { run { try await api.post("/api/extras/arm", ["job_id": id]); message = "Extras mode on" } }
                        }
                } else {
                    Section { Text("No disc being ripped.").foregroundStyle(.secondary) }
                }
                Section("Drive") {
                    Button("Restart ARM safely") { run { let r = try await api.post("/api/arm/restart"); message = r.s("msg") ?? "Restarted" } }
                }
                Section("Recent") {
                    ForEach(Array((api.status.o("arm")?.a("jobs") ?? []).filter { !$0.b("active") }.prefix(8).enumerated()), id: \.offset) { _, j in
                        HStack { Text((j.s("title") ?? j.s("label") ?? "?").replacingOccurrences(of: "-", with: " ")); Spacer()
                            Text(j.s("status") ?? "").font(.caption).foregroundStyle(j.s("status") == "success" ? .green : .red) }
                    }
                }
            }
            .navigationTitle("Ripping")
            .refreshable { await api.refresh() }
            .alert(message ?? "", isPresented: Binding(get: { message != nil }, set: { if !$0 { message = nil } })) { Button("OK") {} }
        }
    }

    @ViewBuilder func precheck(_ p: J, id: Int) -> some View {
        Section("Title check") {
            switch p.s("state") {
            case "reading": HStack { ProgressView(); Text("Reading the disc's titles…").font(.footnote) }
            case "error": Text("Skipped: \(p.s("error") ?? "")").font(.footnote).foregroundStyle(.secondary)
            default:
                if p.b("wrong"), let a = p.o("arm_pick"), let b = p.o("best") {
                    Text("ARM is about to rip title \(a.i("id") ?? 0) (\(hms(a.d("dur")))) but TMDb says \(p.i("runtime") ?? 0) min – title \(b.i("id") ?? 0) (\(hms(b.d("dur")))) fits.")
                        .font(.footnote).foregroundStyle(.red)
                    Button("🎞 Switch to Extras mode and pick it") { confirmExtras = true }
                } else if let a = p.o("arm_pick") {
                    Text("✔ ARM will rip title \(a.i("id") ?? 0) · \(hms(a.d("dur")))" + ((p.i("runtime") != nil) ? " – matches TMDb" : "")).font(.footnote).foregroundStyle(.green)
                }
            }
        }
    }

    func run(_ f: @escaping () async throws -> Void) {
        Task { @MainActor in do { try await f() } catch { message = error.localizedDescription } }
    }
}

// MARK: - Encoding (Tdarr)

struct TdarrView: View {
    @EnvironmentObject var api: API
    @State private var message: String?
    var body: some View {
        NavigationStack {
            List {
                let td = api.status.o("tdarr") ?? [:]
                Section("Now") {
                    if td.a("workers").isEmpty { Text("Idle").foregroundStyle(.secondary) }
                    ForEach(Array(td.a("workers").enumerated()), id: \.offset) { _, w in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(baseName(w.s("output") ?? w.s("file"))).font(.subheadline)
                            ProgressView(value: w.d("percentage") ?? 0, total: 100)
                            Text("\(Int(w.d("percentage") ?? 0))% · \(w.s("fps") ?? "?") fps · \(w.s("eta") ?? "") left").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                if let fin = td.o("eta")?.d("finish"), !td.a("queue").isEmpty {
                    Section { Label("Everything done \(Date(timeIntervalSince1970: fin).formatted(date: .abbreviated, time: .shortened))", systemImage: "clock") }
                }
                if !td.a("errors").isEmpty {
                    Section("Failed") {
                        ForEach(Array(td.a("errors").enumerated()), id: \.offset) { _, e in
                            HStack { Text(baseName(e.s("file"))).font(.footnote); Spacer()
                                Button("Requeue") { Task { @MainActor in do { try await api.post("/api/tdarr/requeue", ["files": [e.s("file") ?? ""]]); message = "Requeued" } catch { message = error.localizedDescription } } }
                                    .buttonStyle(.bordered) }
                        }
                    }
                }
                Section("Queue (\(td.a("queue").count))") {
                    ForEach(Array(td.a("queue").enumerated()), id: \.offset) { _, q in
                        Text(baseName(q.s("file"))).font(.footnote)
                    }
                }
            }
            .navigationTitle("Encoding")
            .refreshable { await api.refresh() }
            .alert(message ?? "", isPresented: Binding(get: { message != nil }, set: { if !$0 { message = nil } })) { Button("OK") {} }
        }
    }
}

// MARK: - More (the full web app inside the app, for the fixer, extras review, files, cleanup…)

struct WebTab: View {
    @EnvironmentObject var api: API
    var body: some View {
        NavigationStack {
            WebView(url: api.baseURL).ignoresSafeArea(edges: .bottom).navigationBarTitleDisplayMode(.inline)
                .navigationTitle("Full app")
        }
    }
}

struct WebView: UIViewRepresentable {
    let url: URL?
    func makeUIView(context: Context) -> WKWebView {
        let wv = WKWebView()
        wv.allowsBackForwardNavigationGestures = true
        wv.scrollView.refreshControl = UIRefreshControl()
        wv.scrollView.refreshControl?.addAction(UIAction { [weak wv] _ in wv?.reload(); wv?.scrollView.refreshControl?.endRefreshing() }, for: .valueChanged)
        // share the login cookie with the web view so it opens signed in
        let store = wv.configuration.websiteDataStore.httpCookieStore
        let cookies = HTTPCookieStorage.shared.cookies ?? []
        let group = DispatchGroup()
        for c in cookies { group.enter(); store.setCookie(c) { group.leave() } }
        group.notify(queue: .main) { if let url { wv.load(URLRequest(url: url)) } }
        return wv
    }
    func updateUIView(_ uiView: WKWebView, context: Context) {}
}

// MARK: - Settings

struct SettingsView: View {
    @EnvironmentObject var api: API
    var body: some View {
        NavigationStack {
            Form {
                Section("Server") {
                    TextField("Server", text: $api.server).keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    if let v = api.status.s("version") { LabeledContent("App version on the Ripper", value: v) }
                }
                Section { Button("Sign out", role: .destructive) { api.logout() } }
                Section {
                    Text("Notifications still come from Telegram. Everything else in the web app (fixing episodes, extras review, files, cleanup, settings) is under More.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }.navigationTitle("Settings")
        }
    }
}
