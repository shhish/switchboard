import AppKit
import Carbon
import Foundation

// NSAppleScript is main-thread-only. Descriptors stay on the main actor; only
// Sendable JSON snapshots leave this file.
@MainActor
public protocol MusicScriptRunner {
  func run(_ handler: String, parameters: [NSAppleEventDescriptor]) throws -> NSAppleEventDescriptor
}

@MainActor
public enum MusicDescriptors {
  static let handlers: Set<String> = [
    "listTracks", "getTracks", "artworkMissing", "listPlaylists", "playlistTracks",
    "createPlaylist", "importPlaylist", "renamePlaylist", "addTracks", "removeTracks", "deletePlaylist",
    "updateTracks", "deleteTracks", "exportArtwork", "setArtwork", "nowPlaying", "control",
  ]

  // Four-character codes from Music's scripting dictionary (sdef).
  static let enumerations: [String: String] = [
    "kPSS": "stopped", "kPSP": "playing", "kPSp": "paused", "kPSF": "fast forwarding",
    "kPSR": "rewinding", "kRpO": "off", "kRp1": "one", "kAll": "all",
    "kNon": "none", "kSpF": "folder", "kSpG": "Genius", "kSpL": "Library", "kSpZ": "Music",
    "kSpM": "Purchased Music", "kUnk": "unknown", "kPur": "purchased", "kMat": "matched",
    "kUpl": "uploaded", "kRej": "ineligible", "kRem": "removed", "kErr": "error",
    "kDup": "duplicate", "kSub": "subscription", "kPrR": "prerelease",
    "kRev": "no longer available", "kUpP": "not uploaded",
  ]

  static func code(_ value: OSType) -> String {
    let bytes = [24, 16, 8, 0].map { UInt8((value >> $0) & 0xFF) }
    return String(decoding: bytes, as: UTF8.self)
  }

  public static func text(_ value: String) -> NSAppleEventDescriptor {
    NSAppleEventDescriptor(string: value)
  }
  public static func int(_ value: Int) -> NSAppleEventDescriptor {
    NSAppleEventDescriptor(int32: Int32(value))
  }
  public static func list(_ values: [String]) -> NSAppleEventDescriptor {
    let list = NSAppleEventDescriptor.list()
    for (index, item) in values.enumerated() { list.insert(text(item), at: index + 1) }
    return list
  }

  public static func call(_ handler: String, parameters: [NSAppleEventDescriptor]) throws
    -> NSAppleEventDescriptor
  {
    guard handlers.contains(handler) else { throw BridgeError("invalid_arguments") }
    let event = NSAppleEventDescriptor(
      eventClass: AEEventClass(kASAppleScriptSuite), eventID: AEEventID(kASSubroutineEvent),
      targetDescriptor: nil, returnID: AEReturnID(kAutoGenerateReturnID),
      transactionID: AETransactionID(kAnyTransactionID))
    event.setParam(
      NSAppleEventDescriptor(string: handler.lowercased()),
      forKeyword: AEKeyword(keyASSubroutineName))
    let list = NSAppleEventDescriptor.list()
    for (index, item) in parameters.enumerated() { list.insert(item, at: index + 1) }
    event.setParam(list, forKeyword: AEKeyword(keyDirectObject))
    return event
  }

  static let iso: ISO8601DateFormatter = {
    let formatter = ISO8601DateFormatter()
    formatter.timeZone = .current
    formatter.formatOptions = [.withInternetDateTime]
    return formatter
  }()

