"""Une source qui n'envoie rien au bout d'une minute, même si le pair a accepté, est mise en
concurrence avec d'autres sources de la même édition : l'album passe à la première qui envoie,
sans aide manuelle, y compris quand tu avais choisi la source toi-même.

Cas réel (homelab, novembre 2026) : Minecraft - Volume Beta validé chez un pair qui avait accepté
19 pistes sur 30 et n'envoyait rien. Rien ne l'aurait jamais lâché : soulsick ne lâche que les
pairs qui n'acceptent rien. 25 autres sources de la même édition attendaient. Des sources qui ont
envoyé un jour, 92 % l'ont fait en moins d'une minute, et aucune après 5.
"""

from datetime import UTC, datetime, timedelta

from fakes import TRACKS, peer_with_album
from sqlalchemy import select
from test_flow import ctx, hunt_only, wait_for  # noqa: F401

from soulsick.models import Candidate, Event, QualityProfile, Transfer, TransferState
from soulsick.scoring import RemoteFile
from soulsick.services.hunter import _relief_tier
from soulsick.slsk.engine import TransferUpdate

FILES = [f"{i + 1:02d} - {t}.flac" for i, (t, _) in enumerate(TRACKS)]


async def _approved(client, core, engine, peers, chosen, extra=()):
    """Album en mode validation, `chosen` approuvé à la main ; ses fichiers ne partent jamais."""
    await client.post("/api/auth/setup", json={"username": "admin", "password": "motdepasse"})
    settings = await core.settings.get()
    settings.hunter.race_seconds = 1
    await core.settings.save(settings)
    core.hunter.race_poll = 0.02
    r = await client.post("/api/artists", json={"mbid": "x", "primary_types": ["album"], "monitor": "none"})
    aid = r.json()["id"]
    rid = next(rg["id"] for rg in (await client.get(f"/api/artists/{aid}")).json()["release_groups"]
               if rg["title"] == "Nevermind")
    for f in FILES:
        engine.script[f"{chosen}:{f}"] = ["hold"]  # accepté, jamais envoyé
    engine.results = [*extra, *(peer_with_album(p) for p in peers)]
    await hunt_only(core, rid)
    cid = next(c["id"] for c in (await client.get(f"/api/albums/{rid}")).json()["candidates"] if c["username"] == chosen)
    await client.post(f"/api/candidates/{cid}/approve")
    async with core.db.session() as s:  # demandés il y a 2 minutes, comme dans le cas réel
        for t in (await s.execute(select(Transfer).where(Transfer.candidate_id == cid))).scalars():
            t.requested_at = datetime.now(UTC) - timedelta(minutes=2)
        await s.commit()
    return rid


async def _candidates(core, rid):
    async with core.db.session() as s:
        return {c.username: c for c in (await s.execute(select(Candidate).where(Candidate.release_group_id == rid))).scalars()}


async def _kinds(core):
    async with core.db.session() as s:
        return [e.kind for e in (await s.execute(select(Event).order_by(Event.id))).scalars()]


async def _age(core, rid, minutes):
    """Demandé il y a `minutes`, connecté à Soulseek depuis plus longtemps encore."""
    ago = datetime.now(UTC) - timedelta(minutes=minutes)
    core.hunter._online_since = ago - timedelta(hours=1)
    core.hunter.race_poll = 0.02
    async with core.db.session() as s:
        for t in (await s.execute(select(Transfer).where(Transfer.release_group_id == rid))).scalars():
            t.created_at = t.requested_at = ago
        await s.commit()


async def test_une_source_qui_n_envoie_rien_est_relevee_sans_toi(ctx):  # noqa: F811
    client, core, engine, env = ctx
    rid = await _approved(client, core, engine, ["muet", "fiable"], chosen="muet")

    async def silent_long_enough():
        await core.hunter.check_silent()
        return "download.relief_started" in await _kinds(core)

    await wait_for(silent_long_enough)

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    cands = await _candidates(core, rid)
    assert cands["muet"].status == "failed"
    assert sorted(p.rsplit("\\", 1)[-1] for u, p, _ in engine.downloads if u == "fiable") == sorted(FILES)
    assert "download.relieved" in await _kinds(core)
    assert await core.peers.track_records({"muet"}) == {"muet": "silent"}  # retenu pour la prochaine fois
    async with core.db.session() as s:  # annulés par soulsick, pas par toi
        errors = {t.error for t in (await s.execute(select(Transfer).where(Transfer.username == "muet"))).scalars()}
    assert errors == {"Sent nothing; fiable sent first and took over"}


async def test_personne_ne_releve_la_source_garde_sa_place(ctx):  # noqa: F811
    client, core, engine, env = ctx
    for f in FILES:
        engine.script[f"lent:{f}"] = ["hold"]
    rid = await _approved(client, core, engine, ["muet", "lent"], chosen="muet")

    async def nobody():
        await core.hunter.check_silent()
        return "download.relief_none" in await _kinds(core)

    await wait_for(nobody)

    async def settled():
        return (await _candidates(core, rid))["lent"].status == "proposed"

    await wait_for(settled)
    assert (await _candidates(core, rid))["muet"].status == "chosen"
    # lent a déjà été essayé pour muet : le tour suivant ne le redemande pas
    await core.hunter.check_silent()
    assert (await _kinds(core)).count("download.relief_started") == 1

    # 5 minutes sans un octet, plus personne à essayer : lâchée, et une nouvelle recherche
    engine.results = [peer_with_album("nouveau")]
    await _age(core, rid, 6)
    await core.hunter.check_silent()
    assert (await _candidates(core, rid))["muet"].status == "failed"

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    assert "download.relief_search" in await _kinds(core)
    assert len([u for u, _, _ in engine.downloads if u == "nouveau"]) == len(FILES)


