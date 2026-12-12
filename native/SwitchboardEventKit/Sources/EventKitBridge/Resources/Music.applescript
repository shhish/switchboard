-- Immutable resource. Caller values arrive only as Apple Event descriptors.
-- Errors: -27001 resource denied, -27002 not found, -27003 invalid, -27004 unsupported.
use scripting additions

on rangeFor(total, offsetN, limitN)
  set a to offsetN + 1
  set b to offsetN + limitN
  if b > total then set b to total
  return {a, b}
end rangeFor

-- Music's ranged references ("tracks 1 thru 1000") drop or lose items, so always fetch
-- whole lists in one Apple Event and slice locally. a/b are 1-based and inclusive; a = 0
-- returns every row.
on sliceOf(values, a, b)
  if a = 0 then return values
  return items a thru b of values
end sliceOf

on trackColumns(theTracks, a, b)
  tell application "/System/Applications/Music.app"
    set cols to {persistent ID, name, artist, album, album artist, genre, year, duration, played count, skipped count, rating, favorited, disliked, date added, played date, kind, cloud status} of theTracks
  end tell
  set out to {}
  repeat with col in cols
    set end of out to my sliceOf(contents of col, a, b)
  end repeat
  return {|ids|:item 1 of out, |names|:item 2 of out, |artists|:item 3 of out, |albums|:item 4 of out, |album_artists|:item 5 of out, |genres|:item 6 of out, |years|:item 7 of out, |durations|:item 8 of out, |plays|:item 9 of out, |skips|:item 10 of out, |ratings|:item 11 of out, |favorited|:item 12 of out, |disliked|:item 13 of out, |added|:item 14 of out, |played|:item 15 of out, |kinds|:item 16 of out, |clouds|:item 17 of out}
end trackColumns

on listTracks(offsetN, limitN)
  with timeout of 60 seconds
    tell application "/System/Applications/Music.app"
      set lp to library playlist 1
      set total to count of tracks of lp
    end tell
    if offsetN ≥ total then return {|total|:total, |empty|:true}
    set {a, b} to my rangeFor(total, offsetN, limitN)
    tell application "/System/Applications/Music.app" to set theTracks to a reference to (every track of library playlist 1)
    return {|total|:total} & my trackColumns(theTracks, a, b)
  end timeout
end listTracks

on getTracks(trackIds)
  -- Rows for specific IDs (now playing, control). Missing IDs are skipped.
  set out to {}
  tell application "/System/Applications/Music.app"
    repeat with tid in trackIds
      set matches to (a reference to (every track of library playlist 1 whose persistent ID is (contents of tid)))
      if (count of matches) > 0 then set end of out to my trackColumns(matches, 0, 0)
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
  tell application "/System/Applications/Music.app" to set libraryP to a reference to library playlist 1
  return my findTrackInPlaylist(tid, libraryP)
end findTrack

on findTrackInPlaylist(tid, srcPlaylist)
  tell application "/System/Applications/Music.app"
    set matches to (every track of srcPlaylist whose persistent ID is tid)
    if (count of matches) = 0 then return missing value
    return item 1 of matches
  end tell
end findTrackInPlaylist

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
    -- Folder playlists are a separate class: "every user playlist" omits them.
    tell application "/System/Applications/Music.app" to set ps to (every folder playlist) & (every user playlist)
    repeat with p in ps
      set end of out to my playlistRecord(contents of p)
    end repeat
    return {|playlists|:out}
  end timeout
end listPlaylists

on playlistTracks(pid, offsetN, limitN)
  with timeout of 60 seconds
    set p to my findPlaylist(pid)
    tell application "/System/Applications/Music.app" to set allIds to persistent ID of every track of p
    set total to count allIds
    if offsetN ≥ total then return {|total|:total, |ids|:{}}
    set {a, b} to my rangeFor(total, offsetN, limitN)
    return {|total|:total, |ids|:items a thru b of allIds}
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

on importPlaylist(posixPath, newName, parentId)
  with timeout of 60 seconds
    if parentId is not "" then
      set folderP to my findPlaylist(parentId)
      my requireKind(folderP, {"folder"})
    end if
    tell application "/System/Applications/Music.app"
      set existingIds to persistent ID of every user playlist
      add (POSIX file posixPath)
      set p to missing value
      repeat with candidate in (every user playlist whose name is newName)
        set candidateId to persistent ID of candidate
        considering case
          if (name of candidate is newName) and (existingIds does not contain candidateId) then
            if p is not missing value then error "Ambiguous import" number -27002
            set p to contents of candidate
          end if
        end considering
      end repeat
      if p is missing value then error "Missing" number -27002
      my requireKind(p, {"smart"})
      if parentId is not "" then
        set newId to persistent ID of p
        move p to folderP
        set p to my findPlaylist(newId)
      end if
    end tell
    return {|playlist|:my playlistRecord(p)}
  end timeout
end importPlaylist

on renamePlaylist(pid, newName)
  with timeout of 60 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user", "smart", "folder"})
    tell application "/System/Applications/Music.app" to set name of p to newName
    return {|playlist|:my playlistRecord(p)}
  end timeout
end renamePlaylist

on addTracks(pid, trackIds, sourceId)
  with timeout of 120 seconds
    set p to my findPlaylist(pid)
    my requireKind(p, {"user"})
    if sourceId is "" then
      tell application "/System/Applications/Music.app" to set srcPlaylist to a reference to library playlist 1
    else
      set srcPlaylist to my findPlaylist(sourceId)
      my requireKind(srcPlaylist, {"user", "smart"})
    end if
    set addedCount to 0
    set missingIds to {}
    repeat with tid in trackIds
      set t to my findTrackInPlaylist(contents of tid, srcPlaylist)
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