  /// Converts every descriptor type Music returns. Raw image data is refused here.
  public static func json(_ descriptor: NSAppleEventDescriptor) throws -> JSONValue {
    switch descriptor.descriptorType {
    case DescType(typeAERecord):
      var record: [String: JSONValue] = [:]
      if let fields = descriptor.forKeyword(AEKeyword(keyASUserRecordFields)) {
        guard fields.numberOfItems % 2 == 0 else { throw BridgeError("backend_error") }
        for index in stride(from: 1, through: fields.numberOfItems, by: 2) {
          guard let key = fields.atIndex(index)?.stringValue,
            let value = fields.atIndex(index + 1)
          else { throw BridgeError("backend_error") }
          record[key] = try json(value)
        }
      }
      return .object(record)
    case DescType(typeAEList):
      var values: [JSONValue] = []
      values.reserveCapacity(descriptor.numberOfItems)
      for index in 0..<descriptor.numberOfItems {
        guard let item = descriptor.atIndex(index + 1) else { throw BridgeError("backend_error") }
        values.append(try json(item))
      }
      return .array(values)
    case DescType(typeBoolean), DescType(typeTrue), DescType(typeFalse):
      return .bool(descriptor.booleanValue)
    case DescType(typeSInt16), DescType(typeSInt32), DescType(typeUInt32):
      return .number(Double(descriptor.int32Value))
    case DescType(typeSInt64), DescType(typeIEEE32BitFloatingPoint),
      DescType(typeIEEE64BitFloatingPoint):
      return .number(descriptor.doubleValue)
    case DescType(typeLongDateTime):
      guard let date = descriptor.dateValue else { return .null }
      return .string(iso.string(from: date))
    case DescType(typeNull):
      return .null
    case DescType(typeEnumerated):
      let name = code(descriptor.enumCodeValue)
      return .string(enumerations[name] ?? "unknown")
    case DescType(typeType):
      let name = code(descriptor.typeCodeValue)
      if name == "msng" { return .null }
      return .string(name)
    default:
      guard let text = descriptor.stringValue else { throw BridgeError("backend_error") }
      return .string(text)
    }
  }
}

@MainActor
public final class AppleScriptMusicRunner: MusicScriptRunner {
  private let script: NSAppleScript

  public nonisolated static func errorCode(_ number: Int) -> String {
    [
      -1743: "unauthorized", -1744: "unauthorized", -27001: "resource_denied",
      -27002: "not_found", -27003: "invalid_arguments", -27004: "unsupported",
      -10003: "unsupported", -10006: "unsupported", -1712: "timeout",
    ][number] ?? "backend_error"
  }

  public init() throws {
    var error: NSDictionary?
    if let compiled = Bundle.main.url(forResource: "Music", withExtension: "scpt") {
      guard let script = NSAppleScript(contentsOf: compiled, error: &error) else {
        throw BridgeError("backend_error")
      }
      self.script = script
      return
    }
    guard let url = Bundle.module.url(forResource: "Music", withExtension: "applescript"),
      let source = try? String(contentsOf: url, encoding: .utf8),
      let script = NSAppleScript(source: source)
    else { throw BridgeError("backend_error") }
    // Compile this immutable resource once. No caller data enters source code.
    guard script.compileAndReturnError(&error) else { throw BridgeError("backend_error") }
    self.script = script
  }

  public func run(_ handler: String, parameters: [NSAppleEventDescriptor]) throws
    -> NSAppleEventDescriptor
  {
    let event = try MusicDescriptors.call(handler, parameters: parameters)
    try Task.checkCancellation()
    event.setAttribute(
      NSAppleEventDescriptor(int32: 60 * 60), forKeyword: AEKeyword(keyTimeoutAttr))
    var error: NSDictionary?
    let response = script.executeAppleEvent(event, error: &error)
    if let error {
      throw BridgeError(Self.errorCode(error[NSAppleScript.errorNumber] as? Int ?? 0))
    }
    return response
  }
}

@MainActor
public final class MusicBackend {
  private var runner: (any MusicScriptRunner)?
  private let artworkRoot: URL
  private static let bundleID = "com.apple.Music"
  static let textLimit = 300

  public nonisolated init() {
    artworkRoot = FileManager.default.homeDirectoryForCurrentUser
      .appendingPathComponent("Library/Application Support/switchboard/music-artwork")
  }
  public init(runner: any MusicScriptRunner, artworkRoot: URL) {
    self.runner = runner
    self.artworkRoot = artworkRoot
  }

  private func permission(ask: Bool) -> String {
    let target = NSAppleEventDescriptor(bundleIdentifier: Self.bundleID)
    let code = AEDeterminePermissionToAutomateTarget(
      target.aeDesc, AEEventClass(typeWildCard), AEEventID(typeWildCard), ask)
    switch code {
    case noErr: return "authorized"
    case OSStatus(errAEEventWouldRequireUserConsent): return "not_determined"
    case OSStatus(errAEEventNotPermitted): return "denied"
    default: return "unavailable"
    }
  }

  private func running() -> Bool {
    !NSRunningApplication.runningApplications(withBundleIdentifier: Self.bundleID).isEmpty
  }

  private func launch() async throws {
    guard !running() else { return }
    let config = NSWorkspace.OpenConfiguration()
    config.activates = false
    config.addsToRecentItems = false
    do {
      _ = try await NSWorkspace.shared.openApplication(
        at: URL(fileURLWithPath: "/System/Applications/Music.app"), configuration: config)
    } catch { throw BridgeError("backend_error") }
  }

