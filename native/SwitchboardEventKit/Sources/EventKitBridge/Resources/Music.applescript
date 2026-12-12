-- Immutable resource. Caller values arrive only as Apple Event descriptors.
-- Errors: -27001 resource denied, -27002 not found, -27003 invalid, -27004 unsupported.
use scripting additions

on rangeFor(total, offsetN, limitN)
  set a to offsetN + 1
  set b to offsetN + limitN
  if b > total then set b to total
  return {a, b}
end rangeFor

on trackColumns(theTracks)
  tell application "/System/Applications/Music.app"
    set cols to {persistent ID, name, artist, album, album artist, genre, year, duration, played count, skipped count, rating, favorited, disliked, date added, played date, kind} of theTracks
    set cloudValues to cloud status of theTracks
  end tell
  return {|ids|:item 1 of cols, |names|:item 2 of cols, |artists|:item 3 of cols, |albums|:item 4 of cols, |album_artists|:item 5 of cols, |genres|:item 6 of cols, |years|:item 7 of cols, |durations|:item 8 of cols, |plays|:item 9 of cols, |skips|:item 10 of cols, |ratings|:item 11 of cols, |favorited|:item 12 of cols, |disliked|:item 13 of cols, |added|:item 14 of cols, |played|:item 15 of cols, |kinds|:item 16 of cols, |clouds|:cloudValues}
end trackColumns

on listTracks(offsetN, limitN)
  with timeout of 60 seconds
    tell application "/System/Applications/Music.app"
      set lp to library playlist 1
      set total to count of tracks of lp
    end tell
    if offsetN ≥ total then return {|total|:total, |empty|:true}
    set {a, b} to my rangeFor(total, offsetN, limitN)
    tell application "/System/Applications/Music.app" to set theTracks to a reference to (tracks a thru b of library playlist 1)
    return {|total|:total} & my trackColumns(theTracks)
  end timeout
end listTracks

on getTracks(trackIds)
  -- Rows for specific IDs (now playing, control). Missing IDs are skipped.
  set out to {}
  tell application "/System/Applications/Music.app"
    repeat with tid in trackIds
      set matches to (a reference to (every track of library playlist 1 whose persistent ID is (contents of tid)))
      if (count of matches) > 0 then set end of out to my trackColumns(matches)
    end repeat
  end tell
  return {|rows|:out}
end getTracks

on artworkMissing()
  with timeout of 180 seconds
    set out to {}
    tell application "/System/Applications/Music.app"
      set lp to library playlist 1
      set ids to persistent ID of every track of lp
      repeat with i from 1 to count ids
        if (count of artworks of track i of lp) = 0 then set end of out to item i of ids
      end repeat
    end tell
    return {|ids|:out}
  end timeout
end artworkMissing

on findPlaylist(pid)
  tell application "/System/Applications/Music.app"
    set matches to (every playlist whose persistent ID is pid)
    if (count of matches) = 0 then error "Missing" number -27002
    return item 1 of matches
  end tell
end findPlaylist

on findTrack(tid)
  tell application "/System/Applications/Music.app"
    set matches to (every track of library playlist 1 whose persistent ID is tid)
    if (count of matches) = 0 then return missing value
    return item 1 of matches
  end tell
end findTrack

on playlistKind(p)
  tell application "/System/Applications/Music.app"
    set c to class of p
    if c is library playlist then return "special"
    if c is folder playlist then return "folder"
    if c is not user playlist then return "special"
    if (special kind of p) is not none then return "special"
    if smart of p then return "smart"
    return "user"
  end tell
end playlistKind

on playlistRecord(p)
  tell application "/System/Applications/Music.app"
    set kindText to my playlistKind(p)
    set specialText to "none"
    set parentId to ""
    set isShared to false
    if class of p is user playlist or class of p is folder playlist then
      set specialText to special kind of p
      set isShared to shared of p
      try
        set parentId to persistent ID of parent of p
      end try
    else if class of p is library playlist then
      set specialText to "library"
    end if
    return {|id|:persistent ID of p, |name|:name of p, |kind|:kindText, |special|:specialText, |parent_id|:parentId, |tracks|:(count of tracks of p), |duration_s|:(duration of p), |shared|:isShared}
  end tell
end playlistRecord

on listPlaylists()
  with timeout of 60 seconds
    set out to {}
    tell application "/System/Applications/Music.app" to set ps to every user playlist
    repeat with p in ps
      set end of out to my playlistRecord(contents of p)
    end repeat
    return {|playlists|:out}
  end timeout
end listPlaylists

on playlistTracks(pid, offsetN, limitN)
  with timeout of 60 seconds
    set p to my findPlaylist(pid)
    tell application "/System/Applications/Music.app"
      set total to count of tracks of p
      if offsetN ≥ total then return {|total|:total, |ids|:{}}
      set {a, b} to my rangeFor(total, offsetN, limitN)
      return {|total|:total, |ids|:persistent ID of tracks a thru b of p}
    end tell
  end timeout
end playlistTracks

on requireKind(p, allowed)
  if allowed does not contain my playlistKind(p) then error "Denied" number -27001
end requireKind

on createPlaylist(newName, parentId)
  with timeout of 60 seconds
    tell application "/System/Applications/Music.app"
      if parentId is "" then
        set p to make new user playlist with properties {name:newName}
      else
        set folderP to my findPlaylist(parentId)
        my requireKind(folderP, {"folder"})
        set p to make new user playlist with properties {name:newName}
        set newId to persistent ID of p
        -- Moving replaces the object reference; the persistent ID survives.
        move p to folderP
        set p to my findPlaylist(newId)
      end if
    end tell
    return {|playlist|:my playlistRecord(p)}
  end timeout
