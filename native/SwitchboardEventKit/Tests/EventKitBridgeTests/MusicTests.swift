import AppKit
import Carbon
import Foundation
import Testing

@testable import EventKitBridge

private func musicRequest(_ method: String, _ args: [String: JSONValue] = [:]) throws -> Request {
  try Request(
    data: JSONEncoder().encode(
      JSONValue.object(["method": .string(method), "args": .object(args)])))
}

@MainActor
private func record(_ fields: [(String, NSAppleEventDescriptor)]) -> NSAppleEventDescriptor {
  let list = NSAppleEventDescriptor.list()
  for (key, value) in fields {
    list.insert(NSAppleEventDescriptor(string: key), at: list.numberOfItems + 1)
    list.insert(value, at: list.numberOfItems + 1)
  }
  let result = NSAppleEventDescriptor.record()
  result.setDescriptor(list, forKeyword: AEKeyword(keyASUserRecordFields))
  return result
}

@MainActor
private func list(_ values: [NSAppleEventDescriptor]) -> NSAppleEventDescriptor {
  let result = NSAppleEventDescriptor.list()
  for value in values { result.insert(value, at: result.numberOfItems + 1) }
  return result
}

@MainActor
private func enumValue(_ code: String) -> NSAppleEventDescriptor {
  let value = code.utf8.reduce(OSType(0)) { $0 << 8 | OSType($1) }
  return NSAppleEventDescriptor(enumCode: value)
}

private let idA = "0123456789ABCDEF"
private let idB = "FEDCBA9876543210"
private let listID = "00000000000000AA"

@MainActor
private final class FakeMusic: MusicScriptRunner {
  var calls: [(String, [NSAppleEventDescriptor])] = []
  var responses: [String: NSAppleEventDescriptor] = [:]
  var error: BridgeError?
  var onRun: ((String, [NSAppleEventDescriptor]) throws -> Void)?
  func run(_ handler: String, parameters: [NSAppleEventDescriptor]) throws
    -> NSAppleEventDescriptor
  {
    calls.append((handler, parameters))
    try onRun?(handler, parameters)
    if let error { throw error }
    guard let response = responses[handler] else { throw BridgeError("backend_error") }
    return response
  }
}

@MainActor
private func trackColumns() -> NSAppleEventDescriptor {
  let s = NSAppleEventDescriptor.init(string:)
  let n = { (v: Int32) in NSAppleEventDescriptor(int32: v) }
  let d = { (v: Double) in NSAppleEventDescriptor(double: v) }
  let b = NSAppleEventDescriptor.init(boolean:)
  let missing = NSAppleEventDescriptor(typeCode: 0x6D73_6E67)  // msng
  let date = NSAppleEventDescriptor(date: Date(timeIntervalSince1970: 1_700_000_000))
  return record([
    ("total", n(2)),
    ("ids", list([s(idA), s(idB)])), ("names", list([s("Example Song"), s(String(repeating: "x", count: 400))])),
    ("artists", list([s("Example Artist"), s("")])), ("albums", list([s("Example Album"), s("")])),
    ("album_artists", list([s("Example Artist"), missing])), ("genres", list([s("Pop"), s("")])),
    ("years", list([n(1985), n(0)])), ("durations", list([d(229.5), d(1)])),
    ("plays", list([n(14), n(0)])), ("skips", list([n(3), n(0)])),
    ("ratings", list([n(80), n(0)])), ("favorited", list([b(true), b(false)])),
    ("disliked", list([b(false), b(true)])), ("added", list([date, date])),
    ("played", list([date, missing])), ("kinds", list([s("Apple Music AAC audio file"), s("")])),
    ("clouds", list([enumValue("kSub"), enumValue("kRev")])),
  ])
}

