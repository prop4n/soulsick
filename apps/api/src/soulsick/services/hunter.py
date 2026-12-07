"""Hunting: wanted albums → Soulseek searches → scored candidates → decision → download."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from ..lyrics import DOWNLOADED_LYRICS
from ..matching import TrackRef
from ..messages import M, Msg, UserError, set_reason
from ..models import (
    AlbumStatus,
    Artist,
    Candidate,
    CandidateStatus,
    Event,
    LibraryFile,
    QualityProfile,
    ReleaseGroup,
    SearchRun,
    Transfer,
    TransferState,
)
from ..quality import FORMAT_LABELS, extension_of, is_audio, is_better_or_equal
from ..scoring import PeerResult, ReleaseOption, ScoredCandidate, rank_candidates, unique_tracklists
from ..slsk.engine import EngineUnavailable
from .coverage import ACTIVE

if TYPE_CHECKING:
    from ..core import Core

log = logging.getLogger(__name__)

TERMINAL = {TransferState.COMPLETE, TransferState.FAILED, TransferState.ABORTED}
STALL_MINUTES = 30
RETRY_HOURS = 12
# A source without a byte for this long, and nobody left to replace it: dropped, Soulseek is
# searched again (at most once per album every RETRY_HOURS)
SILENT_DROP_MINUTES = 5
# What a peer answers when asking again is pointless: the file is not in its shares (any more),
# or it does not want us. The other refusals (a read error, a full queue) can pass.
FINAL_REFUSALS = ("file not shared", "banned", "blocked country", "disallowed extension", "pending shutdown")


def is_final_refusal(error: str | None) -> bool:
    return (error or "").strip().rstrip(".").lower() in FINAL_REFUSALS


def clean_query(text: str) -> str:
    text = re.sub(r"[\[\(].*?[\]\)]", " ", text)
    text = re.sub(r"[^\w\s']", " ", text)
    text = text.replace("'", "")
    return re.sub(r"\s+", " ", text).strip()


def build_queries(artist: str, album: str) -> list[str]:
    a, b = clean_query(artist), clean_query(album)
    queries = [f"{a} {b}"]
    if a.lower().startswith("the "):
        queries.append(f"{a[4:]} {b}")
    out: list[str] = []
    for q in queries:
        if q and q.lower() not in [x.lower() for x in out]:
            out.append(q)
    return out


def summarize_rejections(cands: list[ScoredCandidate]) -> dict[str, int]:
    c: Counter[str] = Counter()
    for x in cands:
        if x.reject_reason:
            # Group by kind of reason
            c[x.reject_reason.key if isinstance(x.reject_reason, Msg) else str(x.reject_reason)] += 1
    return dict(c.most_common(6))



def _stem(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()


def _only_useful(files: list[dict], useful: list[str] | None) -> list[dict]:
    """A folder taken for some of its tracks (see scoring.useful_files): only those, their lyrics
    and the covers. The rest (tracks already there as good, the rest of a compilation) is not asked."""
    if not useful:
        return files
    keep = set(useful)
    stems = {_stem(f) for f in useful}
    return [
        f for f in files
        if f["filename"] in keep
        or (f.get("extra") and (extension_of(f["filename"]) not in DOWNLOADED_LYRICS or _stem(f["filename"]) in stems))
        or (not f.get("extra") and not is_audio(f["filename"]))
    ]

class HunterService:
    def __init__(self, core: Core) -> None:
        self.core = core
        self._lock = asyncio.Lock()
        # Automatic retries of a file refused by the peer: 3 attempts, growing delays
        self.max_attempts = 3
        self.retry_delays: list[float] = [30, 120]
        self._retrying: set[int] = set()
        # Sources whose first track is being tried (see _race): judged by the race, not one by one
        self._racing: set[int] = set()
        # Racing sources whose file reached a final state meanwhile: judged once released
        self._deferred: set[int] = set()
        self.race_poll = 1.0
        # Silent sources being raced, and the replacements already tried for each
        self._relieving: set[int] = set()
        self._relief_tried: dict[int, set[int]] = {}
        self.relief_poll = 5.0
        # Connected to Soulseek without interruption since then: a peer is not blamed for our outage
        self._online_since: datetime | None = None
        self.current: dict | None = None
        self.last_run_at: datetime | None = None
        self.next_run_at: datetime | None = None

    # --- Loop -------------------------------------------------------------

    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("hunter loop")
            await asyncio.sleep(60)

    async def tick(self) -> None:
        await self.check_stalled()
        await self.core.transfers.check_stuck()
        await self.check_stopped()
        cfg = (await self.core.settings.get()).hunter
        now = datetime.now(UTC)
        if not cfg.enabled:
            self.next_run_at = None
            return
        if self.last_run_at and now - self.last_run_at < timedelta(minutes=cfg.interval_minutes):
            self.next_run_at = self.last_run_at + timedelta(minutes=cfg.interval_minutes)
            return
        self.last_run_at = now
        self.next_run_at = now + timedelta(minutes=cfg.interval_minutes)
        if not self.core.engine.logged_in:
            return
        await self.run_wanted(cfg.max_searches_per_run)

    async def run_wanted(self, limit: int, force: bool = False) -> int:
        """Hunts wanted albums; `force` ignores the delay between two unsuccessful attempts."""
        cutoff = datetime.now(UTC) - (timedelta(0) if force else timedelta(hours=RETRY_HOURS))
        async with self.core.db.session() as s:
            # Wanted: asked by you, or upcoming from an artist you follow
            res = await s.execute(
                select(ReleaseGroup.id)
                .where(
                    ReleaseGroup.status == AlbumStatus.WANTED,
                    ReleaseGroup.monitored.is_(True),
                    or_(ReleaseGroup.last_searched_at.is_(None), ReleaseGroup.last_searched_at < cutoff),
                )
                .order_by(ReleaseGroup.last_searched_at.is_not(None), ReleaseGroup.last_searched_at)
                .limit(limit)
            )
            ids = list(res.scalars())
        for rg_id in ids:
            await self.hunt(rg_id, trigger="auto")
        return len(ids)

    # --- Hunting one album -------------------------------------------------

    async def _load(self, rg_id: int) -> tuple[ReleaseGroup, Artist, QualityProfile] | None:
        async with self.core.db.session() as s:
            rg = await s.get(ReleaseGroup, rg_id)
            if not rg:
                return None
            artist = await s.get(Artist, rg.artist_id)
            assert artist
            profile = await self.core.catalog.quality_profile(s)
            assert profile
            return rg, artist, profile

    async def _set_status(self, rg_id: int, status: str, reason: Msg | None = None, searched: bool = False) -> None:
        async with self.core.db.session() as s:
            rg = await s.get(ReleaseGroup, rg_id)
            if not rg:
                return
            rg.status = status
            set_reason(rg, "status_reason", reason)
            if searched:
                rg.last_searched_at = datetime.now(UTC)
            await s.commit()
        self.core.hub.publish("album", {"id": rg_id, "status": status, "status_reason": reason.text if reason else None})

    async def hunt(self, rg_id: int, trigger: str = "manual", replace: bool = False) -> None:
        """The best source found starts right away (see _start_best). `replace`: you asked for
        this album again — any valid version will do, not only a better format. The import then
        replaces the shelved files."""
        async with self._lock:
            try:
                await self._hunt(rg_id, trigger, replace)
            finally:
                self.current = None
                self.core.hub.publish("hunter", self.state())

    async def _hunt(self, rg_id: int, trigger: str, replace: bool = False) -> None:
        loaded = await self._load(rg_id)
        if not loaded:
            return
        rg, artist, profile = loaded
        previous_status = rg.status
        label = f"{artist.name} – {rg.title}"
        cfg = (await self.core.settings.get()).hunter
        self.current = {"release_group_id": rg_id, "label": label, "step": "tracklist"}
        self.core.hub.publish("hunter", self.state())

        try:
            releases = await self.core.catalog.releases_with_tracks(rg_id)
        except Exception as e:
            await self.core.journal.emit(
                "hunt.error", M("hunt.error", label=label, error=str(e)),
                level="error", artist_id=artist.id, release_group_id=rg_id,
            )
            return
        if not releases:
            await self._set_status(rg_id, previous_status, M("reason.no_edition"), searched=True)
            return

        await self._set_status(rg_id, AlbumStatus.SEARCHING)
        queries = build_queries(artist.name, rg.title)
        await self.core.journal.emit(
            "hunt.started",
            M(
                "hunt.started", label=label, trigger=M("word.manual" if trigger == "manual" else "word.automatic"),
                profile=profile.name, queries=", ".join(f"“{q}”" for q in queries),
            ),
            artist_id=artist.id, release_group_id=rg_id,
            data={"queries": queries, "profile": profile.name, "formats": profile.formats, "trigger": trigger},
        )

        all_results: list[PeerResult] = []
        run_ids: list[int] = []
        options = await self._options(rg, releases)
        for q in queries:
            self.current = {"release_group_id": rg_id, "label": label, "step": "search", "query": q}
            self.core.hub.publish("hunter", self.state())
            try:
                results = await self.core.engine.search(q, cfg.search_wait_seconds)
            except EngineUnavailable as e:
                await self._set_status(rg_id, AlbumStatus.WANTED, M("reason.soulseek_unavailable", error=e.msg))
                await self.core.journal.emit(
                    "hunt.skipped", M("hunt.skipped", label=label, error=e.msg),
                    level="warning", artist_id=artist.id, release_group_id=rg_id,
                )
                return
            files = sum(len(r.files) for r in results)
            async with self.core.db.session() as s:
                run = SearchRun(
                    release_group_id=rg_id, query=q, kind=trigger, result_count=files, peer_count=len(results)
                )
                s.add(run)
                await s.commit()
                run_ids.append(run.id)
            await self.core.journal.emit(
                "search.done",
                M("search.done", query=q, files=files, peers=len(results)),
                artist_id=artist.id, release_group_id=rg_id, data={"query": q, "files": files, "peers": len(results)},
            )
            all_results.extend(results)
        scored = await self._rank(all_results, options, rg, profile, cfg, artist.name, label, replace)

        valid = [c for c in scored if not c.rejected]
        keep = valid[:30] + [c for c in scored if c.rejected][:30]
        async with self.core.db.session() as s:
            # Unused older proposals are replaced by the new ones
            old = await s.execute(
                select(Candidate).where(
                    Candidate.release_group_id == rg_id,
                    Candidate.status.in_([CandidateStatus.PROPOSED, CandidateStatus.REJECTED]),
                )
            )
            for o in old.scalars():
                await s.delete(o)
            rows = []
            for c in keep:
                row = Candidate(
                    release_group_id=rg_id,
                    search_run_id=run_ids[-1] if run_ids else None,
                    username=c.username,
                    directory=c.directory,
                    files=[f.to_dict() for f in c.audio_files] + [f.to_dict() | {"extra": True} for f in c.extra_files],
                    format=c.format,
                    score=c.score,
                    score_detail=c.detail,
                    status=CandidateStatus.REJECTED if c.rejected else CandidateStatus.PROPOSED,
                    reject_reason=c.reject_reason.text if c.reject_reason else None,
                    reject_reason_t=c.reject_reason.to_json() if c.reject_reason else None,
                    matched_release_id=c.release_id,
                    has_free_slots=c.has_free_slots,
                    queue_size=c.queue_size,
                    avg_speed=c.avg_speed,
                )
                s.add(row)
                rows.append(row)
            await s.commit()
            valid_ids = [r.id for r in rows if r.status == CandidateStatus.PROPOSED]

        rejections = summarize_rejections(scored)
        if not valid:
            nothing_better = bool(scored) and all(
                c.reject_reason and c.reject_reason.key in ("reject.brings_nothing", "reject.not_better") for c in scored
            )
            # Every folder found has only what is already there: said plainly, not "no valid candidate"
            reason = M("reason.nothing_better", n=len(scored)) if nothing_better else M("reason.no_valid", n=len(scored))
            await self._set_status(rg_id, AlbumStatus.WANTED, reason, searched=True)
            await self.core.journal.emit(
                "hunt.no_candidate",
                M("hunt.no_candidate", label=label, reason=reason, hours=RETRY_HOURS),
                level="warning", artist_id=artist.id, release_group_id=rg_id,
                data={"folders": len(scored), "rejections": rejections},
            )
            return

        best = valid[0]
        await self.core.journal.emit(
            "hunt.scored",
            M(
                "hunt.scored", label=label, n=len(valid), total=len(scored), peer=best.username, dir=best.directory,
                score=best.score, format=FORMAT_LABELS.get(best.format or "", best.format),
                matched=best.detail.get("match", {}).get("tracks_matched", "?"),
                expected=best.detail.get("match", {}).get("tracks_expected", "?"),
            ),
            artist_id=artist.id, release_group_id=rg_id, candidate_id=valid_ids[0],
            data={
                "top": [
                    {"username": c.username, "directory": c.directory, "score": c.score, "format": c.format}
                    for c in valid[:5]
                ],
                "rejections": rejections,
            },
        )

        await self._set_status(rg_id, AlbumStatus.SEARCHING, None, searched=True)
        await self._start_best(valid_ids, cfg)

    async def _options(self, rg: ReleaseGroup, releases: list) -> list[ReleaseOption]:
        async with self.core.db.session() as s:
            # Tracks already shelved (e.g. by hand): a folder only needs to bring the others
            # ...and in which format: a folder bringing nothing better is not taken again
            shelved = dict((await s.execute(select(LibraryFile.recording_mbid, LibraryFile.format).where(
                LibraryFile.release_group_mbid == rg.mbid, LibraryFile.recording_mbid.is_not(None),
            ))).all())
        options = [
            ReleaseOption(
                r.id,
                f"{r.title} ({r.date or '?'} · {r.country or '?'} · {r.formats or '?'} · {r.track_count} tr.)",
                [TrackRef(t.disc, t.position, t.title, (t.length_ms or 0) / 1000 or None) for t in r.tracks],
                frozenset(i for i, t in enumerate(r.tracks) if t.recording_mbid in shelved),
                {i: shelved[t.recording_mbid] for i, t in enumerate(r.tracks) if shelved.get(t.recording_mbid)},
            )
            for r in releases
            if r.tracks
        ]
        # The selected edition goes first: on equal score it wins
        options.sort(key=lambda o: o.release_id != rg.selected_release_id)
        return options

    async def _rank(
        self, results: list[PeerResult], options: list[ReleaseOption], rg: ReleaseGroup, profile, cfg,
        artist_name: str, label: str, replace: bool = False,
    ) -> list[ScoredCandidate]:
        if not results:
            return []
        self.current = {"release_group_id": rg.id, "label": label, "step": "scoring"}
        # Heavy work (hundreds of folders): off the event loop so the app stays responsive
        records = await self.core.peers.track_records({r.username for r in results})
        t0 = time.perf_counter()
        scored = await asyncio.to_thread(
            rank_candidates,
            results, options, profile.formats, profile.max_missing_tracks, cfg.min_match, artist_name, records,
            cfg.preferred_album_mb,
        )
        log.info(
            "%s: %d folders scored in %.1f s (%d MusicBrainz editions, %d distinct tracklists)",
            label, len(scored), time.perf_counter() - t0, len(options), len(unique_tracklists(options)),
        )
        # When upgrading, only a strictly better format is useful
        partial = bool(rg.total_tracks and (rg.present_tracks or 0) < rg.total_tracks)
        # A partial album gets completed: any valid folder will do, not only a better format
        if rg.imported_format and not partial and not replace:
            for c in scored:
                if not c.rejected and is_better_or_equal(rg.imported_format, c.format):
                    c.reject_reason = M(
                        "reject.not_better", format=FORMAT_LABELS.get(rg.imported_format, rg.imported_format)
                    )
            scored.sort(key=lambda c: c.rank_key)
        return scored

    # --- Download ---------------------------------------------------------

    async def start_download(self, candidate_id: int, by: str = "user") -> None:
        cfg = (await self.core.settings.get()).hunter
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                return
            rg = await s.get(ReleaseGroup, c.release_group_id)
            assert rg
            artist = await s.get(Artist, rg.artist_id)
            assert artist
            dest = os.path.join(str(self.core.env.downloads_dir), f"album-{rg.id}", f"candidate-{c.id}")
            # The same source already failed for this album (a later hunt picks it again): its
            # folder is taken over and only the files it lacks are asked for. Otherwise each hunt
            # downloaded the whole album again, in a new folder, until the disk was full.
            received: dict[str, Transfer] = {}
            prev = await self._previous_attempt(s, c)
            if prev and prev.download_dir and os.path.isdir(prev.download_dir):
                dest, prev.download_dir = prev.download_dir, None
                prev_rows = await s.execute(select(Transfer).where(Transfer.candidate_id == prev.id))
                for t in prev_rows.scalars():
                    if t.state == TransferState.COMPLETE and t.local_path and os.path.isfile(t.local_path):
                        received[t.remote_path] = t
            # Its own files already asked (the first track, after a race): kept, not asked again
            own = {
                t.remote_path: t
                for t in (await s.execute(select(Transfer).where(Transfer.candidate_id == c.id))).scalars()
                if t.state not in (TransferState.FAILED, TransferState.ABORTED)
            }
            c.status = CandidateStatus.CHOSEN
            c.download_dir = dest
            # Lyrics always (small, and Navidrome reads them); covers and the rest only if asked.
            # Lyrics are asked first: the album is imported as soon as its audio is there, and
            # peers send in the order asked
            is_lyrics = [extension_of(f["filename"]) in DOWNLOADED_LYRICS for f in c.files]
            files = [
                f for f, lyr in sorted(zip(c.files, is_lyrics, strict=True), key=lambda x: not x[1])
                if lyr or not f.get("extra") or cfg.download_covers
            ]
            files = _only_useful(files, (c.score_detail or {}).get("useful"))
            transfers = []
            for f in files:
                if f["filename"] in own:
                    transfers.append(own[f["filename"]])
                    continue
                done = received.get(f["filename"])
                if done:
                    # One row per file: the received one moves to this candidate
                    done.candidate_id = c.id
                    transfers.append(done)
                    continue
                t = Transfer(
                    direction="download",
                    username=c.username,
                    remote_path=f["filename"],
                    local_path=os.path.join(dest, f["filename"].replace("\\", "/").rsplit("/", 1)[-1]),
                    size=f.get("size"),
                    state=TransferState.QUEUED,
                    attempts=1,
                    candidate_id=c.id,
                    release_group_id=rg.id,
                )
                s.add(t)
                transfers.append(t)
            rg.status = AlbumStatus.DOWNLOADING
            set_reason(rg, "status_reason", M("reason.from_peer", peer=c.username))
            await s.commit()
            label = f"{artist.name} – {rg.title}"
            username, directory, rg_id, artist_id = c.username, c.directory, rg.id, artist.id
            # Already being downloaded for another album (same file, same source): it is copied
            # here when it arrives, not asked for a second time
            twins = {
                t.remote_path for t in transfers
                if t.state != TransferState.COMPLETE
                and self.core.transfers.register("download", t.username, t.remote_path, t.id)
            }
            paths = [f["filename"] for f in files if f["filename"] not in received.keys() | own.keys() | twins]

        self.core.hub.publish("album", {"id": rg_id, "status": AlbumStatus.DOWNLOADING})
        await self.core.journal.emit(
            "download.started",
            M(
                "download.started", label=label, n=len(paths), peer=username, dir=directory, dest=dest,
                by=M("word.automatically" if by == "auto" else "word.by_you"),
            ),
            artist_id=artist_id, release_group_id=rg_id, candidate_id=candidate_id,
            data={"username": username, "directory": directory, "destination": dest, "files": paths, "by": by},
        )
        if not paths:
            # Every file was already there: straight to the import
            await self.on_transfer_terminal(candidate_id)
            return
        try:
            for p in paths:
                await self.core.engine.download(username, p, dest)
        except EngineUnavailable as e:
            await self.core.journal.emit(
                "download.error", M("download.error", label=label, error=e.msg), level="error",
                artist_id=artist_id, release_group_id=rg_id, candidate_id=candidate_id,
            )
            await self._fail_candidate(candidate_id, e.msg, try_next=False)

    async def _previous_attempt(self, s, c: Candidate) -> Candidate | None:
        """The same source, already failed for this album, with its folder."""
        return (await s.execute(
            select(Candidate).where(
                Candidate.release_group_id == c.release_group_id, Candidate.id != c.id,
                Candidate.username == c.username, Candidate.directory == c.directory,
                Candidate.status == CandidateStatus.FAILED, Candidate.download_dir.is_not(None),
            ).order_by(Candidate.id.desc())
        )).scalars().first()

    # --- Race: the album goes to the first source that sends -------------

    async def _start_best(self, valid_ids: list[int], cfg) -> None:
        """Nearly every peer announces a free slot, and half of the sources chosen that way never
        send anything: what a peer does is only known by asking. With several comparable
        sources, the first track is asked from each, and the album goes to the first one that
        sends (see _race). Otherwise the best one, as before."""
        contestants = await self._contestants(valid_ids, cfg.race_peers)
        if len(contestants) < 2:
            await self.start_download(valid_ids[0], by="auto")
            return
        # Before any file is asked: a track arriving at once is judged by the race
        self._racing.update(contestants)
        asyncio.create_task(self._race(contestants, cfg.race_seconds))

    async def _contestants(self, valid_ids: list[int], n: int) -> list[int]:
        """The best source, and the next ones worth as much: same format, a score at most
        10 points lower, one per peer, none that stayed silent last time (unless all did)."""
        if n < 2:
            return valid_ids[:1]
        async with self.core.db.session() as s:
            rows = {c.id: c for c in (await s.execute(select(Candidate).where(Candidate.id.in_(valid_ids)))).scalars()}
        best = rows[valid_ids[0]]
        silent = await self.core.coverage.silent_peers(list(rows.values()))
        out, peers = [best.id], {best.username}
        for cid in valid_ids[1:]:
            c = rows[cid]
            if c.username in peers or c.format != best.format or (c.score or 0) < (best.score or 0) - 10:
                continue
            if c.username in silent and best.username not in silent:
                continue
            out.append(cid)
            peers.add(c.username)
            if len(out) >= n:
                break
        return out

    async def _race(self, ids: list[int], seconds: float) -> None:
        """The first track of each source is asked at once. The first source that sends (its
        first bytes, not just a yes) gets the rest of the album; the others are cancelled and
        go back to the proposals. Nobody within `seconds`: the best one still waiting keeps the
        album, as before the race. Everybody refused: the best one starts over, as before."""
        probes: dict[int, int] = {}
        names: dict[int, str] = {}
        winner: int | None = None
        alive: list[int] = []
        sent: list[int] = []
        try:
            for cid in ids:
                tid = await self._probe(cid)
                if tid is not None:
                    probes[cid] = tid
            async with self.core.db.session() as s:
                cands = {c.id: c for c in (await s.execute(select(Candidate).where(Candidate.id.in_(ids)))).scalars()}
                rg = await s.get(ReleaseGroup, cands[ids[0]].release_group_id)
                artist = await s.get(Artist, rg.artist_id) if rg else None
                assert rg and artist
                rg_id, label = rg.id, f"{artist.name} – {rg.title}"
            names = {cid: cands[cid].username for cid in ids}
            await self._set_status(rg_id, AlbumStatus.DOWNLOADING, M("reason.racing", n=len(probes)))
            await self.core.journal.emit(
                "hunt.race_started",
                M("hunt.race_started", label=label, n=len(probes), peers=", ".join(names[c] for c in probes)),
                release_group_id=rg_id, candidate_id=ids[0], data={"candidates": list(probes)},
            )
            t0 = time.monotonic()
            sent, alive = await self._first_to_send({cid: [tid] for cid, tid in probes.items()}, seconds)
            winner = sent[0] if sent else None  # in rank order: on a tie, the better source
            elapsed = round(time.monotonic() - t0)
            if winner is not None:
                await self.core.journal.emit(
                    "hunt.race_won", M("hunt.race_won", label=label, peer=names[winner], seconds=elapsed),
                    release_group_id=rg_id, candidate_id=winner, data={"seconds": elapsed},
                )
            else:
                winner = next((cid for cid in ids if cid in alive), None)
                await self.core.journal.emit(
                    "hunt.race_none",
                    M("hunt.race_none", label=label, peer=names[ids[0] if winner is None else winner], seconds=elapsed),
                    level="warning", release_group_id=rg_id, candidate_id=winner,
                )
        except Exception:
            log.exception("race")
        # Nobody still waiting (all refused): every first track is dropped, the best starts over
        keep = winner if winner is not None and winner in alive else None
        # Still racing until the rest of the album is asked: the first track may arrive meanwhile,
        # and alone it looked like a whole album received
        try:
            for cid in ids:
                if cid != keep:
                    await self._give_back(cid, M("reason.race_lost", peer=names.get(winner or -1, "?")) if sent
                                          else M("reason.race_kept", peer=names.get(keep or ids[0], "?")))
            await self.start_download(ids[0] if keep is None else keep, by="auto")
        finally:
            await self._release(ids)

    async def _release(self, ids: list[int]) -> None:
        """The race is over for these sources: what arrived meanwhile is judged now."""
        self._racing.difference_update(ids)
        for cid in ids:
            if cid in self._deferred:
                self._deferred.discard(cid)
                await self.on_transfer_terminal(cid)

    async def _first_to_send(self, watch: dict[int, list[int]], seconds: float) -> tuple[list[int], list[int]]:
        """Waits until one of the sources sends (its first bytes, not just a yes), all of them
        refused, or `seconds` passed. `watch`: each source and its files, in priority order.
        Returns the sources that sent and the ones still waiting, in that order."""
        t0 = time.monotonic()
        sent: list[int] = []
        alive = list(watch)
        tids = [tid for ts in watch.values() for tid in ts]
        while watch:
            async with self.core.db.session() as s:
                rows = {t.id: t for t in (await s.execute(select(Transfer).where(Transfer.id.in_(tids)))).scalars()}
            sent = [
                cid for cid, ts in watch.items()
                if any(t in rows and (rows[t].state == TransferState.COMPLETE or rows[t].started_at
                                      or rows[t].bytes_transferred) for t in ts)
            ]
            alive = [
                cid for cid, ts in watch.items()
                if any(t in rows and rows[t].state not in (TransferState.FAILED, TransferState.ABORTED) for t in ts)
            ]
            if sent or not alive or time.monotonic() - t0 >= seconds:
                break
            await asyncio.sleep(self.race_poll)
        return sent, alive

    # --- Relief: a source that sends nothing is raced by others ------------

    async def relief_loop(self) -> None:
        while True:
            try:
                self._watch_connection()
                await self.check_silent()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("relief loop")
            await asyncio.sleep(self.relief_poll)

    def _watch_connection(self) -> None:
        if not self.core.engine.logged_in:
            self._online_since = None
        elif self._online_since is None:
            self._online_since = datetime.now(UTC)

    def _online_for(self, delay: timedelta) -> bool:
        self._watch_connection()
        return self._online_since is not None and datetime.now(UTC) - self._online_since >= delay

    async def _peer_moves(self, username: str, since: datetime) -> bool:
        """This peer sent us something since then (for any album: peers send one file at a time),
        or our place in its queue improved."""
        async with self.core.db.session() as s:
            rows = list((await s.execute(select(Transfer).where(
                Transfer.direction == "download", Transfer.username == username,
                Transfer.state.not_in([TransferState.FAILED, TransferState.ABORTED]),
            ))).scalars())
        return any(
            at and _aware(at) >= since for t in rows for at in (t.started_at, t.completed_at, self.core.transfers.moved_at(t.id))
        )

    async def check_silent(self) -> None:
        """A source that has sent nothing `race_seconds` after its files were asked (accepted
        or not) gets the race too: its first track is asked from other sources, of the same
        edition and format if possible (see _replacements), while it keeps its place. Measured on the
        homelab: of the sources that ever sent, 92 % did within a minute, none after 5."""
        cfg = (await self.core.settings.get()).hunter
        if cfg.race_peers < 2 or not self.core.engine.logged_in:
            return
        limit = datetime.now(UTC) - timedelta(seconds=cfg.race_seconds)
        silent: list[int] = []
        async with self.core.db.session() as s:
            chosen = list((await s.execute(select(Candidate).where(Candidate.status == CandidateStatus.CHOSEN))).scalars())
            for c in chosen:
                if c.id in self._racing or c.id in self._relieving:
                    continue
                ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == c.id))).scalars())
                if not ts or any(t.state == TransferState.PAUSED for t in ts):
                    continue  # paused by you: not a silent peer
                if any(t.state == TransferState.COMPLETE or t.started_at or t.bytes_transferred for t in ts):
                    continue  # it sends (or did): see check_stopped
                if _is_complement(c, ts):
                    continue  # only some tracks asked: a race would ask the whole album again
                if all(t.state in TERMINAL for t in ts):
                    continue
                if max(_aware(t.requested_at or t.created_at) for t in ts) > limit:
                    continue
                silent.append(c.id)
        for cid in silent:
            await self._relieve(cid, cfg)

    async def _replacements(self, candidate_id: int, n: int) -> list[int]:
        """Other sources, not tried for it yet, one per peer, none that stayed silent last time;
        best score first. The same edition and format first; nobody left there, another edition
        in that format; then a lighter format (see _relief_tier)."""
        async with self.core.db.session() as s:
            inc = await s.get(Candidate, candidate_id)
            if not inc:
                return []
            props = list((await s.execute(
                select(Candidate).where(
                    Candidate.release_group_id == inc.release_group_id,
                    Candidate.status == CandidateStatus.PROPOSED,
                    Candidate.username != inc.username,
                ).order_by(Candidate.score.desc())
            )).scalars())
        tried = self._relief_tried.setdefault(candidate_id, set())
        silent = await self.core.coverage.silent_peers(props)
        tiers = {
            c.id: tier for c in props
            if c.id not in tried and c.id not in self._racing and c.username not in silent
            and (tier := _relief_tier(inc, c)) is not None
        }
        # One tier per round: a lighter format does not win over the same one by a few seconds
        tier = min(tiers.values(), default=None)
        out: list[int] = []
        peers = {inc.username}
        for c in props:
            if c.username in peers or tiers.get(c.id, -1) != tier:
                continue
            out.append(c.id)
            peers.add(c.username)
            if len(out) >= n:
                break
        return out

    async def _relieve(self, candidate_id: int, cfg) -> None:
        if candidate_id in self._relieving:
            return
        subs = await self._replacements(candidate_id, cfg.race_peers)
        if candidate_id in self._relieving:
            return  # started meanwhile (the loop and a direct call)
        if not subs:
            await self._search_again(candidate_id, cfg)
            return
        self._relief_tried[candidate_id].update(subs)
        self._relieving.add(candidate_id)
        self._racing.update(subs)
        asyncio.create_task(self._relief_race(candidate_id, subs, cfg.race_seconds))

    async def _relief_race(self, candidate_id: int, subs: list[int], seconds: float) -> None:
        """The silent source and its replacements, at once. It sends first: it keeps the album.
        A replacement sends first: the album goes to it and the silent source is dropped (and
        remembered as silent). Nobody: the replacements are given back, and the next round tries
        the following ones."""
        winner: int | None = None
        names: dict[int, str] = {}
        try:
            probes = {cid: tid for cid in subs if (tid := await self._probe(cid)) is not None}
            async with self.core.db.session() as s:
                inc = await s.get(Candidate, candidate_id)
                rg = await s.get(ReleaseGroup, inc.release_group_id) if inc else None
                artist = await s.get(Artist, rg.artist_id) if rg else None
                assert inc and rg and artist
                names = {c.id: c.username for c in (await s.execute(
                    select(Candidate).where(Candidate.id.in_([candidate_id, *subs]))
                )).scalars()}
                own = list((await s.execute(select(Transfer.id).where(Transfer.candidate_id == candidate_id))).scalars())
                rg_id, label = rg.id, f"{artist.name} – {rg.title}"
            await self.core.journal.emit(
                "download.relief_started",
                M("download.relief_started", label=label, peer=names[candidate_id], seconds=round(seconds),
                  n=len(probes), peers=", ".join(names[c] for c in probes)),
                release_group_id=rg_id, candidate_id=candidate_id, data={"candidates": list(probes)},
            )
            t0 = time.monotonic()
            # The silent source first: on a tie, it keeps the album
            sent, _ = await self._first_to_send({candidate_id: own} | {c: [t] for c, t in probes.items()}, seconds)
            winner = sent[0] if sent else None
            elapsed = round(time.monotonic() - t0)
            if winner is None:
                await self.core.journal.emit(
                    "download.relief_none",
                    M("download.relief_none", label=label, n=len(probes), seconds=elapsed, peer=names[candidate_id]),
                    level="warning", release_group_id=rg_id, candidate_id=candidate_id,
                )
            elif winner == candidate_id:
                await self.core.journal.emit(
                    "download.relief_kept", M("download.relief_kept", label=label, peer=names[candidate_id]),
                    release_group_id=rg_id, candidate_id=candidate_id,
                )
            else:
                await self.core.journal.emit(
                    "download.relieved",
                    M("download.relieved", label=label, old=names[candidate_id], new=names[winner], seconds=elapsed),
                    release_group_id=rg_id, candidate_id=winner, data={"replaced": candidate_id, "seconds": elapsed},
                )
        except Exception:
            log.exception("relief")
            winner = None
        finally:
            self._relieving.discard(candidate_id)
        # Still racing until the rest of the album is asked (see _race)
        try:
            for cid in subs:
                if cid != winner:
                    await self._give_back(cid, M("reason.race_lost", peer=names.get(winner or -1, "?")) if winner
                                          else M("reason.race_kept", peer=names.get(candidate_id, "?")))
            if winner is not None and winner != candidate_id:
                relieved = M("reason.relieved", peer=names[winner])
                await self._drop_source(candidate_id, relieved, file_reason=relieved)
                self._relief_tried.pop(candidate_id, None)
                await self.start_download(winner, by="auto")
        finally:
            await self._release(subs)

    async def _search_again(self, candidate_id: int, cfg) -> None:
        """Nobody (left) to replace a source that sends nothing: after SILENT_DROP_MINUTES it is
        dropped and Soulseek is searched again, at most once per album every RETRY_HOURS. It keeps
        its place while our turn in its queue gets closer, or another source brings the album."""
        delay = timedelta(minutes=SILENT_DROP_MINUTES)
        now = datetime.now(UTC)
        if not cfg.enabled or not self._online_for(delay):
            return
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            rg = await s.get(ReleaseGroup, c.release_group_id) if c else None
            if not c or not rg or c.status != CandidateStatus.CHOSEN:
                return
            ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == candidate_id))).scalars())
            if max(_aware(t.requested_at or t.created_at) for t in ts) > now - delay:
                return
            others = (await s.execute(select(Candidate.id).where(
                Candidate.release_group_id == rg.id, Candidate.status == CandidateStatus.CHOSEN, Candidate.id != c.id,
            ).limit(1))).first()
            again = (await s.execute(select(Event.id).where(
                Event.release_group_id == rg.id, Event.kind == "download.relief_search",
                Event.ts >= now - timedelta(hours=RETRY_HOURS),
            ).limit(1))).first()
            if others or again:
                return
            # Already shelved, and this version was no better: you asked for the album again
            replace = bool(rg.imported_format) and is_better_or_equal(rg.imported_format, c.format)
        if await self._peer_moves(c.username, now - delay):
            return
        reason = M("reason.silent_search", peer=c.username)
        dropped = await self._drop_source(candidate_id, reason, file_reason=reason)
        if dropped is None:
            return
        self._relief_tried.pop(candidate_id, None)
        await self.core.journal.emit(
            "download.relief_search",
            M("download.relief_search", label=dropped["label"], peer=c.username, minutes=SILENT_DROP_MINUTES),
            level="warning", release_group_id=rg.id, candidate_id=candidate_id,
        )
        await self._set_status(rg.id, AlbumStatus.WANTED, reason)
        asyncio.create_task(self.hunt(rg.id, "auto", replace=replace))

    # --- A source that stopped on the way ---------------------------------

    async def check_stopped(self) -> None:
        """A source that sent something, then nothing for `stuck_no_progress_minutes` on any of
        its files: what arrived is kept, the rest is asked from another peer. Nobody else has
        it: the source keeps its place. Same for a source asked only some tracks (it took over
        from such a one) that never sent them."""
        cfg = (await self.core.settings.get()).hunter
        delay = timedelta(minutes=cfg.stuck_no_progress_minutes)
        if not self._online_for(delay):
            return
        since = datetime.now(UTC) - delay
        stopped: list[Candidate] = []
        async with self.core.db.session() as s:
            chosen = list((await s.execute(select(Candidate).where(Candidate.status == CandidateStatus.CHOSEN))).scalars())
            for c in chosen:
                if c.id in self._racing or c.id in self._relieving:
                    continue
                ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == c.id))).scalars())
                if any(t.state == TransferState.PAUSED for t in ts):
                    continue
                if all(t.state in TERMINAL or _is_extra(t.remote_path) for t in ts):
                    continue
                sent = any(t.state == TransferState.COMPLETE or t.started_at or t.bytes_transferred for t in ts)
                if not sent and not _is_complement(c, ts):
                    continue  # silent from the start: see check_silent
                # A file that just failed is being retried: it counts as moving too
                if max(_aware(at) for t in ts for at in (t.requested_at or t.created_at, t.completed_at) if at) > since:
                    continue
                stopped.append(c)
        for c in stopped:
            if await self._peer_moves(c.username, since):
                continue
            try:
                to = await self._stopped_replacement(c)
                if to is not None:
                    await self.switch_peer(c.id, to=to, stopped_minutes=cfg.stuck_no_progress_minutes)
            except (UserError, EngineUnavailable) as e:
                log.info("replacing %s: %s", c.username, e)

    async def _stopped_replacement(self, c: Candidate) -> int | None:
        """The peer to ask the rest of a stopped source from: it has all of it, in the same format
        (or else a lighter one). Never one already tried for this album (two peers that both stop
        would pass it to each other forever) nor one that stayed silent last time."""
        alts = await self.core.coverage.alternatives(c.id, limit=None)
        async with self.core.db.session() as s:
            pending = [
                t for t in (await s.execute(select(Transfer).where(
                    Transfer.candidate_id == c.id, Transfer.state.not_in(list(TERMINAL)),
                ))).scalars() if not _is_extra(t.remote_path)
            ]
            ids = [a["candidate_id"] for a in alts["alternatives"]
                   if a["status"] == CandidateStatus.PROPOSED and a["username"] != c.username
                   and a["tracks"] >= min(len(pending), alts["missing"])]
            rows = {x.id: x for x in (await s.execute(select(Candidate).where(Candidate.id.in_(ids)))).scalars()}
        silent = await self.core.coverage.silent_peers(list(rows.values()))
        fit = [
            (rows[i].format != c.format, i) for i in ids
            if i not in self._racing and rows[i].username not in silent and _relief_tier(c, rows[i]) is not None
        ]
        # min is stable: the best alternative of the same format, else of a lighter one
        return min(fit, key=lambda x: x[0])[1] if fit else None

    async def _probe(self, candidate_id: int) -> int | None:
        """Asks only the first track of a source; returns its transfer."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                return None
            dest = os.path.join(str(self.core.env.downloads_dir), f"album-{c.release_group_id}", f"candidate-{c.id}")
            had: set[str] = set()
            prev = await self._previous_attempt(s, c)
            if prev and prev.download_dir and os.path.isdir(prev.download_dir):
                # start_download takes that folder over: the first track goes there too
                dest = prev.download_dir
                had = set((await s.execute(select(Transfer.remote_path).where(
                    Transfer.candidate_id == prev.id, Transfer.state == TransferState.COMPLETE,
                ))).scalars())
            first = next(
                (f for f in _only_useful(c.files, (c.score_detail or {}).get("useful"))
                 if not f.get("extra") and is_audio(f["filename"]) and f["filename"] not in had),
                None,
            )
            if first is None:
                return None
            c.status = CandidateStatus.CHOSEN
            c.download_dir = dest
            t = Transfer(
                direction="download", username=c.username, remote_path=first["filename"],
                local_path=os.path.join(dest, first["filename"].replace("\\", "/").rsplit("/", 1)[-1]),
                size=first.get("size"), state=TransferState.QUEUED, attempts=1,
                candidate_id=c.id, release_group_id=c.release_group_id,
            )
            s.add(t)
            await s.commit()
            tid, username, path = t.id, c.username, t.remote_path
        if not self.core.transfers.register("download", username, path, tid):
            await self.core.engine.download(username, path, dest)
        return tid

    async def _give_back(self, candidate_id: int, reason: Msg) -> None:
        """A source that lost the race: its first track is cancelled and it goes back to the
        proposals (the fallback can still pick it). Its file rows are detached: they were only a
        test, neither a failure of the peer nor a track of the album."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                return
            rows = list((await s.execute(select(Transfer).where(Transfer.candidate_id == candidate_id))).scalars())
            targets = []
            for t in rows:
                if t.state not in TERMINAL:
                    t.state, t.error, t.completed_at = TransferState.ABORTED, reason.text, datetime.now(UTC)
                    targets.append((t.id, t.username, t.remote_path))
                t.candidate_id = None
            c.status = CandidateStatus.PROPOSED
            c.download_dir = None
            await s.commit()
        for tid, username, path in targets:
            self.core.transfers.forget(tid)
            await self.core.transfers.stop_on_engine(username, path)
            self.core.hub.publish("transfer", {"id": tid, "state": TransferState.ABORTED, "speed": 0, "stuck": False})

    async def on_transfer_terminal(self, candidate_id: int) -> None:
        """Re-evaluates a candidate when one of its transfers reaches a final state.

        - refused file: automatic retry (growing delays), on the same row, without waiting for
          the files the source is still sending; not when the refusal is final ("File not
          shared."): asking again would get the same answer;
        - attempts exhausted: what arrived stays, the refused tracks are asked to other peers
          (nothing arrived at all: the album goes to the next candidate, as before);
        - cancelled files don't fail the source: it is done with the rest;
        - candidate already dropped but every file arrived after all: import anyway.
        """
        if candidate_id in self._racing:
            self._deferred.add(candidate_id)
            return  # its first track only: the race decides
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c or c.status not in (CandidateStatus.CHOSEN, CandidateStatus.FAILED):
                return
            status = c.status
            ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == candidate_id))).scalars())
        audio = [t for t in ts if not _is_extra(t.remote_path)]
        if not audio:
            return
        in_flight = any(t.state not in TERMINAL for t in audio)
        # Cancelled files (by you, or a track taken from another peer) are not a failure of
        # the source; only files the peer refused are
        refused = [t for t in audio if t.state == TransferState.FAILED]
        cancelled = [t for t in audio if t.state == TransferState.ABORTED]

        if status == CandidateStatus.FAILED:
            if in_flight or refused or cancelled:
                return  # dropped, with what it brought: the album rule takes it from there
        elif refused:
            retryable = [
                t for t in refused if (t.attempts or 1) < self.max_attempts and not is_final_refusal(t.error)
            ]
            pending = [t for t in retryable if t.id not in self._retrying]
            if retryable:
                if pending:
                    attempt = max(t.attempts or 1 for t in pending)
                    delay = self.retry_delays[min(attempt - 1, len(self.retry_delays) - 1)]
                    for t in pending:
                        self._retrying.add(t.id)
                    names = ", ".join(t.remote_path.replace("\\", "/").rsplit("/", 1)[-1] for t in pending[:3])
                    await self.core.journal.emit(
                        "download.retry_scheduled",
                        M(
                            "download.retry_scheduled", n=len(pending), peer=pending[0].username,
                            names=names + ("…" if len(pending) > 3 else ""), attempt=attempt + 1,
                            max=self.max_attempts, delay=_human_delay(delay),
                        ),
                        release_group_id=c.release_group_id, candidate_id=candidate_id,
                        data={"transfers": [t.id for t in pending], "delay_s": delay, "attempt": attempt + 1},
                    )
                    asyncio.create_task(self._retry_later([t.id for t in pending], delay))
                return
            if in_flight:
                return  # refused for good, the rest still coming: judged when the source is done
            reasons = ", ".join(f"{k} ×{v}" for k, v in Counter(t.error or t.state for t in refused).items())
            tried = max(t.attempts or 1 for t in refused)
            reason = (
                M("reason.refused_after", n=len(refused), max=tried, reasons=reasons) if tried > 1
                else M("reason.refused", n=len(refused), reasons=reasons)
            )
            if not any(t.state == TransferState.COMPLETE for t in audio):
                # Nothing came from this peer: the album goes to the next one, as always
                await self._fail_candidate(candidate_id, reason, abandon_pending=False)
                return
            # What arrived stays; the refused tracks are asked to other peers that have them
            await self._mark_failed(candidate_id, reason)
            relayed = await self._relay_refused(c.release_group_id, candidate_id)
            if not relayed:
                # Nobody else has them: the import says what is missing (« à compléter »)
                asyncio.create_task(self.core.importer.import_candidate(candidate_id, automatic=True))
            return
        elif in_flight:
            return

        # Extra files still in flight are dropped
        for t in ts:
            if t.state not in TERMINAL:
                await self.core.engine.abort(t.username, t.remote_path, "download")
        async with self.core.db.session() as s:
            row = await s.get(Candidate, candidate_id)
            assert row
            row.status = CandidateStatus.DOWNLOADED
            set_reason(row, "reject_reason", None)
            await s.commit()
        await self.core.journal.emit(
            "download.complete",
            M("download.complete_late" if status == CandidateStatus.FAILED else "download.complete", peer=c.username, n=len(audio)),
            release_group_id=c.release_group_id, candidate_id=candidate_id,
        )
        asyncio.create_task(self.core.importer.import_candidate(candidate_id, automatic=True))

    async def take_track(self, rg_id: int, track_id: int, candidate_id: int) -> None:
        """« Prendre chez… »: this track of the album, from this peer, now. Where it is being
        fetched (in progress, queued, paused) is cancelled first; nothing changes if the peer
        doesn't have it. A track already received stays as it is."""
        cover = await self.core.coverage.album(rg_id, offers=None)
        track = next((t for t in cover["tracks"] if t["track_id"] == track_id), None)
        if track is None:
            raise UserError("error.no_tracks_for_peer")
        if track["state"] in ("received", "in_library"):
            raise UserError("error.track_already_received")
        if not any(h["candidate_id"] == candidate_id for h in track["holders"]):
            raise UserError("error.no_tracks_for_peer")
        async with self.core.db.session() as s:
            to = await s.get(Candidate, candidate_id)
            assert to
            reason = M("reason.taken_elsewhere", peer=to.username).text
            fetching = [x["transfer_id"] for x in track["sources"] if x["state"] in ACTIVE]
            rows = list((await s.execute(select(Transfer).where(Transfer.id.in_(fetching))))) if fetching else []
            olds = set()
            for (t,) in rows:
                t.state, t.error, t.completed_at = TransferState.ABORTED, reason, datetime.now(UTC)
                if t.candidate_id:
                    olds.add(t.candidate_id)
            await s.commit()
            targets = [(t.id, t.username, t.remote_path) for (t,) in rows]
        for tid, username, path in targets:
            self.core.transfers.forget(tid)
            await self.core.transfers.stop_on_engine(username, path)
            self.core.hub.publish("transfer", {"id": tid, "state": TransferState.ABORTED, "speed": 0, "stuck": False})
        await self.complete_from(candidate_id, [track_id])
        # The previous sources may have nothing left in flight now: they are settled
        for cid in olds:
            asyncio.create_task(self.on_transfer_terminal(cid))

    async def _mark_failed(self, candidate_id: int, reason: Msg) -> None:
        """The source is done, with failures: it stays a source for what it brought."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if c:
                c.status = CandidateStatus.FAILED
                set_reason(c, "reject_reason", reason)
                await s.commit()

    async def _relay_refused(self, rg_id: int, from_id: int) -> list[int]:
        """The album's missing tracks, asked to the other peers that have them: best first (not
        silent last time, same format, then whole coverage, free slot, score), never a peer where that very file already
        failed or was cancelled. Returns the tracks relayed."""
        cover = await self.core.coverage.album(rg_id, offers=None)
        want = {t["track_id"] for t in cover["tracks"] if t["state"] == "missing"}
        if not want:
            return []
        async with self.core.db.session() as s:
            src = await s.get(Candidate, from_id)
            fmt = src.format if src else None
            cands = list((await s.execute(select(Candidate).where(Candidate.release_group_id == rg_id))).scalars())
            dead = {
                (cid, path) for cid, path in await s.execute(
                    select(Transfer.candidate_id, Transfer.remote_path).where(
                        Transfer.release_group_id == rg_id,
                        Transfer.state.in_([TransferState.FAILED, TransferState.ABORTED]),
                    )
                )
            }
        fillers = [f for f in cover["fillers"] if f["status"] != CandidateStatus.REJECTED]
        silent = await self.core.coverage.silent_peers(cands)
        fillers.sort(key=lambda f: (f["username"] in silent, f["format"] != fmt))  # stable: keeps coverage's order otherwise
        relayed: list[int] = []
        for f in fillers:
            tids = [
                x["track_id"] for x in f["tracks"]
                if x["track_id"] in want and (f["candidate_id"], x["filename"]) not in dead
            ]
            if not tids:
                continue
            await self.complete_from(f["candidate_id"], tids)
            await self.core.journal.emit(
                "download.relayed",
                M("download.relayed", n=len(tids), peer=f["username"]),
                release_group_id=rg_id, candidate_id=f["candidate_id"],
            )
            want -= set(tids)
            relayed += tids
            if not want:
                break
        return relayed

    async def _retry_later(self, transfer_ids: list[int], delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            for tid in transfer_ids:
                async with self.core.db.session() as s:
                    t = await s.get(Transfer, tid)
                    # The peer may have restarted it meanwhile: only re-request what still failed
                    still_failed = bool(t and t.state == TransferState.FAILED)
                    # Its source may have been dropped during the delay (another peer took over,
                    # the album was cancelled): nothing is asked from it any more
                    c = await s.get(Candidate, t.candidate_id) if t and t.candidate_id else None
                    still_chosen = bool(c and c.status == CandidateStatus.CHOSEN)
                if still_failed and still_chosen:
                    try:
                        await self.core.transfers.requeue(tid)
                    except EngineUnavailable as e:
                        log.info("retry impossible: %s", e)
        finally:
            for tid in transfer_ids:
                self._retrying.discard(tid)

    async def complete_from(self, candidate_id: int, track_ids: list[int]) -> int:
        """Mixing: download ONLY the requested tracks from this candidate.

        Tracks already received from other peers are kept; the import picks, track by track,
        the best file available.
        """
        cover = await self.core.coverage.album(await self._rg_of(candidate_id), offers=None)
        wanted = set(track_ids)
        # A peer can bring missing tracks, and better versions of tracks already shelved
        offers = [f for f in cover["fillers"] + cover["upgraders"] if f["candidate_id"] == candidate_id]
        files = list({x["track_id"]: x for f in offers for x in f["tracks"] if x["track_id"] in wanted}.values())
        if not files:
            raise UserError("error.no_tracks_for_peer")
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            assert c
            rg = await s.get(ReleaseGroup, c.release_group_id)
            assert rg
            artist = await s.get(Artist, rg.artist_id)
            assert artist
            dest = os.path.join(str(self.core.env.downloads_dir), f"album-{rg.id}", f"candidate-{c.id}")
            c.status = CandidateStatus.CHOSEN
            c.download_dir = dest
            existing = {
                t.remote_path: t
                for t in (await s.execute(select(Transfer).where(Transfer.candidate_id == c.id))).scalars()
            }
            sizes = {f["filename"]: f.get("size") for f in c.files}
            # A peer taken back (after a switch): its files cancelled back then, and not asked
            # again (another peer brought them), are no longer its. Left attached, they would
            # fail it once this round is done, and the album would never be shelved
            asked = {x["filename"] for x in files}
            for path, t in list(existing.items()):
                if path not in asked and t.state in TERMINAL and t.state != TransferState.COMPLETE:
                    t.candidate_id = None
                    del existing[path]
            rows = []
            for x in files:
                if x["filename"] in existing:
                    rows.append(existing[x["filename"]])
                    continue
                t = Transfer(
                    direction="download", username=c.username, remote_path=x["filename"],
                    local_path=os.path.join(dest, x["filename"].replace("\\", "/").rsplit("/", 1)[-1]),
                    size=sizes.get(x["filename"]), state=TransferState.QUEUED, attempts=1,
                    candidate_id=c.id, release_group_id=rg.id,
                )
                s.add(t)
                rows.append(t)
            rg.status = AlbumStatus.DOWNLOADING
            set_reason(rg, "status_reason", M("reason.complement_from", peer=c.username))
            await s.commit()
            label, username, rg_id, fmt = f"{artist.name} – {rg.title}", c.username, rg.id, c.format
            new_ids = [t.id for t in rows if t.remote_path not in existing]
            again = [t.id for t in rows if t.remote_path in existing and t.state != TransferState.COMPLETE]
            for t in rows:
                self.core.transfers.register("download", t.username, t.remote_path, t.id)
        received_fmts = sorted({x["format"] for x in cover["tracks"] for x in x["sources"] if x["state"] == "complete" and x.get("format")})
        mixed = bool(received_fmts and fmt and fmt not in received_fmts)
        self.core.hub.publish("album", {"id": rg_id, "status": AlbumStatus.DOWNLOADING})
        await self.core.journal.emit(
            "download.complement",
            M(
                "download.complement_mixed" if mixed else "download.complement", label=label, n=len(files),
                peer=username, titles=", ".join(x["title"] for x in files[:4]) + ("…" if len(files) > 4 else ""),
                received=", ".join(received_fmts), format=fmt,
            ),
            level="warning" if mixed else "info", release_group_id=rg_id, candidate_id=candidate_id,
            data={"tracks": [x["title"] for x in files], "files": [x["filename"] for x in files], "mixed_formats": mixed},
        )
        for tid in new_ids:
            async with self.core.db.session() as s:
                t = await s.get(Transfer, tid)
                assert t
                path, dest_dir = t.remote_path, os.path.dirname(t.local_path or dest)
            await self.core.engine.download(username, path, dest_dir)
        for tid in again:
            await self.core.transfers.requeue(tid, reset_attempts=True)
        return len(files)

    async def _rg_of(self, candidate_id: int) -> int:
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                raise UserError("error.candidate_not_found")
            return c.release_group_id

    async def reactivate(self, candidate_id: int, why: Msg) -> None:
        """A file of a dropped candidate restarts: the candidate and the album become active again."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c or c.status != CandidateStatus.FAILED:
                return
            c.status = CandidateStatus.CHOSEN
            set_reason(c, "reject_reason", None)
            rg = await s.get(ReleaseGroup, c.release_group_id)
            assert rg
            rg.status = AlbumStatus.DOWNLOADING
            set_reason(rg, "status_reason", M("reason.resume_from", peer=c.username))
            await s.commit()
            rg_id, username = rg.id, c.username
        self.core.hub.publish("album", {"id": rg_id, "status": AlbumStatus.DOWNLOADING})
        await self.core.journal.emit(
            "download.reactivated", M("download.reactivated", peer=username, why=why),
            release_group_id=rg_id, candidate_id=candidate_id,
        )

    async def resume_candidate(self, candidate_id: int) -> int:
        """Resumes a candidate: only files not received are requested again, on their existing rows."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                return 0
            ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == candidate_id))).scalars())
            missing = [t for t in ts if t.state != TransferState.COMPLETE]
            c.status = CandidateStatus.CHOSEN
            set_reason(c, "reject_reason", None)
            rg = await s.get(ReleaseGroup, c.release_group_id)
            assert rg
            rg.status = AlbumStatus.DOWNLOADING
            set_reason(rg, "status_reason", M("reason.resume_from", peer=c.username))
            await s.commit()
            rg_id, username, done = rg.id, c.username, len(ts) - len(missing)
        self.core.hub.publish("album", {"id": rg_id, "status": AlbumStatus.DOWNLOADING})
        await self.core.journal.emit(
            "download.resumed_candidate",
            M("download.resumed_candidate", peer=username, n=len(missing), done=done),
            release_group_id=rg_id, candidate_id=candidate_id,
        )
        for t in missing:
            if t.state in (TransferState.QUEUED, TransferState.INITIALIZING, TransferState.TRANSFERRING):
                continue
            await self.core.transfers.requeue(t.id, reset_attempts=True)
        if not missing:
            await self.on_transfer_terminal(candidate_id)
        return len(missing)

    async def abandon(self, candidate_id: int) -> int:
        """You drop a source: its unfinished files are cancelled, what arrived is kept. Nothing
        else starts on its own (cancelling an album goes through here): the album is wanted
        again, for the next hunt or another source you take."""
        dropped = await self._drop_source(candidate_id, M("reason.abandoned"))
        if dropped is None:
            return 0
        await self.core.journal.emit(
            "download.abandoned", M("download.abandoned", label=dropped["label"], peer=dropped["username"], n=len(dropped["ids"])),
            level="warning", release_group_id=dropped["rg_id"], candidate_id=candidate_id,
        )
        if not dropped["still_active"]:
            await self._set_status(dropped["rg_id"], AlbumStatus.WANTED, M("reason.abandoned"))
        return len(dropped["ids"])

    async def redownload(self, rg_id: int) -> int:
        """You want this album again: what is downloading is dropped, Soulseek is searched and its
        best version starts. The shelved files are replaced only once the new version is
        imported: if nobody has the album, nothing is deleted."""
        async with self.core.db.session() as s:
            rg = await s.get(ReleaseGroup, rg_id)
            if not rg:
                raise UserError("error.album_not_found")
            artist = await s.get(Artist, rg.artist_id)
            assert artist
            active = list((await s.execute(select(Candidate.id).where(
                Candidate.release_group_id == rg_id, Candidate.status == CandidateStatus.CHOSEN,
            ))).scalars())
            label, artist_id = f"{artist.name} – {rg.title}", artist.id
        name = "Soulseek"
        for cid in active:
            await self._drop_source(cid, M("reason.redownload", source=name))
        await self.core.journal.emit(
            "album.redownload", M("album.redownload", label=label, source=name, n=len(active)),
            artist_id=artist_id, release_group_id=rg_id, data={"dropped": active},
        )
        asyncio.create_task(self.hunt(rg_id, "manual", replace=True))
        return len(active)

    async def _drop_source(self, candidate_id: int, reason: Msg, file_reason: Msg | None = None) -> dict | None:
        """Cancels the unfinished files of a source (what arrived is kept) and marks it failed.
        The album status is left to the caller."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c or c.status not in (CandidateStatus.CHOSEN, CandidateStatus.FAILED):
                return None
            rg = await s.get(ReleaseGroup, c.release_group_id)
            artist = await s.get(Artist, rg.artist_id) if rg else None
            assert rg and artist
            pending = list((await s.execute(select(Transfer).where(
                Transfer.candidate_id == candidate_id, Transfer.state.not_in(list(TERMINAL)),
            ))).scalars())
            for t in pending:
                # Paused or never answered: the engine may not even track them any more
                t.state = TransferState.ABORTED
                # By you, unless the caller says otherwise (a source relieved by soulsick)
                t.error = (file_reason or M("reason.cancelled_by_you", n=1)).text
                t.completed_at = datetime.now(UTC)
            c.status = CandidateStatus.FAILED
            set_reason(c, "reject_reason", reason)
            still_active = (await s.execute(select(func.count()).where(
                Candidate.release_group_id == rg.id, Candidate.status == CandidateStatus.CHOSEN,
            ))).scalar_one()
            await s.commit()
            out = {
                "rg_id": rg.id, "label": f"{artist.name} – {rg.title}", "username": c.username,
                "ids": [t.id for t in pending], "still_active": still_active,
            }
            targets = [(t.username, t.remote_path) for t in pending]
        for tid in out["ids"]:
            self.core.transfers.forget(tid)
        for username_, path in targets:
            await self.core.transfers.stop_on_engine(username_, path)
        for tid in out["ids"]:
            self.core.hub.publish("transfer", {"id": tid, "state": TransferState.ABORTED, "speed": 0, "stuck": False})
        return out

    async def switch_peer(
        self, candidate_id: int, to: int | None = None, search: bool = False, stopped_minutes: int | None = None,
    ) -> int:
        """Switches a downloading source to another peer: what arrived is kept, the tracks not received
        yet are asked to `to` (or a new search is started). Returns the number of tracks asked.
        `stopped_minutes`: not by you, the source sent nothing more for that long (check_stopped)."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                raise UserError("error.candidate_not_found")
            if c.status != CandidateStatus.CHOSEN:
                raise UserError("error.source_not_active")
        track_ids: list[int] = []
        new_peer = None
        if not search:
            alts = await self.core.coverage.alternatives(candidate_id, limit=None)
            target = next((a for a in alts["alternatives"] if a["candidate_id"] == to), None)
            if target is None:
                raise UserError("error.no_tracks_for_peer")
            track_ids, new_peer = target["track_ids"], target["username"]
        reason = M("reason.switched", peer=new_peer) if new_peer else M("reason.switched_search", peer=c.username)
        if stopped_minutes:
            reason = M("reason.stopped", peer=new_peer)
        dropped = await self._drop_source(candidate_id, reason, file_reason=reason if stopped_minutes else None)
        if dropped is None:
            raise UserError("error.source_not_active")
        if search:
            await self.core.journal.emit(
                "download.switched_search", M("download.switched_search", label=dropped["label"], peer=dropped["username"]),
                release_group_id=dropped["rg_id"], candidate_id=candidate_id,
            )
            if not dropped["still_active"]:
                await self._set_status(dropped["rg_id"], AlbumStatus.WANTED, reason)
            asyncio.create_task(self.hunt(dropped["rg_id"], "manual"))
            return 0
        assert to is not None
        kind = "download.stopped_replaced" if stopped_minutes else "download.switched"
        await self.core.journal.emit(
            kind,
            M(kind, label=dropped["label"], old=dropped["username"], new=new_peer, n=len(track_ids), minutes=stopped_minutes),
            level="warning" if stopped_minutes else "info", release_group_id=dropped["rg_id"], candidate_id=to,
        )
        return await self.complete_from(to, track_ids)

    async def _fail_candidate(
        self, candidate_id: int, reason: Msg, try_next: bool = True, abandon_pending: bool = True,
    ) -> None:
        """`abandon_pending` : its files still queued are marked aborted (nothing will download
        them). Not when every file already reached an end: what is queued then was retried since."""
        async with self.core.db.session() as s:
            c = await s.get(Candidate, candidate_id)
            if not c:
                return
            c.status = CandidateStatus.FAILED
            set_reason(c, "reject_reason", reason)
            rg = await s.get(ReleaseGroup, c.release_group_id)
            assert rg
            artist = await s.get(Artist, rg.artist_id)
            assert artist
            pending = list(
                (await s.execute(select(Transfer).where(
                    Transfer.candidate_id == candidate_id, Transfer.state.not_in(list(TERMINAL))
                ))).scalars()
            )
            # Its unfinished files go with it: left "queued", nothing would ever download them,
            # and they still counted as active
            if abandon_pending:
                for t in pending:
                    t.state = TransferState.ABORTED
                    t.error = M("transfer.source_failed").text
                    t.completed_at = datetime.now(UTC)
            targets = [(t.id, t.username, t.remote_path) for t in pending]
            await s.commit()
            rg_id, label = rg.id, f"{artist.name} – {rg.title}"

        for tid, username, path in targets:
            if not abandon_pending:
                await self.core.engine.abort(username, path, "download")
                continue
            self.core.transfers.forget(tid)
            # Tolerates an engine that is down: often why the source failed in the first place
            await self.core.transfers.stop_on_engine(username, path)
            self.core.hub.publish(
                "transfer", {"id": tid, "state": TransferState.ABORTED, "speed": 0, "stuck": False}
            )

        await self.core.journal.emit(
            "download.failed", M("download.failed", label=label, reason=reason), level="warning",
            release_group_id=rg_id, candidate_id=candidate_id,
        )
        nxt = await self._fallbacks(rg_id) if try_next else []
        if nxt:
            await self.core.journal.emit(
                "hunt.fallback", M("hunt.fallback", label=label, next=f"{nxt[0].username} ({nxt[0].score}/100)"),
                release_group_id=rg_id, candidate_id=nxt[0].id,
            )
            # Raced like the first choice, not one peer at a time
            await self._start_best([c.id for c in nxt], (await self.core.settings.get()).hunter)
        else:
            await self._set_status(rg_id, AlbumStatus.WANTED, M("reason.last_failed", reason=reason))

    async def _fallbacks(self, rg_id: int) -> list[Candidate]:
        """The sources still proposed for this album, in the order of the hunt: the peers that did
        not stay silent since, then the score."""
        async with self.core.db.session() as s:
            props = [c for c in (await s.execute(select(Candidate).where(
                Candidate.release_group_id == rg_id, Candidate.status == CandidateStatus.PROPOSED,
            ))).scalars() if c.id not in self._racing]
        silent = await self.core.coverage.silent_peers(props)
        return sorted(props, key=lambda c: (c.username in silent, -(c.score or 0)))

    async def check_stalled(self) -> None:
        """Drops a candidate when none of its files started within STALL_MINUTES and the peer
        never accepted any of them (offline, unreachable, or ignoring us)."""
        limit = datetime.now(UTC) - timedelta(minutes=STALL_MINUTES)
        async with self.core.db.session() as s:
            chosen = list(
                (await s.execute(select(Candidate).where(Candidate.status == CandidateStatus.CHOSEN))).scalars()
            )
            stalled = []
            for c in chosen:
                ts = list((await s.execute(select(Transfer).where(Transfer.candidate_id == c.id))).scalars())
                if not ts:
                    continue
                if any(t.state == TransferState.PAUSED for t in ts):
                    continue  # paused by you: not an absent peer
                if any(t.remotely_queued and t.state not in TERMINAL for t in ts):
                    continue  # the peer accepted: we are waiting in its upload queue, not stalled
                started = any(t.started_at is not None or t.bytes_transferred > 0 for t in ts)
                # From the last time a file was asked: a source taken back (approved again,
                # resumed after a pause) gets its STALL_MINUTES from that moment
                asked = max(_aware(t.requested_at or t.created_at) for t in ts)
                if not started and asked < limit:
                    stalled.append(c.id)
        for cid in stalled:
            await self._fail_candidate(cid, M("reason.stalled", minutes=STALL_MINUTES))
        # Self-healing: a candidate whose transfers all ended but that was never re-evaluated
        # (restart during a retry delay, for instance) is picked up here.
        for c in chosen:
            if c.id not in stalled:
                await self.on_transfer_terminal(c.id)

    def state(self) -> dict:
        return {
            "current": self.current,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
        }


def _aware(dt: datetime) -> datetime:
    """SQLite gives the dates back without their time zone: they are UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _human_delay(seconds: float) -> str:
    return f"{round(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _audio_size(c: Candidate) -> int:
    return sum(f.get("size") or 0 for f in c.files if not f.get("extra"))


def _relief_tier(source: Candidate, c: Candidate) -> int | None:
    """How close a replacement is: 0 same edition and format, 1 same format, 2 a lighter format.
    Never a heavier one (FLAC 24-bit weighs about 4 times FLAC 16-bit, WAV twice)."""
    if c.format == source.format:
        return 0 if source.matched_release_id in (None, c.matched_release_id) else 1
    if source.format and c.format and is_better_or_equal(source.format, c.format) and _audio_size(c) <= _audio_size(source):
        return 2
    return None


def _is_complement(c: Candidate, ts: list[Transfer]) -> bool:
    """Only some tracks of its folder were asked, the others came from elsewhere (complete_from)."""
    whole = _only_useful(c.files, (c.score_detail or {}).get("useful"))
    asked = {t.remote_path for t in ts}
    return any(is_audio(f["filename"]) and f["filename"] not in asked for f in whole)


def _is_extra(path: str) -> bool:
    from ..quality import is_audio

    return not is_audio(path)
