import Foundation

extension Operation {
  public var isMusic: Bool { rawValue.hasPrefix("music.") }
}

public enum MusicLimits {
  public static let maxTracksPerCall = 200
  public static let maxArtworkTracks = 50
  public static let maxPage = 1000
  public static let maxImageBytes = 10 * 1024 * 1024
  static let maxPlaylistImportBytes = 64 * 1024
  public static let actions: Set<String> = ["play", "pause", "playpause", "next", "previous", "stop"]

  public static func deadline(_ method: Operation) -> Double? {
    switch method {
    case .musicStatus, .musicNowPlaying: return 10
    case .musicAccess, .musicArtworkMissing: return 180
    case .musicControl: return 30
    case .musicPlaylistAdd, .musicPlaylistRemove, .musicTrackUpdate, .musicTracksDelete,
      .musicArtworkSet:
      return 120
    case .musicTracks, .musicPlaylists, .musicPlaylistTracks, .musicPlaylistCreate,
      .musicPlaylistImport, .musicPlaylistRename, .musicPlaylistDelete, .musicArtworkExport:
      return 60
    default: return nil
    }
  }

  public static func isID(_ value: String) -> Bool {
    value.count == 16 && value.unicodeScalars.allSatisfy { "0123456789ABCDEF".unicodeScalars.contains($0) }
  }

  static func isName(_ value: String) -> Bool {
    !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.count <= 200
      && !value.unicodeScalars.contains { CharacterSet.controlCharacters.contains($0) }
  }
}

extension Request {
  private func musicIDs(_ key: String, max: Int) throws -> [String] {
    guard case .array(let values) = args[key], (1...max).contains(values.count),
      let ids = strings(key), ids.count == values.count, ids.allSatisfy(MusicLimits.isID),
      Set(ids).count == ids.count
    else { throw BridgeError("invalid_arguments") }
    return ids
  }

  private func musicID(_ key: String) throws {
    guard let id = text(key), MusicLimits.isID(id) else { throw BridgeError("invalid_arguments") }
  }

  private func musicPage() throws {
    if args["offset"] != nil {
      guard let n = number("offset"), (0...1_000_000).contains(n) else {
        throw BridgeError("invalid_arguments")
      }
    }
    if args["limit"] != nil {
      guard let n = number("limit"), (1...MusicLimits.maxPage).contains(n) else {
        throw BridgeError("invalid_arguments")
      }
    }
  }

  private func musicFields(_ allowed: Set<String>, required: Set<String> = []) throws {
    let keys = Set(args.keys)
    guard keys.isSubset(of: allowed), required.isSubset(of: keys) else {
      throw BridgeError("invalid_arguments")
    }
  }

  private func musicFlag(_ key: String) throws {
    guard args[key] == nil || { if case .bool = args[key]! { return true } else { return false } }()
    else { throw BridgeError("invalid_arguments") }
  }

  private func musicPath() throws {
    guard let path = text("path"), path.hasPrefix("/"), path.count <= 1024,
      !path.contains("\u{0}")
    else { throw BridgeError("invalid_arguments") }
  }

  func validateMusic() throws {
    switch method {
    case .musicStatus, .musicAccess, .musicArtworkMissing, .musicPlaylists, .musicNowPlaying:
      try musicFields([])
    case .musicTracks:
      try musicFields(["offset", "limit"])
      try musicPage()
    case .musicPlaylistTracks:
      try musicFields(["playlist_id", "offset", "limit"], required: ["playlist_id"])
      try musicID("playlist_id")
      try musicPage()
    case .musicPlaylistCreate:
      try musicFields(["name", "parent_id"], required: ["name"])
      guard let name = text("name"), MusicLimits.isName(name) else {
        throw BridgeError("invalid_arguments")
      }
      if args["parent_id"] != nil { try musicID("parent_id") }
    case .musicPlaylistImport:
      try musicFields(["path", "parent_id"], required: ["path"])
      try musicPath()
      if args["parent_id"] != nil { try musicID("parent_id") }
    case .musicPlaylistRename:
      try musicFields(["playlist_id", "name"], required: ["playlist_id", "name"])
      try musicID("playlist_id")
      guard let name = text("name"), MusicLimits.isName(name) else {
        throw BridgeError("invalid_arguments")
      }
    case .musicPlaylistAdd, .musicPlaylistRemove:
      var allowed: Set<String> = ["playlist_id", "track_ids"]
      if method == .musicPlaylistAdd { allowed.insert("source_playlist_id") }
      try musicFields(allowed, required: ["playlist_id", "track_ids"])
      try musicID("playlist_id")
      if args["source_playlist_id"] != nil { try musicID("source_playlist_id") }
      _ = try musicIDs("track_ids", max: MusicLimits.maxTracksPerCall)
    case .musicPlaylistDelete:
      try musicFields(["playlist_id"], required: ["playlist_id"])
      try musicID("playlist_id")
    case .musicTrackUpdate:
      try musicFields(["track_ids", "rating", "favorited", "disliked"], required: ["track_ids"])
      _ = try musicIDs("track_ids", max: MusicLimits.maxTracksPerCall)
      guard args.count > 1 else { throw BridgeError("invalid_arguments") }
      if args["rating"] != nil {
        guard let rating = number("rating"), (0...100).contains(rating), rating % 20 == 0 else {
          throw BridgeError("invalid_arguments")
        }
      }
      try musicFlag("favorited")
      try musicFlag("disliked")
    case .musicTracksDelete:
      try musicFields(["track_ids"], required: ["track_ids"])
      _ = try musicIDs("track_ids", max: MusicLimits.maxTracksPerCall)
    case .musicArtworkExport:
      try musicFields(["track_id"], required: ["track_id"])
      try musicID("track_id")
    case .musicArtworkSet:
      try musicFields(["track_ids", "path"], required: ["track_ids", "path"])
      _ = try musicIDs("track_ids", max: MusicLimits.maxArtworkTracks)
      try musicPath()
    case .musicControl:
      try musicFields(["action", "playlist_id", "track_id", "shuffle"], required: ["action"])
      guard let action = text("action"), MusicLimits.actions.contains(action) else {
        throw BridgeError("invalid_arguments")
      }
      if args["playlist_id"] != nil { try musicID("playlist_id") }
      if args["track_id"] != nil { try musicID("track_id") }
      let targets = (args["playlist_id"] != nil ? 1 : 0) + (args["track_id"] != nil ? 1 : 0)
      guard targets == 0 || (action == "play" && targets == 1) else {
        throw BridgeError("invalid_arguments")
      }
      try musicFlag("shuffle")
    default: throw BridgeError("invalid_arguments")
    }
  }
}