end createPlaylist

on renamePlaylist(pid, newName)
  with timeout of 60 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user", "smart", "folder"})
    tell application "/System/Applications/Music.app" to set name of p to newName
    return {|playlist|:my playlistRecord(p)}
  end timeout
end renamePlaylist

on addTracks(pid, trackIds)
  with timeout of 120 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user"})
    set addedCount to 0
    set missingIds to {}
    repeat with tid in trackIds
      set t to my findTrack(contents of tid)
      if t is missing value then
        set end of missingIds to contents of tid
      else
        tell application "/System/Applications/Music.app" to duplicate t to p
        set addedCount to addedCount + 1
      end if
    end repeat
    return {|added|:addedCount, |missing|:missingIds}
  end timeout
end addTracks

on removeTracks(pid, trackIds)
  with timeout of 120 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user"})
    set removedCount to 0
    set missingIds to {}
    repeat with tid in trackIds
      tell application "/System/Applications/Music.app"
        set matches to (every track of p whose persistent ID is (contents of tid))
        set n to count of matches
        if n = 0 then
          set end of missingIds to contents of tid
        else
          delete (every track of p whose persistent ID is (contents of tid))
          set removedCount to removedCount + n
        end if
      end tell
    end repeat
    return {|removed|:removedCount, |missing|:missingIds}
  end timeout
end removeTracks

on deletePlaylist(pid)
  with timeout of 60 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user", "folder"})
    tell application "/System/Applications/Music.app"
      if class of p is folder playlist then
        if (count of (every playlist whose persistent ID of parent is pid)) > 0 then error "Folder not empty" number -27001
      end if
      delete p
    end tell
    return {|deleted|:true}
  end timeout
end deletePlaylist

-- ratingValue -1 leaves rating; favoriteMode/dislikeMode: -1 leave, 0 false, 1 true.
on updateTracks(trackIds, ratingValue, favoriteMode, dislikeMode)
  with timeout of 120 seconds
    set updatedCount to 0
    set missingIds to {}
    repeat with tid in trackIds
      set t to my findTrack(contents of tid)
      if t is missing value then
        set end of missingIds to contents of tid
      else
        tell application "/System/Applications/Music.app"
          if ratingValue ≥ 0 then set rating of t to ratingValue
          if favoriteMode ≥ 0 then set favorited of t to (favoriteMode = 1)
          if dislikeMode ≥ 0 then set disliked of t to (dislikeMode = 1)
        end tell
        set updatedCount to updatedCount + 1
      end if
    end repeat
    return {|updated|:updatedCount, |missing|:missingIds}
  end timeout
end updateTracks

on deleteTracks(trackIds)
  with timeout of 120 seconds
    set deletedCount to 0
    set missingIds to {}
    repeat with tid in trackIds
      set t to my findTrack(contents of tid)
      if t is missing value then
        set end of missingIds to contents of tid
      else
        tell application "/System/Applications/Music.app" to delete t
        set deletedCount to deletedCount + 1
      end if
    end repeat
    return {|deleted|:deletedCount, |missing|:missingIds}
  end timeout
end deleteTracks

on exportArtwork(tid)
  with timeout of 60 seconds
    set t to my findTrack(tid)
    if t is missing value then error "Missing" number -27002
    tell application "/System/Applications/Music.app"
      if (count of artworks of t) = 0 then error "No artwork" number -27002
      set a to artwork 1 of t
      return {|data|:data of a, |format|:format of a}
    end tell
  end timeout
end exportArtwork

on setArtwork(trackIds, imageData)
  with timeout of 120 seconds
    set updatedCount to 0
    set missingIds to {}
    set failedIds to {}
    repeat with tid in trackIds
      set t to my findTrack(contents of tid)
      if t is missing value then
        set end of missingIds to contents of tid
      else
        try
          tell application "/System/Applications/Music.app" to set data of artwork 1 of t to imageData
          set updatedCount to updatedCount + 1
        on error errorText number errorNumber
          if errorNumber is -1712 then error errorText number errorNumber
          set end of failedIds to contents of tid
        end try
      end if
    end repeat
    return {|updated|:updatedCount, |missing|:missingIds, |failed|:failedIds}
  end timeout
end setArtwork

on nowPlaying()
  with timeout of 10 seconds
    tell application "/System/Applications/Music.app"
      set stateText to player state
      set trackId to ""
      set playlistId to ""
      set positionValue to missing value
      try
        set trackId to persistent ID of current track
        set positionValue to player position
      end try
      try
        set playlistId to persistent ID of current playlist
      end try
      return {|state|:stateText, |track_id|:trackId, |playlist_id|:playlistId, |position_s|:positionValue, |shuffle|:shuffle enabled, |repeat|:song repeat, |volume|:sound volume}
    end tell
  end timeout
end nowPlaying

on control(actionName, pid, tid, shuffleMode)
  with timeout of 30 seconds
    tell application "/System/Applications/Music.app"
      if shuffleMode ≥ 0 then set shuffle enabled to (shuffleMode = 1)
      if actionName is "play" then
        if pid is not "" then
          play my findPlaylist(pid)
        else if tid is not "" then
          set t to my findTrack(tid)
          if t is missing value then error "Missing" number -27002
          play t
        else
          play
        end if
      else if actionName is "pause" then
        pause
      else if actionName is "playpause" then
        playpause
      else if actionName is "next" then
        next track
      else if actionName is "previous" then
        previous track
      else if actionName is "stop" then
        stop
      else
        error "Invalid" number -27003
      end if
    end tell
    return my nowPlaying()
  end timeout
end control