@Test @MainActor func musicTracksAreShapedFromColumns() throws {
  let fake = FakeMusic()
  fake.responses["listTracks"] = trackColumns()
  let backend = MusicBackend(runner: fake, artworkRoot: FileManager.default.temporaryDirectory)
  let result = try backend.dispatch(musicRequest("music.tracks", ["limit": .number(2)]))
  #expect(result["total"] == .number(2))
  guard case .array(let rows) = result["tracks"], case .object(let first) = rows[0],
    case .object(let second) = rows[1]
  else { Issue.record("rows"); return }
  #expect(first["cloud"] == .string("subscription"))
  #expect(second["cloud"] == .string("no longer available"))
  #expect(first["year"] == .number(1985) && second["year"] == .null)
  #expect(first["rating"] == .number(80) && first["favorited"] == .bool(true))
  #expect(second["played"] == .null && second["album_artist"] == .string(""))
  if case .string(let name) = second["name"] { #expect(name.count == 300) }
  if case .string(let added) = first["added"] { #expect(added.hasPrefix("2023-11-1")) }
  #expect(fake.calls[0].0 == "listTracks")
  #expect(fake.calls[0].1.map(\.int32Value) == [0, 2])
}

@Test @MainActor func musicRejectsMalformedHelperData() throws {
  let fake = FakeMusic()
  let s = NSAppleEventDescriptor.init(string:)
  fake.responses["listTracks"] = record([("total", NSAppleEventDescriptor(int32: 1)), ("ids", list([s("not-an-id")]))])
  let backend = MusicBackend(runner: fake, artworkRoot: FileManager.default.temporaryDirectory)
  #expect(throws: BridgeError.self) { try backend.dispatch(musicRequest("music.tracks")) }
  fake.responses["addTracks"] = record([("added", NSAppleEventDescriptor(int32: 1)), ("missing", list([s("bad")]))])
  #expect(throws: BridgeError.self) {
    try backend.dispatch(
      musicRequest(
        "music.playlist_add",
        ["playlist_id": .string(listID), "track_ids": .array([.string(idA)])]))
  }
}

@Test @MainActor func musicWritesPassDescriptorsNotSource() throws {
  let fake = FakeMusic()
  let s = NSAppleEventDescriptor.init(string:)
  fake.responses["updateTracks"] = record([
    ("updated", NSAppleEventDescriptor(int32: 1)), ("missing", list([s(idB)])),
  ])
  let backend = MusicBackend(runner: fake, artworkRoot: FileManager.default.temporaryDirectory)
  let result = try backend.dispatch(
    musicRequest(
      "music.track_update",
      ["track_ids": .array([.string(idA), .string(idB)]), "rating": .number(100),
       "disliked": .bool(false)]))
  #expect(result["updated"] == .number(1) && result["missing"] == .array([.string(idB)]))
  let params = fake.calls[0].1
  #expect(params[0].numberOfItems == 2 && params[0].atIndex(1)?.stringValue == idA)
  #expect(params[1].int32Value == 100 && params[2].int32Value == -1 && params[3].int32Value == 0)
  let name = "Mix \" & do shell script \"never\" --"
  fake.responses["createPlaylist"] = record([
    ("playlist", record([
      ("id", s(listID)), ("name", s(name)), ("kind", s("user")), ("special", enumValue("kNon")),
      ("parent_id", s("")), ("tracks", NSAppleEventDescriptor(int32: 0)),
      ("duration_s", NSAppleEventDescriptor(int32: 0)), ("shared", NSAppleEventDescriptor(boolean: false)),
    ]))
  ])
  let created = try backend.dispatch(musicRequest("music.playlist_create", ["name": .string(name)]))
  guard case .object(let playlist) = created["playlist"] else { Issue.record("playlist"); return }
  #expect(playlist["special"] == .string("none") && playlist["parent_id"] == .null)
  #expect(fake.calls[1].1[0].stringValue == name && fake.calls[1].1[1].stringValue == "")
  #expect(throws: BridgeError.self) { try MusicDescriptors.call("doShellScript", parameters: []) }
}

@Test @MainActor func musicPlaylistAddPassesAnOptionalSource() throws {
  let fake = FakeMusic()
  let s = NSAppleEventDescriptor.init(string:)
  fake.responses["addTracks"] = record([
    ("added", NSAppleEventDescriptor(int32: 1)), ("missing", list([s(idA)])),
  ])
  fake.responses["removeTracks"] = record([
    ("removed", NSAppleEventDescriptor(int32: 2)), ("missing", list([])),
  ])
  let backend = MusicBackend(runner: fake, artworkRoot: FileManager.default.temporaryDirectory)
  let args: [String: JSONValue] = [
    "playlist_id": .string(listID), "track_ids": .array([.string(idB), .string(idA)]),
  ]
  let fromPlaylist = args.merging(["source_playlist_id": .string(idB)]) { _, new in new }
  let added = try backend.dispatch(musicRequest("music.playlist_add", fromPlaylist))
  #expect(added["added"] == .number(1) && added["missing"] == .array([.string(idA)]))
  #expect(try backend.dispatch(musicRequest("music.playlist_add", args)) == added)
  let removed = try backend.dispatch(musicRequest("music.playlist_remove", args))
  #expect(removed["removed"] == .number(2))
  for (call, source) in zip(fake.calls, [idB, "", nil] as [String?]) {
    let (handler, params) = call
    #expect(handler == (source == nil ? "removeTracks" : "addTracks"))
    #expect(params.count == (source == nil ? 2 : 3))
    #expect(params[0].stringValue == listID && params[1].numberOfItems == 2)
    #expect(params[1].atIndex(1)?.stringValue == idB && params[1].atIndex(2)?.stringValue == idA)
    if let source { #expect(params[2].stringValue == source) }
  }
  #expect(fake.calls.count == 3)
}

@Test @MainActor func musicArtworkImportStaysInsideImportDirectory() throws {
  let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
  defer { try? FileManager.default.removeItem(at: root) }
  let fake = FakeMusic()
  let s = NSAppleEventDescriptor.init(string:)
  fake.responses["setArtwork"] = record([
    ("updated", NSAppleEventDescriptor(int32: 1)), ("missing", list([])), ("failed", list([s(idB)])),
  ])
  let backend = MusicBackend(runner: fake, artworkRoot: root)
  let importDir = root.appendingPathComponent("import")
  try FileManager.default.createDirectory(at: importDir, withIntermediateDirectories: true)
  let png = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 1, 2, 3])
  let good = importDir.appendingPathComponent("a.png")
  try png.write(to: good)
  let ok = try backend.dispatch(
    musicRequest(
      "music.artwork_set",
      ["track_ids": .array([.string(idA), .string(idB)]), "path": .string(good.path)]))
  #expect(ok["updated"] == .number(1) && ok["failed"] == .array([.string(idB)]))
  #expect(fake.calls[0].1[1].descriptorType == 0x504E_4766)
  let outside = root.appendingPathComponent("b.png")
  try png.write(to: outside)
  let link = importDir.appendingPathComponent("link.png")
  try FileManager.default.createSymbolicLink(at: link, withDestinationURL: outside)
  let text = importDir.appendingPathComponent("c.png")
  try Data("not an image".utf8).write(to: text)
  for (path, code) in [
    (outside.path, "resource_denied"), (link.path, "resource_denied"),
    (importDir.path + "/../b.png", "resource_denied"), (text.path, "invalid_arguments"),
  ] {
    do {
      _ = try backend.dispatch(
        musicRequest("music.artwork_set", ["track_ids": .array([.string(idA)]), "path": .string(path)]))
      Issue.record("Expected denial for \(path)")
    } catch let error as BridgeError { #expect(error.code == code) }
  }
  #expect(fake.calls.count == 1)
}

@Test @MainActor func musicPlaylistImportAcceptsOnlyTracklessSmartPlaylists() throws {
  let fm = FileManager.default
  let root = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
  let importDir = root.appendingPathComponent("import")
  try fm.createDirectory(at: importDir, withIntermediateDirectories: true)
  defer { try? fm.removeItem(at: root) }
  let name = "Live & <Mix>"
  let playlist: [String: Any] = [
    "Name": name, "Smart Criteria": Data([1]), "Smart Info": Data([2]),
  ]
  let document: [String: Any] = [
    "Tracks": [String: Any](), "Playlists": [playlist],
  ]
  func write(_ document: [String: Any], to url: URL) throws {
    try PropertyListSerialization.data(fromPropertyList: document, format: .xml, options: 0)
      .write(to: url)
  }
  let fake = FakeMusic()
  let s = NSAppleEventDescriptor.init(string:)
  fake.responses["importPlaylist"] = record([
    ("playlist", record([
      ("id", s(listID)), ("name", s(name)), ("kind", s("smart")), ("parent_id", s(idA)),
    ]))
  ])
  let backend = MusicBackend(runner: fake, artworkRoot: root)
  func importFile(_ url: URL) throws -> [String: JSONValue] {
    try backend.dispatch(
      musicRequest("music.playlist_import", ["path": .string(url.path), "parent_id": .string(idA)]))
  }
  let good = importDir.appendingPathComponent("good.xml")
  try write(document, to: good)
  var staged: URL?
  fake.onRun = { handler, args in
    #expect(handler == "importPlaylist")
    #expect(args.count == 3 && args[1].stringValue == name && args[2].stringValue == idA)
    let path = try #require(args.first?.stringValue)
    let url = URL(fileURLWithPath: path)
    staged = url
    #expect(url != good)
    let data = try Data(contentsOf: url)
    let doc = try #require(
      PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any])
    #expect((doc["Tracks"] as? [String: Any])?.isEmpty == true)
    let lists = try #require(doc["Playlists"] as? [[String: Any]])
    #expect(lists.count == 1 && lists[0]["Name"] as? String == name)
    #expect(lists[0]["Smart Criteria"] as? Data == Data([1]))
    #expect(lists[0]["Smart Info"] as? Data == Data([2]))
    #expect((lists[0]["Playlist Items"] as? [Any])?.isEmpty == true)
  }
  let result = try importFile(good)
  guard case .object(let row) = result["playlist"] else {
    Issue.record("Missing playlist")
    return
  }
  #expect(row["kind"] == .string("smart") && row["parent_id"] == .string(idA))
  let stagedFile = try #require(staged)
  #expect(!fm.fileExists(atPath: stagedFile.deletingLastPathComponent().path))
  fake.error = BridgeError("not_found")
  #expect(throws: BridgeError.self) { try importFile(good) }
  let failedFile = try #require(staged)
  #expect(failedFile != stagedFile && !fm.fileExists(atPath: failedFile.deletingLastPathComponent().path))
  let outside = root.appendingPathComponent("outside.xml")
  try write(document, to: outside)
  let link = importDir.appendingPathComponent("link.xml")
  try fm.createSymbolicLink(at: link, withDestinationURL: good)
  let wrongExtension = importDir.appendingPathComponent("wrong.plist")
  try write(document, to: wrongExtension)
  let large = importDir.appendingPathComponent("large.xml")
  try Data(repeating: 0, count: 64 * 1024 + 1).write(to: large)
  let binary = importDir.appendingPathComponent("binary.xml")
  try PropertyListSerialization.data(fromPropertyList: document, format: .binary, options: 0)
    .write(to: binary)
  let bad = importDir.appendingPathComponent("bad.xml")
  var missingCriteria = playlist
  missingCriteria.removeValue(forKey: "Smart Criteria")
  var hasItems = playlist
  hasItems["Playlist Items"] = [["Track ID": 1]]
  var wrongItemsType = playlist
  wrongItemsType["Playlist Items"] = [String: Any]()
  func expectDenied(_ url: URL) {
    do {
      _ = try importFile(url)
      Issue.record("Expected resource_denied")
    } catch {
      #expect((error as? BridgeError)?.code == "resource_denied")
    }
  }
  for url in [outside, link, wrongExtension, large, binary] { expectDenied(url) }
  for invalid: [String: Any] in [
    ["Tracks": ["1": ["Location": "file:///example.mp3"]], "Playlists": [playlist]],
    ["Playlists": [playlist]],
    ["Tracks": [String: Any](), "Playlists": [playlist, playlist]],
    ["Tracks": [String: Any](), "Playlists": [missingCriteria]],
    ["Tracks": [String: Any](), "Playlists": [hasItems]],
    ["Tracks": [String: Any](), "Playlists": [wrongItemsType]],
  ] {
    try write(invalid, to: bad)
    expectDenied(bad)
  }
  #expect(fake.calls.count == 2)
}