  public func execute(_ request: Request) async throws -> [String: JSONValue] {
    try Task.checkCancellation()
    if request.method == .musicStatus {
      return ["running": .bool(running()), "automation": .string(permission(ask: false))]
    }
    try await launch()
    if request.method == .musicAccess {
      return ["running": .bool(running()), "automation": .string(permission(ask: true))]
    }
    guard permission(ask: false) == "authorized" else { throw BridgeError("unauthorized") }
    try Task.checkCancellation()
    return try dispatch(request)
  }

  // Deterministic dispatch, separate from launch/TCC so tests never contact Music.
  public func dispatch(_ request: Request) throws -> [String: JSONValue] {
    if runner == nil { runner = try AppleScriptMusicRunner() }
    let r = runner!
    typealias D = MusicDescriptors
    let offset = request.number("offset") ?? 0
    let limit = request.number("limit") ?? MusicLimits.maxPage
    let ids = request.strings("track_ids") ?? []
    func object(_ descriptor: NSAppleEventDescriptor) throws -> [String: JSONValue] {
      guard case .object(let value) = try D.json(descriptor) else {
        throw BridgeError("backend_error")
      }
      return value
    }
    switch request.method {
    case .musicTracks:
      let raw = try object(r.run("listTracks", parameters: [D.int(offset), D.int(limit)]))
      guard case .number(let total) = raw["total"] else { throw BridgeError("backend_error") }
      return ["total": .number(total), "tracks": .array(try Self.rows(raw))]
    case .musicArtworkMissing:
      return try Self.idList(object(r.run("artworkMissing", parameters: [])), key: "ids")
    case .musicPlaylists:
      let raw = try object(r.run("listPlaylists", parameters: []))
      guard case .array(let lists) = raw["playlists"] else { throw BridgeError("backend_error") }
      return ["playlists": .array(try lists.map(Self.playlist))]
    case .musicPlaylistTracks:
      let raw = try object(
        r.run(
          "playlistTracks",
          parameters: [D.text(request.text("playlist_id")!), D.int(offset), D.int(limit)]))
      guard case .number(let total) = raw["total"] else { throw BridgeError("backend_error") }
      return ["total": .number(total)].merging(try Self.idList(raw, key: "ids")) { a, _ in a }
    case .musicPlaylistCreate, .musicPlaylistRename:
      let raw =
        request.method == .musicPlaylistCreate
        ? try object(
          r.run(
            "createPlaylist",
            parameters: [D.text(request.text("name")!), D.text(request.text("parent_id") ?? "")]))
        : try object(
          r.run(
            "renamePlaylist",
            parameters: [D.text(request.text("playlist_id")!), D.text(request.text("name")!)]))
      guard let playlist = raw["playlist"] else { throw BridgeError("backend_error") }
      return ["playlist": try Self.playlist(playlist)]
    case .musicPlaylistImport:
      let raw = try object(
        importPlaylist(r, path: request.text("path")!, parentID: request.text("parent_id") ?? ""))
      guard let playlist = raw["playlist"] else { throw BridgeError("backend_error") }
      return ["playlist": try Self.playlist(playlist)]
    case .musicPlaylistAdd, .musicPlaylistRemove:
      let adding = request.method == .musicPlaylistAdd
      var parameters = [D.text(request.text("playlist_id")!), D.list(ids)]
      if adding { parameters.append(D.text(request.text("source_playlist_id") ?? "")) }
      let raw = try object(r.run(adding ? "addTracks" : "removeTracks", parameters: parameters))
      return try Self.counted(raw, key: adding ? "added" : "removed")
    case .musicPlaylistDelete:
      let raw = try object(
        r.run("deletePlaylist", parameters: [D.text(request.text("playlist_id")!)]))
      guard raw["deleted"] == .bool(true) else { throw BridgeError("backend_error") }
      return ["deleted": .bool(true)]
    case .musicTrackUpdate:
      func mode(_ key: String) -> Int {
        guard case .bool(let flag) = request.args[key] else { return -1 }
        return flag ? 1 : 0
      }
      let raw = try object(
        r.run(
          "updateTracks",
          parameters: [
            D.list(ids), D.int(request.number("rating") ?? -1), D.int(mode("favorited")),
            D.int(mode("disliked")),
          ]))
      return try Self.counted(raw, key: "updated")
    case .musicTracksDelete:
      return try Self.counted(
        object(r.run("deleteTracks", parameters: [D.list(ids)])), key: "deleted")
    case .musicArtworkExport:
      return try exportArtwork(r, id: request.text("track_id")!)
    case .musicArtworkSet:
      let image = try importImage(request.text("path")!)
      let raw = try object(r.run("setArtwork", parameters: [D.list(ids), image]))
      var result = try Self.counted(raw, key: "updated")
      result.merge(try Self.idList(raw, key: "failed")) { a, _ in a }
      return result
    case .musicNowPlaying:
      return try nowPlaying(r, object(r.run("nowPlaying", parameters: [])))
    case .musicControl:
      func mode(_ key: String) -> Int {
        guard case .bool(let flag) = request.args[key] else { return -1 }
        return flag ? 1 : 0
      }
      let raw = try object(
        r.run(
          "control",
          parameters: [
            D.text(request.text("action")!), D.text(request.text("playlist_id") ?? ""),
            D.text(request.text("track_id") ?? ""), D.int(mode("shuffle")),
          ]))
      let now = try nowPlaying(r, raw)
      return ["state": now["state"]!, "track": now["track"]!]
    default: throw BridgeError("invalid_arguments")
    }
  }

