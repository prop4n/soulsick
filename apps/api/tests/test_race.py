"""En mode auto, la première piste est demandée à plusieurs sources comparables : l'album va à la
première qui envoie, pas à celle qui a le meilleur score sur le papier.

Cas réel (homelab, novembre 2026) : la moitié des sources retenues n'a jamais rien envoyé, et un
album attendait jusqu'à 30 minutes par source muette avant de passer à la suivante.
"""

from datetime import UTC, datetime, timedelta

from fakes import TRACKS, peer_with_album
from sqlalchemy import select
from test_flow import ctx, wait_for  # noqa: F401

from soulsick.messages import M
from soulsick.models import Candidate, Event, Transfer, TransferState

FILE1 = f"01 - {TRACKS[0][0]}.flac"


async def _auto_album(client, core, engine, peers, race_seconds=180):
    await client.post("/api/auth/setup", json={"username": "admin", "password": "motdepasse"})
    settings = await core.settings.get()
    settings.hunter.race_seconds = race_seconds
    await core.settings.save(settings)
    core.hunter.race_poll = 0.02
    r = await client.post("/api/artists", json={"mbid": "x", "primary_types": ["album"], "monitor": "none"})
    aid = r.json()["id"]
    rid = next(rg["id"] for rg in (await client.get(f"/api/artists/{aid}")).json()["release_groups"]
               if rg["title"] == "Nevermind")
    engine.results = [peer_with_album(p) for p in peers]
    await core.hunter.hunt(rid)
    return rid


async def _candidates(core, rid):
    async with core.db.session() as s:
        return {c.username: c for c in (await s.execute(select(Candidate).where(Candidate.release_group_id == rid))).scalars()}


async def _kinds(core):
    async with core.db.session() as s:
        return [e.kind for e in (await s.execute(select(Event).order_by(Event.id))).scalars()]


async def test_l_album_va_au_premier_pair_qui_envoie(ctx):  # noqa: F811
    client, core, engine, env = ctx
    engine.script[f"muet:{FILE1}"] = ["hold"]  # accepte, n'envoie jamais
    rid = await _auto_album(client, core, engine, ["muet", "fiable"])

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    cands = await _candidates(core, rid)
    assert cands["muet"].status == "proposed"  # rendu aux propositions, pas en échec
    asked = [(u, p.rsplit("\\", 1)[-1]) for u, p, _ in engine.downloads]
    assert ("muet", FILE1) in asked and [n for u, n in asked if u == "muet"] == [FILE1]  # rien d'autre
    assert sorted(n for u, n in asked if u == "fiable") == sorted(f"{i + 1:02d} - {t}.flac" for i, (t, _) in enumerate(TRACKS))
    async with core.db.session() as s:
        probe = (await s.execute(select(Transfer).where(Transfer.username == "muet"))).scalar_one()
    assert probe.state == TransferState.ABORTED and probe.candidate_id is None
    assert "hunt.race_won" in await _kinds(core)


async def test_personne_n_envoie_l_album_reste_au_meilleur(ctx):  # noqa: F811
    client, core, engine, env = ctx
    engine.script[f"muet:{FILE1}"] = ["hold"]
    engine.script[f"lent:{FILE1}"] = ["hold"]
    rid = await _auto_album(client, core, engine, ["muet", "lent"], race_seconds=1)

    async def decided():
        return "hunt.race_none" in await _kinds(core)

    await wait_for(decided)

    async def settled():
        # The other source given back, and the rest of the album asked from muet (a moment later)
        cands = await _candidates(core, rid)
        if not all(c.status != "chosen" or c.username == "muet" for c in cands.values()):
            return False
        async with core.db.session() as s:
            n = len(list((await s.execute(select(Transfer).where(Transfer.candidate_id == cands["muet"].id))).scalars()))
        return n == len(TRACKS)

    await wait_for(settled)
    cands = await _candidates(core, rid)
    assert cands["muet"].status == "chosen" and cands["lent"].status == "proposed"
    async with core.db.session() as s:
        rows = list((await s.execute(select(Transfer).where(Transfer.candidate_id == cands["muet"].id))).scalars())
    assert len(rows) == len(TRACKS)  # sa première piste gardée (toujours en attente), pas redemandée
    assert [p for u, p, _ in engine.downloads if u == "muet"].count(rows[0].remote_path) == 1


async def test_tous_refusent_le_meilleur_repart_de_zero(ctx):  # noqa: F811
    client, core, engine, env = ctx
    engine.script[f"muet:{FILE1}"] = ["fail:File not shared.", "complete"]
    engine.script[f"lent:{FILE1}"] = ["fail:File not shared."]
    rid = await _auto_album(client, core, engine, ["muet", "lent"])

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    async with core.db.session() as s:
        failed = list((await s.execute(select(Transfer).where(Transfer.state == TransferState.FAILED))).scalars())
    assert failed and all(t.candidate_id is None for t in failed)  # les essais refusés ne pèsent pas sur la source