@Test func musicValidationAndDeadlines() throws {
  for (method, args): (String, [String: JSONValue]) in [
    ("music.delete_everything", [:]), ("music.status", ["ask": .bool(true)]),
    ("music.tracks", ["limit": .number(1001)]), ("music.tracks", ["offset": .number(-1)]),
    ("music.playlist_tracks", [:]), ("music.playlist_tracks", ["playlist_id": .string("abc")]),
    ("music.playlist_tracks", ["playlist_id": .string(listID.lowercased())]),
    ("music.playlist_create", ["name": .string(" ")]),
    ("music.playlist_create", ["name": .string("a\nb")]),
    ("music.playlist_create", ["name": .string(String(repeating: "a", count: 201))]),
    ("music.playlist_import", [:]),
    ("music.playlist_import", ["path": .string("rel.xml")]),
    ("music.playlist_import", ["path": .string("/x.xml"), "parent_id": .string("bad")]),
    ("music.playlist_import", ["path": .string("/x.xml"), "name": .string("Extra")]),
    ("music.playlist_add", ["playlist_id": .string(listID), "track_ids": .array([])]),
    ("music.playlist_add",
     ["playlist_id": .string(listID), "track_ids": .array([.string(idA)]),
      "source_playlist_id": .string(idB.lowercased())]),
    ("music.playlist_add",
     ["playlist_id": .string(listID), "track_ids": .array([.string(idA)]),
      "source_playlist_id": .null]),
    ("music.playlist_remove",
     ["playlist_id": .string(listID), "track_ids": .array([.string(idA)]),
      "source_playlist_id": .string(idB)]),
    ("music.playlist_add",
     ["playlist_id": .string(listID), "track_ids": .array([.string(idA), .string(idA)])]),
    ("music.playlist_add",
     ["playlist_id": .string(listID),
      "track_ids": .array(Array(repeating: JSONValue.string(idA), count: 201))]),
    ("music.track_update", ["track_ids": .array([.string(idA)])]),
    ("music.track_update", ["track_ids": .array([.string(idA)]), "rating": .number(30)]),
    ("music.track_update", ["track_ids": .array([.string(idA)]), "favorited": .string("yes")]),
    ("music.artwork_set", ["track_ids": .array([.string(idA)]), "path": .string("rel.png")]),
    ("music.control", ["action": .string("shuffle")]),
    ("music.control", ["action": .string("pause"), "playlist_id": .string(listID)]),
    ("music.control",
     ["action": .string("play"), "playlist_id": .string(listID), "track_id": .string(idA)]),
  ] {
    #expect(throws: BridgeError.self) { try musicRequest(method, args) }
  }
  #expect(MusicLimits.deadline(.musicArtworkMissing) == 180)
  #expect(MusicLimits.deadline(.musicStatus) == 10)
  #expect(ExecutionDeadline.seconds(for: try musicRequest(
    "music.playlist_import", ["path": .string("/playlist.xml")])) == 60)
  #expect(ExecutionDeadline.seconds(for: try musicRequest("music.playlist_add", [
    "playlist_id": .string(listID), "track_ids": .array([.string(idA)]),
  ])) == 120)
  #expect(AppleScriptMusicRunner.errorCode(-27004) == "unsupported")
  #expect(AppleScriptMusicRunner.errorCode(-1743) == "unauthorized")
  _ = try musicRequest("music.control", ["action": .string("play"), "track_id": .string(idA), "shuffle": .bool(true)])
}