  // MARK: shaping

  static func bounded(_ value: JSONValue?) -> JSONValue {
    switch value {
    case .string(let text): return .string(String(text.prefix(textLimit)))
    case .null, nil: return .string("")
    default: return .string("")
    }
  }

  static func number(_ value: JSONValue?) -> JSONValue {
    if case .number(let n) = value, n.isFinite { return .number(n) }
    return .number(0)
  }

  /// Stars are 0...100 in steps of 20; computed album ratings can fall between.
  static func rating(_ value: JSONValue?) -> JSONValue {
    guard case .number(let n) = value, n.isFinite else { return .number(0) }
    return .number(min(100, max(0, (n / 20).rounded() * 20)))
  }

  static func optionalDate(_ value: JSONValue?) -> JSONValue {
    if case .string(let text) = value, !text.isEmpty { return .string(text) }
    return .null
  }

  /// Builds TRACK rows from the column-oriented record the script returns.
  static func rows(_ raw: [String: JSONValue]) throws -> [JSONValue] {
    if raw["empty"] == .bool(true) { return [] }
    let keys = [
      "ids", "names", "artists", "albums", "album_artists", "genres", "years", "durations",
      "plays", "skips", "ratings", "favorited", "disliked", "added", "played", "kinds", "clouds",
    ]
    var columns: [String: [JSONValue]] = [:]
    for key in keys {
      guard case .array(let values) = raw[key] else { throw BridgeError("backend_error") }
      columns[key] = values
    }
    let count = columns["ids"]!.count
    guard columns.values.allSatisfy({ $0.count == count }) else {
      throw BridgeError("backend_error")
    }
    var rows: [JSONValue] = []
    rows.reserveCapacity(count)
    for i in 0..<count {
      guard case .string(let id) = columns["ids"]![i], MusicLimits.isID(id) else {
        throw BridgeError("backend_error")
      }
      var year: JSONValue = .null
      if case .number(let y) = columns["years"]![i], y > 0 { year = .number(y) }
      func flag(_ key: String) -> JSONValue {
        if case .bool(let b) = columns[key]![i] { return .bool(b) }
        return .bool(false)
      }
      rows.append(
        .object([
          "id": .string(id), "name": bounded(columns["names"]![i]),
          "artist": bounded(columns["artists"]![i]), "album": bounded(columns["albums"]![i]),
          "album_artist": bounded(columns["album_artists"]![i]),
          "genre": bounded(columns["genres"]![i]), "year": year,
          "duration_s": number(columns["durations"]![i]), "plays": number(columns["plays"]![i]),
          "skips": number(columns["skips"]![i]), "rating": rating(columns["ratings"]![i]),
          "favorited": flag("favorited"), "disliked": flag("disliked"),
          "cloud": bounded(columns["clouds"]![i]), "added": optionalDate(columns["added"]![i]),
          "played": optionalDate(columns["played"]![i]), "kind": bounded(columns["kinds"]![i]),
        ]))
    }
    return rows
  }

