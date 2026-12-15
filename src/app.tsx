async function main() {
  while (!Spicetify?.showNotification) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }

  const COMPANION_SERVICE_URL = "http://127.0.0.1:8937";
  const PLAYLIST_PAGE_SIZE = 50;
  const JOB_POLL_INTERVAL_MS = 3000;

  type DownloadMetadata = {
    title: string;
    artist: string;
    artists?: string[];
    album?: string;
    album_uri?: string;
    album_artist?: string;
    album_artists?: string[];
    track_number?: number;
    total_tracks?: number;
    disc_number?: number;
    total_discs?: number;
    duration_ms?: number;
    art_url?: string;
    year?: string;
    date?: string;
    original_date?: string;
    spotify_url?: string;
    explicit?: boolean;
    isrc?: string;
    composer?: string;
    genre?: string;
    label?: string;
    copyright?: string;
    bpm?: number;
    key?: string;
    comment?: string;
    compilation?: boolean;
  };

  type CollectionKind = "playlist" | "album";

  type CollectionDownload = {
    kind: CollectionKind;
    uri: string;
    name: string;
    tracks: DownloadMetadata[];
    skipped: number;
  };

  function firstNonEmpty(...values: unknown[]): string {
    for (const value of values) {
      if (typeof value === "string" && value.trim()) return value.trim();
    }
    return "";
  }

  function asNumber(value: unknown): number | undefined {
    if (typeof value === "number" && Number.isFinite(value)) return value;
    if (typeof value === "string" && value.trim()) {
      const parsed = Number(value);
      if (Number.isFinite(parsed)) return parsed;
    }
    return undefined;
  }

  function getSpotifyTrackUrl(uri: string): string {
    return `https://open.spotify.com/track/${uri.split(":").pop()}`;
  }

  const SPOTIFY_ID_RE = /^[0-9A-Za-z]{22}$/;
  const PLACEHOLDER_ALBUM_RE = /^(album|álbum|playlist|track|faixa)\s+[0-9A-Za-z]{22}$/i;
  const GENERIC_ALBUM_NAMES = new Set([
    "album",
    "álbum",
    "unknown",
    "desconhecido",
    "unknown album",
    "untitled",
    "sem nome",
    "sem título",
    "no album",
  ]);

  const composerCache = new Map<string, string[]>();

  function normalizeRoleName(value: unknown): string {
    return String(value ?? "")
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .trim();
  }

  function isComposerRole(roleGroupName: unknown, roleName: unknown): boolean {
    const rg = normalizeRoleName(roleGroupName);
    const role = normalizeRoleName(roleName);
    const groupOk = ["compos", "letra", "writ", "song", "autor"].some((k) => rg.includes(k));
    const roleOk = ["compos", "letr", "writ", "author", "lyric"].some((k) => role.includes(k));
    return groupOk || roleOk;
  }

  async function getTrackComposers(uri: string): Promise<string[]> {
    const cached = composerCache.get(uri);
    if (cached) return cached;

    const definition = Spicetify.GraphQL.Definitions?.queryTrackCreditsGroupedModal;
    if (!definition) {
      composerCache.set(uri, []);
      return [];
    }

    try {
      const response = await Spicetify.GraphQL.Request(definition, { trackUri: uri, locale: "" });
      const items = response?.data?.trackUnion?.creditsTrait?.contributors?.items ?? [];
      const seen = new Set<string>();
      const composers: string[] = [];
      for (const item of items) {
        const name = String(item?.name ?? "").trim();
        if (!name) continue;
        if (!isComposerRole(item?.roleGroup?.name, item?.role)) continue;
        const key = name.toLocaleLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        composers.push(name);
      }
      composerCache.set(uri, composers);
      return composers;
    } catch {
      // Credits are optional; don't fail the download.
      composerCache.set(uri, []);
      return [];
    }
  }

  async function applySpotifyComposers(tracks: DownloadMetadata[], trackUris: string[]): Promise<void> {
    const missing: Array<{ uri: string; track: DownloadMetadata }> = [];
    for (let i = 0; i < tracks.length; i++) {
      const track = tracks[i];
      if (track.composer) continue;
      const uri = trackUris[i] || track.spotify_url?.match(/track\/([A-Za-z0-9]+)/)?.[0];
      const trackUri = uri?.startsWith("spotify:track:")
        ? uri
        : (track.spotify_url?.match(/([A-Za-z0-9]{22})/)?.[1] ? `spotify:track:${track.spotify_url!.match(/([A-Za-z0-9]{22})/)![1]}` : "");
      if (!trackUri) continue;
      missing.push({ uri: trackUri, track });
    }

    const concurrency = 6;
    for (let start = 0; start < missing.length; start += concurrency) {
      await Promise.all(
        missing.slice(start, start + concurrency).map(async ({ uri, track }) => {
          const composers = await getTrackComposers(uri);
          if (composers.length) {
            track.composer = composers.join(", ");
          }
        })
      );
    }
  }

  function isPlaceholderAlbumName(value: unknown): boolean {
    const text = typeof value === "string" ? value.trim() : "";
    if (!text) return true;
    if (SPOTIFY_ID_RE.test(text)) return true;
    if (PLACEHOLDER_ALBUM_RE.test(text)) return true;
    return GENERIC_ALBUM_NAMES.has(text.toLowerCase());
  }

  // Spotify returns copyright as { totalCount, items: [{ type, untyped, text }] }.
  // The desktop client renders each item with a © / ℗ prefix derived from its
  // type, exactly like the album page does, so do the same here.
  function formatSpotifyCopyright(raw: any): string | undefined {
    const lines: string[] = [];

    const pushItem = (item: any) => {
      const text = typeof item === "string" ? item.trim() : firstNonEmpty(item?.text);
      if (!text) return;

      if (typeof item === "string" || item?.untyped || !item?.type) {
        lines.push(text);
        return;
      }

      const type = String(item.type);
      const body =
        text
          .replace(/^(\(C\)\s+)/i, "")
          .replace(/^(\(P\)\s+)/i, "")
          .replace(/^(©\s*)/, "")
          .replace(/^(℗\s*)/, "")
          .trim() || text;

      if (type === "C" || type === "COPYRIGHT_TYPE_C") lines.push(`© ${body}`);
      else if (type === "P" || type === "COPYRIGHT_TYPE_P") lines.push(`℗ ${body}`);
      else lines.push(`(${type}) ${body}`);
    };

    if (typeof raw === "string") {
      if (raw.trim()) lines.push(raw.trim());
    } else if (Array.isArray(raw)) {
      raw.forEach(pushItem);
    } else if (raw && typeof raw === "object") {
      const items = Array.isArray(raw.items) ? raw.items : [];
      items.forEach(pushItem);
    }

    const unique = Array.from(new Set(lines.filter(Boolean)));
    return unique.length ? unique.join("\n") : undefined;
  }

  function parseSpotifyUri(uri: string | undefined): Spicetify.URI | null {
    if (!uri) return null;
    try {
      return Spicetify.URI.fromString(uri);
    } catch {
      return null;
    }
  }

  function resolveContextUri(uris: string[], contextUri: string | undefined, allowedTypes: string[]): string | null {
    for (const candidate of [uris[0], contextUri]) {
      const uri = parseSpotifyUri(candidate);
      if (uri && allowedTypes.includes(uri.type)) {
        return uri.toURI();
      }
    }
    return null;
  }

  function mapArtistNames(items: any[] | undefined): string[] {
    if (!Array.isArray(items)) return [];
    return items
      .map((artist: any) => firstNonEmpty(artist?.profile?.name, artist?.name, artist?.title))
      .filter(Boolean);
  }

  async function checkServiceHealth(): Promise<boolean> {
    try {
      const controller = new AbortController();
      setTimeout(() => controller.abort(), 3000);
      const response = await fetch(`${COMPANION_SERVICE_URL}/health`, {
        method: "GET",
        signal: controller.signal,
      });
      return response.ok;
    } catch {
      return false;
    }
  }

  function stripUndefined<T extends Record<string, any>>(value: T): T {
    const result: Record<string, any> = {};
    for (const [key, entry] of Object.entries(value)) {
      if (entry !== undefined) result[key] = entry;
    }
    return result as T;
  }

  function collectObjects(root: any, depth = 0, seen = new Set<any>()): any[] {
    if (!root || typeof root !== "object" || depth > 8 || seen.has(root)) return [];
    seen.add(root);

    const collected: any[] = [root];
    for (const value of Object.values(root)) {
      if (Array.isArray(value)) {
        for (const entry of value) collected.push(...collectObjects(entry, depth + 1, seen));
      } else if (value && typeof value === "object") {
        collected.push(...collectObjects(value, depth + 1, seen));
      }
    }
    return collected;
  }

  function findTrackNode(response: any, uri: string): any | null {
    const trackId = uri.split(":").pop();
    const matches = collectObjects(response).filter((node) => {
      const nodeUri = firstNonEmpty(node?.uri, node?.entityUri, node?.trackUri, node?.itemUri);
      return !!nodeUri && (nodeUri === uri || (!!trackId && nodeUri.includes(trackId)));
    });

    return (
      matches.find(
        (node) =>
          node?.albumOfTrack ||
          node?.album ||
          node?.trackDuration ||
          node?.discNumber !== undefined ||
          node?.trackNumber !== undefined
      ) ??
      matches[0] ??
      null
    );
  }

  function extractTrackMetadata(response: any, uri: string): Partial<DownloadMetadata> | null {
    const node = findTrackNode(response, uri);
    if (!node) return null;

    const albumNode =
      node?.albumOfTrack ??
      node?.album ??
      node?.albumV2?.data ??
      node?.albumUnion?.data ??
      null;
    const artists = mapArtistNames(
      node?.artists?.items ??
        node?.artists ??
        node?.firstArtist?.items ??
        node?.identityTrait?.contributors?.items ??
        node?.contributors?.items
    );
    const albumArtists = mapArtistNames(
      albumNode?.artists?.items ??
        albumNode?.artists ??
        albumNode?.identityTrait?.contributors?.items
    );
    const releaseDate = firstNonEmpty(
      albumNode?.date?.isoString,
      albumNode?.releaseDate?.isoString,
      albumNode?.releaseDate,
      node?.releaseDate?.isoString,
      node?.releaseDate,
      node?.albumOfTrack?.date?.isoString
    );
    const artUrl =
      getBestImageUrl(albumNode?.coverArt?.sources) ??
      getBestImageUrl(albumNode?.coverArt?.image?.data?.sources) ??
      getBestImageUrl(node?.visualIdentityTrait?.squareCoverImage?.image?.data?.sources);

    const rawDuration = asNumber(
      node?.trackDuration?.totalMilliseconds ??
        node?.duration?.totalMilliseconds ??
        node?.duration?.milliseconds ??
        node?.duration
    );
    const durationMs =
      rawDuration !== undefined && rawDuration > 0 && rawDuration < 1000
        ? rawDuration * 1000
        : rawDuration;

    const title = firstNonEmpty(node?.name, node?.title, node?.identityTrait?.name);
    const totalTracks = asNumber(
      albumNode?.tracks?.totalCount ?? albumNode?.tracksV2?.totalCount ?? albumNode?.totalTracks
    );
    const totalDiscs = asNumber(
      albumNode?.discs?.totalCount ??
        albumNode?.discsV2?.totalCount ??
        albumNode?.totalDiscs ??
        node?.discCount
    );

    return stripUndefined({
      title: title || undefined,
      artist: artists.join(", ") || undefined,
      artists: artists.length ? artists : undefined,
      album:
        firstNonEmpty(albumNode?.name, albumNode?.title, albumNode?.identityTrait?.name) ||
        undefined,
      album_uri: firstNonEmpty(albumNode?.uri, node?.albumOfTrack?.uri) || undefined,
      album_artist: albumArtists.join(", ") || undefined,
      album_artists: albumArtists.length ? albumArtists : undefined,
      copyright: formatSpotifyCopyright(albumNode?.copyright),
      track_number: asNumber(node?.trackNumber),
      total_tracks: totalTracks,
      disc_number: asNumber(node?.discNumber),
      total_discs: totalDiscs,
      duration_ms: durationMs,
      art_url: artUrl,
      date: releaseDate ? releaseDate.slice(0, 10) : undefined,
      year: releaseDate ? releaseDate.slice(0, 4) : undefined,
      spotify_url: getSpotifyTrackUrl(uri),
      explicit: node?.contentRating?.label === "EXPLICIT" || node?.isExplicit === true,
      isrc:
        firstNonEmpty(
          node?.externalIds?.isrc,
          node?.external_ids?.isrc,
          node?.isrc,
          node?.albumOfTrack?.externalIds?.isrc
        ) || undefined,
    });
  }

  async function getTrackMetadata(uri: string): Promise<DownloadMetadata> {
    // Fast path: if this is the currently playing track, use local Player data
    const item = Spicetify.Player.data?.item;
    if (item?.uri === uri) {
      const meta: any = item.metadata ?? {};
      const title = firstNonEmpty(item.name, meta.title, meta.name);
      if (!title) throw new Error("Could not fetch track title");

      const artists = mapArtistNames(item.artists);
      const albumArtists = firstNonEmpty(meta.album_artist_name) ? [meta.album_artist_name] : [];

      return {
        title,
        artist: artists.join(", ") || firstNonEmpty(meta.artist_name, meta["artist_name:1"]),
        artists: artists.length ? artists : undefined,
        album: item.album?.name ?? meta.album_title ?? "",
        album_uri: firstNonEmpty(item.album?.uri, meta.album_uri) || undefined,
        album_artist: meta.album_artist_name ?? "",
        album_artists: albumArtists.length ? albumArtists : undefined,
        track_number: asNumber(meta.album_track_number),
        total_tracks: asNumber(meta.album_track_count),
        disc_number: asNumber(meta.album_disc_number),
        total_discs: asNumber(meta.album_disc_count),
        duration_ms: item.duration?.milliseconds,
        art_url: meta.image_xlarge_url ?? meta.image_large_url ?? meta.image_url,
        year: meta.album_release_year,
        date: meta.album_release_year,
        spotify_url: getSpotifyTrackUrl(uri),
        explicit: item.isExplicit,
        isrc: firstNonEmpty(meta.isrc, meta.external_id) || undefined,
      };
    }

    // For non-playing tracks, try richer sources first so standalone
    // downloads carry album, track number, duration and cover art.
    const attempts: Array<() => Promise<any>> = [];
    const platform = Spicetify.Platform as any;

    if (typeof platform?.TrackAPI?.getTrack === "function") {
      attempts.push(() => platform.TrackAPI.getTrack(uri));
    }

    const getTrackDefinition = Spicetify.GraphQL.Definitions?.getTrack;
    if (getTrackDefinition) {
      attempts.push(() => Spicetify.GraphQL.Request(getTrackDefinition, { uri }));
      attempts.push(() => Spicetify.GraphQL.Request(getTrackDefinition, { trackUri: uri, uri }));
    }

    const decorateDefinition = Spicetify.GraphQL.Definitions?.decorateContextTracks;
    if (decorateDefinition) {
      attempts.push(() => Spicetify.GraphQL.Request(decorateDefinition, { uris: [uri], uri }));
    }

    let partial: Partial<DownloadMetadata> = {};
    for (const attempt of attempts) {
      try {
        const response = await attempt();
        const extracted = extractTrackMetadata(response, uri);
        if (!extracted) continue;

        partial = { ...partial, ...stripUndefined(extracted) };
        if (partial.album && partial.track_number !== undefined && partial.duration_ms !== undefined) {
          break;
        }
      } catch {
        // Try the next metadata source.
      }
    }

    // Guaranteed fallback for title/artist via Spicetify's GraphQL helpers.
    if (!partial.title || !partial.artist) {
      if (Spicetify.GraphQL.Definitions.getTrackName && Spicetify.GraphQL.Definitions.queryTrackArtists) {
        try {
          const [nameRes, artistsRes] = await Promise.all([
            Spicetify.GraphQL.Request(Spicetify.GraphQL.Definitions.getTrackName, {
              trackUri: uri,
              uri,
            }),
            Spicetify.GraphQL.Request(Spicetify.GraphQL.Definitions.queryTrackArtists, {
              trackUri: uri,
              uri,
              locale: "",
              includePrerelease: false,
            }),
          ]);

          const trackUnion = artistsRes?.data?.trackUnion ?? nameRes?.data?.trackUnion;
          const fallbackTitle = firstNonEmpty(
            nameRes?.data?.trackUnion?.name,
            trackUnion?.name,
            trackUnion?.title
          );
          const fallbackArtists = mapArtistNames(
            trackUnion?.firstArtist?.items ?? trackUnion?.artists?.items ?? []
          );

          partial.title = partial.title || fallbackTitle;
          partial.artist = partial.artist || fallbackArtists.join(", ");
          partial.artists = partial.artists ?? (fallbackArtists.length ? fallbackArtists : undefined);
        } catch {
          // Ignore and rely on the caller to surface a clear error.
        }
      }
    }

    const title = firstNonEmpty(partial.title);
    if (!title) throw new Error("Could not fetch track title");

    return {
      ...partial,
      title,
      artist: firstNonEmpty(partial.artist),
      spotify_url: partial.spotify_url ?? getSpotifyTrackUrl(uri),
    };
  }

  function getBestImageUrl(sources: any[] | undefined): string | undefined {
    if (!Array.isArray(sources) || sources.length === 0) return undefined;
    const sorted = [...sources].sort((a, b) => (b?.width ?? b?.maxWidth ?? 0) - (a?.width ?? a?.maxWidth ?? 0));
    return sorted[0]?.url;
  }

  function getPlaylistTrackMetadata(item: any): DownloadMetadata | null {
    const itemV2 = item?.itemV2?.data;
    const itemV3 = item?.itemV3?.data;
    const uri = itemV2?.uri ?? itemV3?.uri;

    if (!uri || !Spicetify.URI.isTrack(uri)) {
      return null;
    }

    const title = itemV2?.name ?? itemV3?.identityTrait?.name ?? "";
    if (!title) return null;

    const artistItems = itemV2?.artists?.items ?? itemV3?.identityTrait?.contributors?.items ?? [];
    const artists = mapArtistNames(artistItems);
    const album = itemV2?.albumOfTrack;
    const albumArtists = mapArtistNames(album?.artists?.items);
    const releaseDate = itemV3?.identityTrait?.contentHierarchyParent?.publishingMetadataTrait?.firstPublishedAt?.isoString;
    const artUrl =
      getBestImageUrl(album?.coverArt?.sources) ??
      getBestImageUrl(itemV3?.visualIdentityTrait?.squareCoverImage?.image?.data?.sources);

    return {
      title,
      artist: artists.join(", "),
      artists: artists.length ? artists : undefined,
      album: album?.name ?? itemV3?.identityTrait?.contentHierarchyParent?.identityTrait?.name,
      album_uri: firstNonEmpty(album?.uri) || undefined,
      album_artist: albumArtists?.join(", "),
      album_artists: albumArtists?.length ? albumArtists : undefined,
      copyright: formatSpotifyCopyright(album?.copyright),
      track_number: itemV2?.trackNumber,
      total_tracks: album?.tracks?.totalCount,
      disc_number: itemV2?.discNumber,
      total_discs: album?.discs?.totalCount,
      duration_ms:
        itemV2?.trackDuration?.totalMilliseconds ??
        (itemV3?.consumptionExperienceTrait?.duration?.seconds
          ? itemV3.consumptionExperienceTrait.duration.seconds * 1000
          : undefined),
      art_url: artUrl,
      year: releaseDate?.slice(0, 4),
      date: releaseDate?.slice(0, 10),
      spotify_url: getSpotifyTrackUrl(uri),
      explicit: itemV2?.contentRating?.label === "EXPLICIT",
      isrc: firstNonEmpty(itemV2?.externalIds?.isrc, itemV2?.isrc) || undefined,
    };
  }

  function getPlaylistName(response: any, uri: string): string {
    return (
      response?.data?.playlistV2?.name ??
      response?.data?.playlistV2?.identityTrait?.name ??
      response?.data?.playlistV2?.metadata?.name ??
      `Playlist ${uri.split(":").pop()}`
    );
  }

  async function getPlaylistTracksFromPlatform(uri: string): Promise<CollectionDownload> {
    const playlistApi = Spicetify.Platform?.PlaylistAPI;
    if (typeof playlistApi?.getPlaylist !== "function") {
      throw new Error("Playlist APIs are unavailable");
    }

    const playlist = await playlistApi.getPlaylist(uri);
    const items = playlist?.contents?.items ?? [];
    const playlistName = firstNonEmpty(
      playlist?.name,
      playlist?.metadata?.name,
      playlist?.identity?.name,
      `Playlist ${uri.split(":").pop()}`
    );
    const trackUris: string[] = items
      .map((item: any) => item?.uri ?? item?.item?.uri ?? item?.track?.uri)
      .filter((itemUri: unknown): itemUri is string =>
        typeof itemUri === "string" && Spicetify.URI.isTrack(itemUri)
      );

    const tracks: DownloadMetadata[] = [];
    let skipped = items.length - trackUris.length;
    const concurrency = 10;

    for (let start = 0; start < trackUris.length; start += concurrency) {
      const results = await Promise.all(
        trackUris.slice(start, start + concurrency).map(async (trackUri) => {
          try {
            return await getTrackMetadata(trackUri);
          } catch {
            return null;
          }
        })
      );
      for (const result of results) {
        if (result) {
          tracks.push(result);
        } else {
          skipped += 1;
        }
      }
    }

    await applyAlbumCopyrights(tracks);
    await applySpotifyComposers(tracks, trackUris);
    return { kind: "playlist", uri, name: playlistName, tracks, skipped };
  }

  async function getPlaylistTracks(uri: string): Promise<CollectionDownload> {
    const fetchPlaylistContents = Spicetify.GraphQL.Definitions.fetchPlaylistContents;
    if (!fetchPlaylistContents) {
      return getPlaylistTracksFromPlatform(uri);
    }

    let offset = 0;
    let totalCount: number | undefined;
    let playlistName = `Playlist ${uri.split(":").pop()}`;
    let skipped = 0;
    const tracks: DownloadMetadata[] = [];

    while (totalCount === undefined || offset < totalCount) {
      const response = await Spicetify.GraphQL.Request(fetchPlaylistContents, {
        uri,
        locale: Spicetify.Locale?.getLocale?.() ?? "",
        offset,
        limit: PLAYLIST_PAGE_SIZE,
      });

      if (response?.errors) {
        throw new Error("No playlist info returned");
      }

      const content = response?.data?.playlistV2?.content;
      const items = content?.items ?? [];
      totalCount = content?.totalCount ?? offset + items.length;
      if (offset === 0) playlistName = getPlaylistName(response, uri);

      for (const item of items) {
        const metadata = getPlaylistTrackMetadata(item);
        if (metadata) {
          tracks.push(metadata);
        } else {
          skipped += 1;
        }
      }

      if (items.length === 0) break;
      offset += items.length;
    }

    await applyAlbumCopyrights(tracks);
    await applySpotifyComposers(tracks, tracks.map((t) => {
      const id = t.spotify_url?.match(/track\/([A-Za-z0-9]+)/)?.[1];
      return id ? `spotify:track:${id}` : "";
    }));
    return { kind: "playlist", uri, name: playlistName, tracks, skipped };
  }

  function getAlbumRoot(response: any): any {
    return (
      response?.data?.albumUnion ??
      response?.data?.album ??
      response?.data?.getAlbum ??
      response?.data?.albumMetadata ??
      response?.data?.entityUnion ??
      response?.data
    );
  }

  function getAlbumName(response: any, uri: string): string {
    const album = getAlbumRoot(response);
    return firstNonEmpty(
      album?.name,
      album?.title,
      album?.metadata?.name,
      album?.identityTrait?.name,
      // The service prefixes album folders with "Album ", so returning the
      // bare id here avoids "Album Album <id>" when metadata is missing.
      uri.split(":").pop()
    );
  }

  function getAlbumArtists(album: any): string[] {
    const candidates = [
      mapArtistNames(album?.artists?.items),
      mapArtistNames(album?.artists),
      mapArtistNames(album?.metadata?.artists?.items),
    ];
    return candidates.find((artists) => artists.length > 0) ?? [];
  }

  function getAlbumReleaseDate(album: any): string {
    return firstNonEmpty(
      album?.date?.isoString,
      album?.releaseDate?.isoString,
      album?.releaseDate,
      album?.metadata?.releaseDate?.isoString,
      album?.metadata?.releaseDate
    );
  }

  function getAlbumArtUrl(album: any): string | undefined {
    return (
      getBestImageUrl(album?.coverArt?.sources) ??
      getBestImageUrl(album?.visualIdentityTrait?.squareCoverImage?.image?.data?.sources) ??
      getBestImageUrl(album?.metadata?.coverArt?.sources)
    );
  }

  function getAlbumTrackContainers(album: any): any[] {
    return [
      album?.tracksV2,
      album?.tracks,
      album?.trackList,
      album?.items,
      album?.data?.tracksV2,
      album?.data?.tracks,
    ].filter(Boolean);
  }

  function extractAlbumTrackItems(response: any): any[] {
    const album = getAlbumRoot(response);
    const directItems: any[] = [];
    for (const container of getAlbumTrackContainers(album)) {
      const items = container?.items ?? container;
      if (Array.isArray(items)) {
        directItems.push(...items);
      } else if (items) {
        directItems.push(items);
      }
    }

    const discItems: any[] = [];
    const discs = album?.discs?.items ?? album?.discs ?? [];
    if (Array.isArray(discs)) {
      for (const disc of discs) {
        const tracks = disc?.tracks?.items ?? disc?.tracks ?? [];
        if (Array.isArray(tracks)) discItems.push(...tracks);
      }
    }

    const uriItems = response?.data?.albumUnion?.trackUris ?? response?.data?.trackUris ?? [];
    const items = [...directItems, ...discItems, ...uriItems];
    return items.filter(Boolean);
  }

  function getAlbumTotalCount(response: any, itemCount: number): number | undefined {
    const album = getAlbumRoot(response);
    for (const container of getAlbumTrackContainers(album)) {
      const total = asNumber(
        container?.totalCount ??
          container?.total ??
          container?.pagingInfo?.totalItems ??
          container?.pagingInfo?.totalCount
      );
      if (total !== undefined) return total;
    }
    return asNumber(album?.tracks?.totalCount ?? album?.tracksV2?.totalCount) ?? (itemCount ? itemCount : undefined);
  }

  function getTrackUriFromAlbumItem(item: any): string {
    if (typeof item === "string" && Spicetify.URI.isTrack(item)) return item;
    return firstNonEmpty(
      item?.uri,
      item?.trackUri,
      item?.track?.uri,
      item?.track?.data?.uri,
      item?.trackV2?.data?.uri,
      item?.itemV2?.data?.uri,
      item?.itemV3?.data?.uri,
      item?.data?.uri
    );
  }

  function getAlbumTrackMetadata(item: any, album: any, totalTracks?: number): DownloadMetadata | null {
    const track = item?.track?.data ?? item?.track ?? item?.trackV2?.data ?? item?.itemV2?.data ?? item?.itemV3?.data ?? item?.data ?? item;
    const uri = getTrackUriFromAlbumItem(item);

    if (!uri || !Spicetify.URI.isTrack(uri)) {
      return null;
    }

    const title = firstNonEmpty(track?.name, track?.title, track?.identityTrait?.name);
    if (!title) return null;

    const artists = mapArtistNames(
      track?.artists?.items ??
        track?.artists ??
        track?.identityTrait?.contributors?.items ??
        track?.contributors?.items
    );
    const albumArtists = getAlbumArtists(album);
    const releaseDate = getAlbumReleaseDate(album);

    const totalDiscs = asNumber(
      album?.discs?.totalCount ?? album?.discsV2?.totalCount ?? album?.totalDiscs
    );

    return {
      title,
      artist: artists.join(", "),
      artists: artists.length ? artists : undefined,
      album: firstNonEmpty(album?.name, album?.title, album?.identityTrait?.name),
      album_uri: firstNonEmpty(album?.uri) || undefined,
      album_artist: albumArtists.join(", "),
      album_artists: albumArtists.length ? albumArtists : undefined,
      copyright: formatSpotifyCopyright(album?.copyright),
      track_number: asNumber(track?.trackNumber ?? item?.trackNumber),
      total_tracks: totalTracks,
      disc_number: asNumber(track?.discNumber ?? item?.discNumber),
      total_discs: totalDiscs,
      duration_ms: asNumber(track?.trackDuration?.totalMilliseconds ?? track?.duration?.totalMilliseconds ?? track?.duration?.milliseconds),
      art_url: getAlbumArtUrl(album),
      year: releaseDate.slice(0, 4) || undefined,
      date: releaseDate.slice(0, 10) || undefined,
      spotify_url: getSpotifyTrackUrl(uri),
      explicit: track?.contentRating?.label === "EXPLICIT" || track?.isExplicit === true,
      isrc: firstNonEmpty(track?.externalIds?.isrc, track?.isrc) || undefined,
    };
  }

  async function fetchAlbumMetadata(uri: string): Promise<any | null> {
    if (!uri) return null;

    const definitions = [
      Spicetify.GraphQL.Definitions.getAlbum,
      Spicetify.GraphQL.Definitions.getAlbumNameAndTracks,
    ].filter(Boolean);

    for (const definition of definitions) {
      try {
        const response = await Spicetify.GraphQL.Request(definition, {
          uri,
          albumUri: uri,
          offset: 0,
          limit: 1,
          locale: Spicetify.Locale?.getLocale?.() ?? "",
        });
        if (response?.errors) continue;

        const album = getAlbumRoot(response);
        const name = firstNonEmpty(album?.name, album?.title, album?.identityTrait?.name);
        if ((name && !isPlaceholderAlbumName(name)) || album?.copyright) {
          return album;
        }
      } catch {
        // Try the next definition.
      }
    }

    return null;
  }

  function applyAlbumMetadata(metadata: DownloadMetadata, album: any): DownloadMetadata {
    if (!album) return metadata;

    const albumName = firstNonEmpty(album?.name, album?.title, album?.identityTrait?.name);
    if (albumName && !isPlaceholderAlbumName(albumName)) {
      metadata.album = albumName;
    }

    const albumArtists = getAlbumArtists(album);
    if (albumArtists.length) {
      metadata.album_artist = albumArtists.join(", ");
      metadata.album_artists = albumArtists;
    }

    const releaseDate = getAlbumReleaseDate(album);
    if (releaseDate) {
      metadata.date = releaseDate.slice(0, 10);
      metadata.year = releaseDate.slice(0, 4);
    }

    const artUrl = getAlbumArtUrl(album);
    if (artUrl) metadata.art_url = artUrl;

    const copyright = formatSpotifyCopyright(album?.copyright);
    if (copyright) metadata.copyright = copyright;

    metadata.album_uri = firstNonEmpty(album?.uri) || metadata.album_uri;
    return metadata;
  }

  async function applyAlbumCopyrights(tracks: DownloadMetadata[]): Promise<void> {    const pending = new Map<string, DownloadMetadata[]>();
    for (const track of tracks) {
      if (!track.album_uri || track.copyright) continue;
      const list = pending.get(track.album_uri) ?? [];
      list.push(track);
      pending.set(track.album_uri, list);
    }

    const uris = Array.from(pending.keys());
    const concurrency = 6;
    for (let start = 0; start < uris.length; start += concurrency) {
      await Promise.all(
        uris.slice(start, start + concurrency).map(async (albumUri) => {
          const album = await fetchAlbumMetadata(albumUri);
          if (!album) return;
          const copyright = formatSpotifyCopyright(album?.copyright);
          if (!copyright) return;
          for (const track of pending.get(albumUri) ?? []) {
            track.copyright = copyright;
          }
        })
      );
    }
  }

  async function requestAlbumPage(uri: string, offset: number): Promise<any> {
    // getAlbum carries the album-level identity and copyrights, but it is not
    // paginated: use it for the first page only, then fall back to the
    // track-list queries for the remaining pages.
    const definitions = (
      offset === 0
        ? [
            Spicetify.GraphQL.Definitions.getAlbum,
            Spicetify.GraphQL.Definitions.getAlbumNameAndTracks,
            Spicetify.GraphQL.Definitions.queryAlbumTracks,
            Spicetify.GraphQL.Definitions.queryAlbumTrackUris,
          ]
        : [
            Spicetify.GraphQL.Definitions.queryAlbumTracks,
            Spicetify.GraphQL.Definitions.getAlbumNameAndTracks,
            Spicetify.GraphQL.Definitions.getAlbum,
            Spicetify.GraphQL.Definitions.queryAlbumTrackUris,
          ]
    ).filter(Boolean);

    if (definitions.length === 0) {
      throw new Error("Album GraphQL definitions are unavailable");
    }

    let lastError: unknown;
    let fallback: any = null;
    for (const definition of definitions) {
      try {
        const response = await Spicetify.GraphQL.Request(definition, {
          uri,
          albumUri: uri,
          offset,
          limit: PLAYLIST_PAGE_SIZE,
          locale: Spicetify.Locale?.getLocale?.() ?? "",
        });

        if (response?.errors || extractAlbumTrackItems(response).length === 0) {
          continue;
        }

        const album = getAlbumRoot(response);
        const name = firstNonEmpty(album?.name, album?.title, album?.identityTrait?.name);
        if (name && !isPlaceholderAlbumName(name)) {
          return response;
        }
        if (!fallback) fallback = response;
      } catch (error) {
        lastError = error;
      }
    }

    if (fallback) return fallback;
    if (lastError instanceof Error) throw lastError;
    throw new Error("No album tracks returned");
  }

  async function getAlbumTracks(uri: string): Promise<CollectionDownload> {
    let offset = 0;
    let totalCount: number | undefined;
    let albumName = uri.split(":").pop() ?? "Álbum";
    let albumMetadata: any = null;
    let skipped = 0;
    const tracks: DownloadMetadata[] = [];
    const seenUris = new Set<string>();

    while (totalCount === undefined || offset < totalCount) {
      const response = await requestAlbumPage(uri, offset);
      const pageAlbum = getAlbumRoot(response);
      const items = extractAlbumTrackItems(response);
      if (offset === 0) {
        albumMetadata = (await fetchAlbumMetadata(uri)) ?? pageAlbum;
        const resolvedName = firstNonEmpty(
          albumMetadata?.name,
          albumMetadata?.title,
          albumMetadata?.identityTrait?.name,
          getAlbumName(response, uri)
        );
        if (resolvedName && !isPlaceholderAlbumName(resolvedName)) {
          albumName = resolvedName;
        }
      }
      const album = albumMetadata ?? pageAlbum;
      totalCount =
        getAlbumTotalCount(response, items.length) ??
        asNumber(album?.tracksV2?.totalCount ?? album?.tracks?.totalCount) ??
        (items.length || undefined);

      for (const item of items) {
        const trackUri = getTrackUriFromAlbumItem(item);
        if (trackUri && seenUris.has(trackUri)) continue;
        if (trackUri) seenUris.add(trackUri);

        let metadata = getAlbumTrackMetadata(item, album, totalCount);
        if (!metadata && trackUri) {
          try {
            metadata = await getTrackMetadata(trackUri);
          } catch {
            metadata = null;
          }
        }

        if (metadata) {
          applyAlbumMetadata(metadata, album);
          if (!metadata.album || isPlaceholderAlbumName(metadata.album)) {
            metadata.album = albumName;
          }
          metadata.total_tracks = metadata.total_tracks ?? totalCount;
          tracks.push(metadata);
        } else {
          skipped += 1;
        }
      }

      if (items.length === 0 || totalCount === undefined || offset + items.length >= totalCount) break;
      offset += items.length;
    }

    await applyAlbumCopyrights(tracks);
    await applySpotifyComposers(tracks, tracks.map((t) => {
      const id = t.spotify_url?.match(/track\/([A-Za-z0-9]+)/)?.[1];
      return id ? `spotify:track:${id}` : "";
    }));
    return { kind: "album", uri, name: albumName, tracks, skipped };
  }

  async function downloadSong(uris: string[], _uids?: string[], contextUri?: string) {
    const trackUri = resolveContextUri(uris, contextUri, [Spicetify.URI.Type.TRACK]);
    if (!trackUri) {
      Spicetify.showNotification("Spotify Downloader could not find a track to download.", true, 5000);
      return;
    }

    const isServiceRunning = await checkServiceHealth();

    if (!isServiceRunning) {
      const uriObject = Spicetify.URI.fromString(trackUri);
      const trackUrl = uriObject.toURL();
      await Spicetify.Platform.ClipboardAPI.copy(`yt-dlp "ytsearch1:${trackUrl}" -x --audio-format mp3`);
      Spicetify.showNotification("Companion service not running. Command copied to clipboard.", true, 3000);
      return;
    }

    try {
      Spicetify.showNotification("Fetching track info...", false, 2000);

      const metadata = await getTrackMetadata(trackUri);
      if (metadata.album_uri) {
        const album = await fetchAlbumMetadata(metadata.album_uri);
        if (album) applyAlbumMetadata(metadata, album);
      }
      if (!metadata.composer) {
        const composers = await getTrackComposers(trackUri);
        if (composers.length) metadata.composer = composers.join(", ");
      }

      const label = metadata.artist ? `${metadata.artist} - ${metadata.title}` : metadata.title;
      Spicetify.showNotification(`Downloading: ${label}...`, false, 3000);

      const controller = new AbortController();
      setTimeout(() => controller.abort(), 5 * 60 * 1000);

      const response = await fetch(`${COMPANION_SERVICE_URL}/download`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(metadata),
        signal: controller.signal,
      });

      const result = await response.json();

      if (result.success) {
        let msg = "Download completed!";
        if (result.matched) msg += ` Matched: ${result.matched}`;
        if (result.warning) msg += ` (${result.warning})`;
        Spicetify.showNotification(msg, false, 5000);
      } else {
        Spicetify.showNotification(`Download failed: ${result.message}`, true, 5000);
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") {
        Spicetify.showNotification("Download timed out after 5 minutes.", true, 5000);
      } else {
        const msg = error instanceof Error ? error.message : "Unknown error";
        Spicetify.showNotification(`Error: ${msg}`, true, 5000);
      }
    }
  }

  function formatFailedTracks(job: any): string {
    if (!Array.isArray(job?.failures) || job.failures.length === 0) return "";

    const names = job.failures
      .map((failure: any) => firstNonEmpty(failure?.title, failure?.message))
      .filter(Boolean)
      .slice(0, 3);

    if (names.length === 0) return "";

    const remaining = Math.max(0, (job.failed ?? names.length) - names.length);
    return ` Failed: ${names.join(", ")}${remaining ? `, +${remaining} more` : ""}.`;
  }

  async function pollCollectionJob(jobId: string, kind: CollectionKind) {
    let lastCompleted = -1;
    const label = kind === "album" ? "Album" : "Playlist";

    while (true) {
      await new Promise((resolve) => setTimeout(resolve, JOB_POLL_INTERVAL_MS));

      const response = await fetch(`${COMPANION_SERVICE_URL}/download/status?job_id=${encodeURIComponent(jobId)}`);
      const result = await response.json();
      const job = result?.job;

      if (!response.ok || !job) {
        Spicetify.showNotification(`Could not fetch ${kind} download status.`, true, 5000);
        return;
      }

      if (job.status === "completed" || job.status === "completed_with_errors") {
        const failed = job.failed ? `, ${job.failed} failed` : "";
        Spicetify.showNotification(
          `${label} download finished: ${job.completed}/${job.total}${failed}.${formatFailedTracks(job)}`,
          !!job.failed,
          10000
        );
        return;
      }

      if (job.completed !== lastCompleted) {
        lastCompleted = job.completed;
        const current = job.current?.title ? ` Now: ${job.current.title}` : "";
        Spicetify.showNotification(`${label} download: ${job.completed}/${job.total}.${current}`, false, 3000);
      }
    }
  }

  async function downloadCollection(collection: CollectionDownload) {
    try {
      if (collection.tracks.length === 0) {
        Spicetify.showNotification(`No downloadable tracks found in this ${collection.kind}.`, true, 5000);
        return;
      }

      const skipped = collection.skipped ? ` (${collection.skipped} skipped)` : "";
      Spicetify.showNotification(`Queueing ${collection.tracks.length} ${collection.kind} tracks${skipped}...`, false, 4000);

      const response = await fetch(`${COMPANION_SERVICE_URL}/download/playlist`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: collection.kind,
          playlist: { uri: collection.uri, name: collection.name },
          tracks: collection.tracks,
        }),
      });

      const result = await response.json();
      if (!response.ok || !result.success) {
        Spicetify.showNotification(`${collection.kind} download failed: ${result.message ?? "Unknown error"}`, true, 5000);
        return;
      }

      Spicetify.showNotification(`${collection.kind} download queued: ${result.total} tracks.`, false, 5000);
      pollCollectionJob(result.job_id, collection.kind).catch((error) => {
        const msg = error instanceof Error ? error.message : "Unknown error";
        Spicetify.showNotification(`${collection.kind} status error: ${msg}`, true, 5000);
      });
    } catch (error) {
      const msg = error instanceof Error ? error.message : "Unknown error";
      Spicetify.showNotification(`${collection.kind} download error: ${msg}`, true, 5000);
    }
  }

  async function downloadPlaylist(uris: string[], _uids?: string[], contextUri?: string) {
    const playlistUri = resolveContextUri(uris, contextUri, [
      Spicetify.URI.Type.PLAYLIST,
      Spicetify.URI.Type.PLAYLIST_V2,
    ]);
    if (!playlistUri) {
      Spicetify.showNotification("Spotify Downloader could not find a playlist to download.", true, 5000);
      return;
    }

    const isServiceRunning = await checkServiceHealth();
    if (!isServiceRunning) {
      Spicetify.showNotification("Companion service is required for playlist downloads.", true, 5000);
      return;
    }

    try {
      Spicetify.showNotification("Fetching playlist tracks...", false, 3000);
      await downloadCollection(await getPlaylistTracks(playlistUri));
    } catch (error) {
      const msg = error instanceof Error ? error.message : "Unknown error";
      Spicetify.showNotification(`Playlist download error: ${msg}`, true, 5000);
    }
  }

  async function downloadAlbum(uris: string[], _uids?: string[], contextUri?: string) {
    const albumUri = resolveContextUri(uris, contextUri, [Spicetify.URI.Type.ALBUM]);
    if (!albumUri) {
      Spicetify.showNotification("Spotify Downloader could not find an album to download.", true, 5000);
      return;
    }

    const isServiceRunning = await checkServiceHealth();
    if (!isServiceRunning) {
      Spicetify.showNotification("Companion service is required for album downloads.", true, 5000);
      return;
    }

    try {
      Spicetify.showNotification("Fetching album tracks...", false, 3000);
      await downloadCollection(await getAlbumTracks(albumUri));
    } catch (error) {
      const msg = error instanceof Error ? error.message : "Unknown error";
      Spicetify.showNotification(`Album download error: ${msg}`, true, 5000);
    }
  }

  function shouldDisplayContextMenu(uris: string[], _uids?: string[], contextUri?: string) {
    return !!resolveContextUri(uris, contextUri, [Spicetify.URI.Type.TRACK]);
  }

  function shouldDisplayPlaylistContextMenu(uris: string[], _uids?: string[], contextUri?: string) {
    return !!resolveContextUri(uris, contextUri, [
      Spicetify.URI.Type.PLAYLIST,
      Spicetify.URI.Type.PLAYLIST_V2,
    ]);
  }

  function shouldDisplayAlbumContextMenu(uris: string[], _uids?: string[], contextUri?: string) {
    return !!resolveContextUri(uris, contextUri, [Spicetify.URI.Type.ALBUM]);
  }

  const songContextMenu = new Spicetify.ContextMenu.Item(
    "Download song (SD)",
    downloadSong,
    shouldDisplayContextMenu,
    "download"
  );

  const playlistContextMenu = new Spicetify.ContextMenu.Item(
    "Download playlist (SD)",
    downloadPlaylist,
    shouldDisplayPlaylistContextMenu,
    "download"
  );

  const albumContextMenu = new Spicetify.ContextMenu.Item(
    "Download album (SD)",
    downloadAlbum,
    shouldDisplayAlbumContextMenu,
    "download"
  );

  songContextMenu.register();
  playlistContextMenu.register();
  albumContextMenu.register();
}

export default main;