async def test_la_releve_garde_le_format_choisi(ctx):  # noqa: F811
    """Cas réel : Volume Beta choisi en FLAC 16 bits (663 Mo), relevé par une source en 24 bits
    (2,85 Go). Mieux, mais 4 fois plus lourd : la relève reste au format choisi."""
    client, core, engine, env = ctx
    heavy = peer_with_album("lourd")
    heavy.files = [RemoteFile(f.filename, size=f.size, bit_depth=24, sample_rate=96000, duration=f.duration)
                   for f in heavy.files]
    # en tête des résultats, et meilleur score
    rid = await _approved(client, core, engine, ["muet", "pareil"], chosen="muet", extra=[heavy])

    async def relieved():
        await core.hunter.check_silent()
        return "download.relieved" in await _kinds(core)

    await wait_for(relieved)
    assert not [u for u, _, _ in engine.downloads if u == "lourd"]
    assert (await _candidates(core, rid))["pareil"].status == "chosen"


async def test_plus_personne_une_seule_relance_en_12_h(ctx):  # noqa: F811
    client, core, engine, env = ctx
    rid = await _approved(client, core, engine, ["muet"], chosen="muet")
    for f in FILES:  # la nouvelle recherche ne trouve que lui, toujours muet
        engine.script[f"muet:{f}"] = ["hold"]
    await _age(core, rid, 6)
    await core.hunter.check_silent()

    async def taken_again():
        async with core.db.session() as s:
            return len(list((await s.execute(select(Candidate).where(Candidate.status == "chosen"))).scalars())) == 1

    await wait_for(taken_again)
    await _age(core, rid, 6)
    await core.hunter.check_silent()
    assert (await _kinds(core)).count("download.relief_search") == 1
    assert await taken_again(), "il garde sa place"


async def _still_chosen(core, rid, name="muet"):
    await core.hunter.check_silent()
    return (await _candidates(core, rid))[name].status == "chosen"


async def test_la_file_qui_avance_est_respectee(ctx):  # noqa: F811
    client, core, engine, env = ctx
    rid = await _approved(client, core, engine, ["muet"], chosen="muet")
    async with core.db.session() as s:
        t = (await s.execute(select(Transfer).where(Transfer.release_group_id == rid))).scalars().first()
    for place in (9, 8):
        await core.transfers.on_update(TransferUpdate(
            direction="download", username=t.username, remote_path=t.remote_path, local_path=t.local_path, size=100,
            bytes_transferred=0, speed=0.0, state=TransferState.QUEUED, place_in_queue=place, error=None,
            state_changed=False, remotely_queued=True,
        ))
    core.transfers._watch[t.id]["progress_at"] -= timedelta(minutes=6)
    await _age(core, rid, 6)
    assert await _still_chosen(core, rid)
    core.transfers._watch[t.id]["advanced_at"] -= timedelta(minutes=6)
    assert not await _still_chosen(core, rid)


async def test_pause_et_deconnexion_respectees(ctx):  # noqa: F811
    client, core, engine, env = ctx
    rid = await _approved(client, core, engine, ["muet"], chosen="muet")
    await _age(core, rid, 6)
    core.hunter._online_since = datetime.now(UTC) - timedelta(minutes=1)  # revenu il y a une minute
    assert await _still_chosen(core, rid)
    await _age(core, rid, 6)
    async with core.db.session() as s:
        ids = [t.id for t in (await s.execute(select(Transfer))).scalars()]
    await client.post("/api/transfers/batch", json={"ids": ids[:1], "action": "pause"})
    assert await _still_chosen(core, rid)
    engine.logged_in = False
    core.hunter._watch_connection()
    assert core.hunter._online_since is None


async def test_la_releve_passe_a_un_format_plus_leger(ctx):  # noqa: F811
    client, core, engine, env = ctx
    async with core.db.session() as s:
        profile = (await s.execute(select(QualityProfile).order_by(QualityProfile.id))).scalars().first()
        profile.formats = [*profile.formats, "mp3-320"]
        await s.commit()
    mp3 = peer_with_album("mp3")
    mp3.files = [RemoteFile(f.filename.replace(".flac", ".mp3"), size=50, bitrate=320, duration=f.duration)
                 for f in mp3.files]
    await _approved(client, core, engine, ["muet"], chosen="muet", extra=[mp3])
    await core.hunter.check_silent()

    async def asked():
        return any(u == "mp3" for u, _, _ in engine.downloads)

    await wait_for(asked)


def test_paliers_de_releve():
    def cand(fmt, release=1, size=100):
        return Candidate(format=fmt, matched_release_id=release, files=[{"filename": "01.x", "size": size}])

    src = cand("flac")
    assert _relief_tier(src, cand("flac")) == 0
    assert _relief_tier(src, cand("flac", release=2)) == 1
    assert _relief_tier(src, cand("mp3-320", release=2, size=30)) == 2
    assert _relief_tier(src, cand("flac-24", size=400)) is None
    assert _relief_tier(src, cand("wav", size=200)) is None, "moins bien classé, mais plus lourd"