  static func playlist(_ value: JSONValue) throws -> JSONValue {
    guard case .object(let p) = value, case .string(let id) = p["id"], MusicLimits.isID(id),
      case .string(let kind) = p["kind"], ["user", "smart", "folder", "special"].contains(kind)
    else { throw BridgeError("backend_error") }
    var parent: JSONValue = .null
    if case .string(let pid) = p["parent_id"], MusicLimits.isID(pid) { parent = .string(pid) }
    var shared = false
    if case .bool(let flag) = p["shared"] { shared = flag }
    return .object([
      "id": .string(id), "name": bounded(p["name"]), "kind": .string(kind),
      "special": bounded(p["special"]), "parent_id": parent, "tracks": number(p["tracks"]),
      "duration_s": number(p["duration_s"]), "shared": .bool(shared),
    ])
  }

  static func idList(_ raw: [String: JSONValue], key: String) throws -> [String: JSONValue] {
    guard case .array(let values) = raw[key],
      values.allSatisfy({ if case .string(let s) = $0 { return MusicLimits.isID(s) } else { return false } })
    else { throw BridgeError("backend_error") }
    return [key: .array(values)]
  }

  static func counted(_ raw: [String: JSONValue], key: String) throws -> [String: JSONValue] {
    guard case .number(let n) = raw[key], n >= 0 else { throw BridgeError("backend_error") }
    return [key: .number(n)].merging(try idList(raw, key: "missing")) { a, _ in a }
  }

  private func nowPlaying(_ r: any MusicScriptRunner, _ raw: [String: JSONValue]) throws
    -> [String: JSONValue]
  {
    var track: JSONValue = .null
    if case .string(let id) = raw["track_id"], MusicLimits.isID(id) {
      let found = try MusicDescriptors.json(
        r.run("getTracks", parameters: [MusicDescriptors.list([id])]))
      if case .object(let record) = found, case .array(let rows) = record["rows"],
        case .object(let columns)? = rows.first, let row = try Self.rows(columns).first
      {
        track = row
      }
    }
    var playlist: JSONValue = .null
    if case .string(let pid) = raw["playlist_id"], MusicLimits.isID(pid) { playlist = .string(pid) }
    var position: JSONValue = .null
    if case .number(let n) = raw["position_s"], n.isFinite { position = .number(n) }
    var shuffle = false
    if case .bool(let flag) = raw["shuffle"] { shuffle = flag }
    let state: String
    if case .string(let s) = raw["state"],
      ["playing", "paused", "stopped", "fast forwarding", "rewinding"].contains(s)
    {
      state = s
    } else {
      state = "stopped"
    }
    var repeatMode = "off"
    if case .string(let s) = raw["repeat"], ["off", "one", "all"].contains(s) { repeatMode = s }
    return [
      "state": .string(state), "track": track, "playlist_id": playlist, "position_s": position,
      "shuffle": .bool(shuffle), "repeat": .string(repeatMode),
      "volume": Self.number(raw["volume"]),
    ]
  }

  // MARK: import and artwork files