async def test_un_seul_pair_pas_de_course(ctx):  # noqa: F811
    client, core, engine, env = ctx
    rid = await _auto_album(client, core, engine, ["seul"])

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    assert "hunt.race_started" not in await _kinds(core)


async def _race_perdue(client, core, engine, race_seconds=1):
    """muet et lent n'envoient rien : muet garde l'album, l'essai de lent est détaché."""
    engine.script[f"muet:{FILE1}"] = ["hold"]
    engine.script[f"lent:{FILE1}"] = ["hold"]
    rid = await _auto_album(client, core, engine, ["muet", "lent"], race_seconds=race_seconds)

    async def given_back():
        async with core.db.session() as s:
            t = (await s.execute(select(Transfer).where(Transfer.username == "lent"))).scalar_one_or_none()
        return t is not None and t.state == TransferState.ABORTED and t.candidate_id is None

    await wait_for(given_back)
    return rid


async def _essai(core, username, *, waited: timedelta, ago: timedelta = timedelta(0)):
    async with core.db.session() as s:
        t = (await s.execute(select(Transfer).where(Transfer.username == username))).scalar_one()
        t.completed_at = datetime.now(UTC) - ago
        t.created_at = t.completed_at - waited
        await s.commit()


async def test_un_perdant_muet_une_minute_est_retenu(ctx):  # noqa: F811
    client, core, engine, env = ctx
    await _race_perdue(client, core, engine)
    await _essai(core, "lent", waited=timedelta(seconds=61))
    assert await core.peers.track_records({"lent"}) == {"lent": "silent"}
    # un mois plus tard, il a droit à une nouvelle chance
    await _essai(core, "lent", waited=timedelta(seconds=61), ago=timedelta(days=31))
    assert await core.peers.track_records({"lent"}) == {}


async def test_un_perdant_battu_en_2_secondes_n_est_pas_retenu(ctx):  # noqa: F811
    client, core, engine, env = ctx
    await _race_perdue(client, core, engine)
    await _essai(core, "lent", waited=timedelta(seconds=2))
    assert await core.peers.track_records({"lent"}) == {}


async def test_un_fichier_annule_chez_un_pair_qui_envoyait_n_est_pas_un_silence(ctx):  # noqa: F811
    """Les pairs envoient un fichier à la fois : le suivant attend, son pair n'est pas muet."""
    client, core, engine, env = ctx
    rid = await _race_perdue(client, core, engine)
    await _essai(core, "lent", waited=timedelta(minutes=10))
    now = datetime.now(UTC)
    async with core.db.session() as s:
        s.add(Transfer(direction="download", username="lent", remote_path="x\\02.flac", release_group_id=rid,
                       state=TransferState.COMPLETE, bytes_transferred=100, created_at=now - timedelta(minutes=10),
                       started_at=now - timedelta(minutes=9), completed_at=now - timedelta(minutes=8)))
        await s.commit()
    assert await core.peers.track_records({"lent"}) == {"lent": "delivered"}


async def test_le_moteur_confirme_l_annulation_le_silence_reste_date(ctx):  # noqa: F811
    client, core, engine, env = ctx
    await _race_perdue(client, core, engine)
    async with core.db.session() as s:
        t = (await s.execute(select(Transfer).where(Transfer.username == "lent"))).scalar_one()
    await engine.emit("lent", t.remote_path, t.local_path, TransferState.ABORTED)
    async with core.db.session() as s:
        assert (await s.get(Transfer, t.id)).completed_at is not None


async def test_le_choix_de_secours_passe_par_la_course(ctx):  # noqa: F811
    """La source lâche : les suivantes sont mises en course, sans celle qu'on sait muette."""
    client, core, engine, env = ctx
    for p in ("muet", "lent"):
        engine.script[f"{p}:{FILE1}"] = ["hold"]
    rid = await _auto_album(client, core, engine, ["muet", "lent", "fiable", "rapide"], race_seconds=1)

    async def imported():
        return (await client.get(f"/api/albums/{rid}")).json()["status"] == "imported"

    await wait_for(imported)
    started = []

    async def spy(ids, cfg):
        started.append(await core.hunter._contestants(ids, cfg.race_peers))

    core.hunter._start_best = spy
    async with core.db.session() as s:
        for c in (await s.execute(select(Candidate))).scalars():
            c.status = "chosen" if c.username == "muet" else "proposed"
        await s.commit()
        lent = (await s.execute(select(Transfer).where(Transfer.username == "lent"))).scalar_one()
        lent.created_at = lent.completed_at - timedelta(seconds=61)
        await s.commit()
    cands = await _candidates(core, rid)
    await core.hunter._fail_candidate(cands["muet"].id, M("raw", text="x"))
    assert started == [[cands["fiable"].id, cands["rapide"].id]]
    page = [c["username"] for c in (await client.get(f"/api/albums/{rid}")).json()["candidates"]]
    assert page.index("lent") > max(page.index("fiable"), page.index("rapide"))