  private func directory(_ name: String) throws -> URL {
    let fm = FileManager.default
    let dir = artworkRoot.appendingPathComponent(name, isDirectory: true)
    do {
      try fm.createDirectory(
        at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    } catch { throw BridgeError("backend_error") }
    var info = stat()
    guard lstat(dir.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR,
      info.st_uid == getuid()
    else { throw BridgeError("resource_denied") }
    return dir
  }

  private func importPlaylist(_ runner: any MusicScriptRunner, path: String, parentID: String)
    throws -> NSAppleEventDescriptor
  {
    let dir = artworkRoot.appendingPathComponent("import", isDirectory: true).standardizedFileURL
    let url = URL(fileURLWithPath: path).standardizedFileURL
    guard url.deletingLastPathComponent().path == dir.path, url.pathExtension == "xml" else {
      throw BridgeError("resource_denied")
    }
    for folder in [artworkRoot, dir] {
      var info = stat()
      guard lstat(folder.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR,
        info.st_uid == getuid(), (info.st_mode & 0o022) == 0
      else { throw BridgeError("resource_denied") }
    }
    let playlist = try validatedPlaylist(url)

    // Music reopens the path. Give it a private copy of the validated fields so
    // replacing the original file or adding other plist keys cannot change the import.
    let fm = FileManager.default
    let staging = dir.appendingPathComponent(UUID().uuidString, isDirectory: true)
    let file = staging.appendingPathComponent("playlist.xml")
    let document: [String: Any] = [
      "Major Version": 1, "Minor Version": 1, "Tracks": [String: Any](),
      "Playlists": [
        [
          "Name": playlist.name, "Smart Criteria": playlist.criteria, "Smart Info": playlist.info,
          "Playlist Items": [],
        ] as [String: Any]
      ],
    ]
    do {
      try fm.createDirectory(
        at: staging, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    } catch { throw BridgeError("backend_error") }
    defer { try? fm.removeItem(at: staging) }
    let data = try PropertyListSerialization.data(fromPropertyList: document, format: .xml, options: 0)
    guard fm.createFile(atPath: file.path, contents: data, attributes: [.posixPermissions: 0o600])
    else { throw BridgeError("backend_error") }
    return try runner.run(
      "importPlaylist",
      parameters: [
        MusicDescriptors.text(file.path), MusicDescriptors.text(playlist.name),
        MusicDescriptors.text(parentID),
      ])
  }

  private func validatedPlaylist(_ url: URL) throws -> (name: String, criteria: Data, info: Data) {
    let limit = MusicLimits.maxPlaylistImportBytes
    let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    guard fd >= 0 else { throw BridgeError("resource_denied") }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    var info = stat()
    var format = PropertyListSerialization.PropertyListFormat.xml
    guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG, info.st_uid == getuid(),
      info.st_size > 0, info.st_size <= limit,
      let data = try? file.read(upToCount: limit + 1), data.count <= limit,
      let document = try? PropertyListSerialization.propertyList(from: data, format: &format)
        as? [String: Any], format == .xml,
      let tracks = document["Tracks"] as? [String: Any], tracks.isEmpty,
      let playlists = document["Playlists"] as? [[String: Any]], playlists.count == 1,
      let playlist = playlists.first,
      let name = playlist["Name"] as? String, MusicLimits.isName(name),
      let criteria = playlist["Smart Criteria"] as? Data,
      let smartInfo = playlist["Smart Info"] as? Data,
      playlist["Playlist Items"] == nil || (playlist["Playlist Items"] as? [Any])?.isEmpty == true
    else { throw BridgeError("resource_denied") }
    return (name, criteria, smartInfo)
  }

  static func imageFormat(_ data: Data) -> String? {
    if data.starts(with: [0xFF, 0xD8, 0xFF]) { return "jpeg" }
    if data.starts(with: [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) { return "png" }
    return nil
  }

  private func importImage(_ path: String) throws -> NSAppleEventDescriptor {
    let dir = try directory("import")
    let url = URL(fileURLWithPath: path).standardizedFileURL
    guard url.deletingLastPathComponent().standardizedFileURL.path == dir.standardizedFileURL.path
    else { throw BridgeError("resource_denied") }
    var info = stat()
    guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
      info.st_uid == getuid(), info.st_size > 0, info.st_size <= MusicLimits.maxImageBytes
    else { throw BridgeError("resource_denied") }
    guard let data = FileManager.default.contents(atPath: url.path),
      data.count <= MusicLimits.maxImageBytes, let format = Self.imageFormat(data)
    else { throw BridgeError("invalid_arguments") }
    let type: OSType = format == "jpeg" ? 0x4A50_4547 /* JPEG */ : 0x504E_4766 /* PNGf */
    guard let descriptor = NSAppleEventDescriptor(descriptorType: type, data: data) else {
      throw BridgeError("backend_error")
    }
    return descriptor
  }

  private func exportArtwork(_ r: any MusicScriptRunner, id: String) throws -> [String: JSONValue] {
    let response = try r.run("exportArtwork", parameters: [MusicDescriptors.text(id)])
    guard let fields = response.forKeyword(AEKeyword(keyASUserRecordFields)) else {
      throw BridgeError("backend_error")
    }
    var data: Data?
    for index in stride(from: 1, through: fields.numberOfItems, by: 2)
    where fields.atIndex(index)?.stringValue == "data" {
      data = fields.atIndex(index + 1)?.data
    }
    guard let data, data.count <= MusicLimits.maxImageBytes, let format = Self.imageFormat(data)
    else { throw BridgeError("unsupported") }
    let dir = try directory("export")
    let file = dir.appendingPathComponent("\(id).\(format == "jpeg" ? "jpg" : "png")")
    do {
      try? FileManager.default.removeItem(at: file)
      guard
        FileManager.default.createFile(
          atPath: file.path, contents: data, attributes: [.posixPermissions: 0o600])
      else { throw BridgeError("backend_error") }
    }
    return ["path": .string(file.path), "format": .string(format)]
  }
}
