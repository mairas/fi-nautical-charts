"""Tests for the downloader's refresh pass.

Refresh is the step a monthly run spends most of its hours in, and the one whose
result is hardest to read: it reports counts, not charts, and a wrong count looks
exactly like a right one. What is pinned here is the classification -- which
answer from the server means which thing -- because everything downstream is
decided by it, including whether the archive is allowed to remember that it was
checked at all.
"""

import argparse
import datetime
import sqlite3
import types

import pytest

import traficom_dl


def make_archive(path, tiles, downloaded="2026-08-10"):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT)")
    con.execute("CREATE TABLE tiles (zoom_level INT, tile_column INT, "
                "tile_row INT, tile_data BLOB)")
    # the archive's own index. Without it INSERT OR REPLACE has nothing to
    # conflict on, so a re-stored tile is appended beside the old one.
    con.execute("CREATE UNIQUE INDEX tile_index ON tiles "
                "(zoom_level, tile_column, tile_row)")
    con.execute("CREATE TABLE _errors (z INT, x INT, y INT, since TEXT, "
                "PRIMARY KEY (z, x, y))")
    con.execute("INSERT INTO metadata VALUES ('downloaded', ?)", (downloaded,))
    con.execute("INSERT INTO metadata VALUES ('wmts_layer', 'Yleiskartat 250k public')")
    for z, x, y in tiles:
        con.execute("INSERT INTO tiles VALUES (?,?,?,?)",
                    (z, x, (1 << z) - 1 - y, b"tile"))
    con.commit()
    return con


def carry(con, tiles, since=None):
    """Leave tiles in `_errors` as an earlier refresh would have, with the date
    their re-check has to start from when one was recorded."""
    con.executemany("INSERT INTO _errors VALUES (?,?,?,?)",
                    [(z, x, y, since) for z, x, y in tiles])
    con.commit()


def errors_in(path):
    con = sqlite3.connect(path)
    return sorted(con.execute("SELECT z, x, y FROM _errors"))


def carried_dates(path):
    con = sqlite3.connect(path)
    return {(z, x, y): d for z, x, y, d in con.execute("SELECT z, x, y, since FROM _errors")}


# If-Modified-Since asks "changed after", so a sweep from a date asks from the
# day after it. Spelled out rather than computed, so a test cannot agree with
# the code by sharing its arithmetic.
FROM_SEP_1 = "Wed, 02 Sep 2026 00:00:00 +0000"
FROM_OCT_1 = "Fri, 02 Oct 2026 00:00:00 +0000"
FROM_NOV_1 = "Mon, 02 Nov 2026 00:00:00 +0000"


@pytest.fixture
def archive(tmp_path):
    return tmp_path / "fi-yleiskartat250k-2026-06-02.mbtiles"


def run_refresh(monkeypatch, con, answers, z=8, asked=None):
    """Drive one zoom of refresh with the server's answers decided by the test.

    `fetch` is the module's one call site for asking the server anything, and it
    is the only seam stubbed here: which tiles get asked about is what refresh
    decides, so a test that supplied the candidates too could not see it decide
    wrongly. Nothing reaches the network, and the loop under test is the real
    one. `asked`, when given, records the If-Modified-Since each tile was
    asked with.
    """
    def fetch(src, z, x, y, ims=None):
        if asked is not None:
            asked[(x, y)] = ims
        return (x, y, answers[(x, y)], b"new")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    # No limits: a refresh reads them only to clamp a --bbox, and asking for the
    # real ones fetches GetCapabilities over the network from every test.
    return traficom_dl.refresh(con, args, src, limits=None, bbox=None, zooms=[z])


def test_a_refresh_asks_only_about_tiles_the_archive_holds(monkeypatch, archive):
    """Refresh re-checks coverage. New chart areas, and new zoom levels, are a
    fresh download's business.

    The download's descent asks for the children of every stored tile, which is
    one level past whatever the archive has. Traficom answers past a layer's
    real detail with near-blank tiles rather than 404, and those pass this
    module's blank test while failing the strip's -- so a refresh built on the
    descent grows a level that empties the whole set when it is processed.
    """
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73)])
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((z, x, y))
        return (x, y, "notmodified", b"")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    traficom_dl.refresh(con, args, src, limits=None, bbox=None, zooms=[8, 9])

    assert sorted(asked) == [(8, 147, 73), (8, 148, 73)]


def test_an_unchanged_tile_is_not_a_failure(monkeypatch, archive):
    """304 is the answer refresh exists to provoke: it asks with
    If-Modified-Since precisely so that a tile which has not been reseded costs
    a header and no body. Counting that as a failure makes a working sweep
    indistinguishable from a broken one -- and every tile in a quiet month
    answers this way."""
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73)])
    counts = run_refresh(monkeypatch, con,
                         {(147, 73): "notmodified", (148, 73): "notmodified"})

    assert counts["checked"] == 2
    assert counts["errors"] == 0
    assert counts["updated"] == 0 and counts["removed"] == 0


def test_an_unchanged_tile_is_not_recorded_for_repair(monkeypatch, archive):
    """`_errors` is the list `--repair` re-fetches. A tile that answered
    correctly does not belong on it, and 800k that do turn a repair into a
    fresh download."""
    con = make_archive(archive, [(8, 147, 73)])
    run_refresh(monkeypatch, con, {(147, 73): "notmodified"})

    con = sqlite3.connect(archive)
    assert con.execute("SELECT count(*) FROM _errors").fetchone()[0] == 0


def test_an_unchanged_tile_is_left_in_the_archive(monkeypatch, archive):
    """Not modified means keep, and it must not be confused with the empty
    answer that means the server has withdrawn the tile."""
    con = make_archive(archive, [(8, 147, 73)])
    run_refresh(monkeypatch, con, {(147, 73): "notmodified"})

    con = sqlite3.connect(archive)
    assert con.execute("SELECT count(*) FROM tiles").fetchone()[0] == 1


def test_a_sweep_that_found_nothing_new_still_advances_the_watermark(
        monkeypatch, archive):
    """The date is the next run's If-Modified-Since. Refusing to move it after a
    sweep in which nothing failed leaves every later run asking the same stale
    question and getting the same answer, for as long as the archive lives."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-08-10")
    run_refresh(monkeypatch, con, {(147, 73): "notmodified"})

    con = sqlite3.connect(archive)
    assert traficom_dl.get_meta(con, "downloaded") != "2026-08-10"


def test_a_failure_is_carried_and_the_watermark_still_advances(
        monkeypatch, archive):
    """A tile whose new edition did not transfer stays on the list, and the
    date its re-check has to start from is kept beside it. The watermark moves
    anyway: holding it back for a few failures out of hundreds of thousands
    makes every later run re-transfer everything reseded since, and a sweep
    that size is never free of transient failures."""
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73)], downloaded="2026-11-01")
    counts = run_refresh(monkeypatch, con, {(147, 73): "ok", (148, 73): "err"})

    assert counts["errors"] == 1
    assert carried_dates(archive) == {(8, 148, 73): "2026-11-01"}
    con = sqlite3.connect(archive)
    assert traficom_dl.get_meta(con, "downloaded") == datetime.date.today().isoformat()


def test_a_carried_tile_is_asked_from_before_it_failed(monkeypatch, archive):
    """The tile failed in a sweep from September 1. Asking it from November
    would get a 304 for an edition reseded in October that it never received,
    and it would stay stale with nothing left to say so."""
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    asked = {}
    run_refresh(monkeypatch, con, {(147, 73): "notmodified", (148, 73): "notmodified"},
                asked=asked)

    assert asked == {(147, 73): FROM_SEP_1, (148, 73): FROM_NOV_1}


def test_a_carried_tile_with_no_recorded_date_is_asked_from_the_watermark(
        monkeypatch, archive):
    """An archive whose failures held the watermark back has no date beside
    them; the watermark is the date they failed from."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-09-01")
    carry(con, [(8, 147, 73)])
    asked = {}
    run_refresh(monkeypatch, con, {(147, 73): "notmodified"}, asked=asked)

    assert asked == {(147, 73): FROM_SEP_1}


@pytest.mark.parametrize("answer", ["notmodified", "ok", "empty"])
def test_a_carried_tile_that_answers_leaves_the_list(monkeypatch, archive, answer):
    """Any answer settles the tile. A row left behind would be asked from its
    old date forever."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    run_refresh(monkeypatch, con, {(147, 73): answer})

    assert errors_in(archive) == []


def test_a_carried_tile_that_fails_again_keeps_its_date(monkeypatch, archive):
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    counts = run_refresh(monkeypatch, con, {(147, 73): "err"})

    assert counts["errors"] == 1
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}
    con = sqlite3.connect(archive)
    assert traficom_dl.get_meta(con, "downloaded") == datetime.date.today().isoformat()


def test_a_new_failure_beside_a_cleared_one_is_dated_by_this_sweep(
        monkeypatch, archive):
    """A tile that fails for the first time needs this sweep's baseline, not
    the older one of a tile carried beside it."""
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    run_refresh(monkeypatch, con, {(147, 73): "notmodified", (148, 73): "err"})

    assert carried_dates(archive) == {(8, 148, 73): "2026-11-01"}


def test_a_row_for_a_tile_the_archive_lacks_is_left_for_repair(
        monkeypatch, archive):
    """A failed tile the archive never got belongs to `--repair`, which
    fetches it whole. Refresh only re-checks what is held; asking about it here
    would make refresh a downloader of new coverage by the back door."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 150, 73)], since="2026-09-01")
    asked = {}
    run_refresh(monkeypatch, con, {(147, 73): "notmodified"}, asked=asked)

    assert list(asked) == [(147, 73)]
    assert carried_dates(archive) == {(8, 150, 73): "2026-09-01"}


def test_a_month_of_total_failure_costs_a_recheck_not_a_download(
        monkeypatch, archive):
    """Every tile failing advances the watermark too, so the next run has to
    ask every one of them from the old date. Asked from the new one they would
    all answer 304 over editions they never received."""
    tiles = [(8, 147, 73), (8, 148, 73)]
    con = make_archive(archive, tiles, downloaded="2026-11-01")
    run_refresh(monkeypatch, con, {(147, 73): "err", (148, 73): "err"})

    assert carried_dates(archive) == {t: "2026-11-01" for t in tiles}
    con = sqlite3.connect(archive)
    assert traficom_dl.get_meta(con, "downloaded") == datetime.date.today().isoformat()

    asked = {}
    run_refresh(monkeypatch, con, {(147, 73): "notmodified", (148, 73): "notmodified"},
                asked=asked)
    assert asked == {(147, 73): FROM_NOV_1, (148, 73): FROM_NOV_1}
    assert errors_in(archive) == []


def test_each_failure_is_asked_from_its_own_sweep_as_failures_move(
        monkeypatch, archive):
    """A sweep this size has a few transient failures every month, rarely on
    the same tiles twice. One date shared by every carried tile would stay at
    the first failure's for as long as any tile kept failing, which is every
    month, and a month in which everything fails would then re-check the whole
    layer from that first date."""
    con = make_archive(archive, [(8, 147, 73), (8, 148, 73), (8, 149, 73)])

    def month(downloaded, answers):
        # the date the previous run would have stamped, had it run that day
        con = sqlite3.connect(archive)
        traficom_dl.set_meta(con, "downloaded", downloaded)
        con.commit()
        asked = {}
        run_refresh(monkeypatch, con, answers, asked=asked)
        return asked

    month("2026-09-01", {(147, 73): "err", (148, 73): "notmodified",
                         (149, 73): "notmodified"})
    month("2026-10-01", {(147, 73): "notmodified", (148, 73): "err",
                         (149, 73): "notmodified"})
    asked = month("2026-11-01", {(147, 73): "err", (148, 73): "err",
                                 (149, 73): "err"})

    assert asked == {(147, 73): FROM_NOV_1, (148, 73): FROM_OCT_1,
                     (149, 73): FROM_NOV_1}
    assert carried_dates(archive) == {(8, 147, 73): "2026-11-01",
                                      (8, 148, 73): "2026-10-01",
                                      (8, 149, 73): "2026-11-01"}


def test_carried_tiles_at_two_zooms_are_settled_apart(monkeypatch, archive):
    """The same column and row at two zooms are two tiles, each with its own
    date. The carried rows in use are all at the deepest zoom, so a mix-up
    between levels would show nowhere else. The shallower one fails, so a clear
    that ignored the zoom would take its row with the deeper one's."""
    con = make_archive(archive, [(8, 147, 73), (9, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    carry(con, [(9, 147, 73)], since="2026-10-01")
    answers = {(8, 147, 73): "err", (9, 147, 73): "notmodified"}
    asked = {}

    def fetch(src, z, x, y, ims=None):
        asked[(z, x, y)] = ims
        return (x, y, answers[(z, x, y)], b"new")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    traficom_dl.refresh(con, args, src, limits=None, bbox=None, zooms=[8, 9])

    assert asked == {(8, 147, 73): FROM_SEP_1, (9, 147, 73): FROM_OCT_1}
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}


def test_an_errors_table_from_before_dates_is_brought_forward(
        monkeypatch, archive):
    """Archives in use have failed tiles recorded without a date, from when a
    failure held the watermark back -- so the watermark is their date, and a
    repeat failure has to write it down before the watermark moves past it."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-09-01")
    con.execute("DROP TABLE _errors")
    con.execute("CREATE TABLE _errors (z INTEGER, x INTEGER, y INTEGER, "
                "PRIMARY KEY (z, x, y))")
    con.execute("INSERT INTO _errors VALUES (8, 147, 73)")
    con.commit()
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    # every run opens the archive this way, so the second must find nothing to do
    traficom_dl.init_db(con, src, "full")
    traficom_dl.init_db(con, src, "full")
    asked = {}
    run_refresh(monkeypatch, con, {(147, 73): "err"}, asked=asked)

    assert asked == {(147, 73): FROM_SEP_1}
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}


def replay(monkeypatch, con, answer, asked=None):
    """Run the `_errors` replay that --repair and a resumed download start with."""
    def fetch(src, z, x, y, ims=None):
        if asked is not None:
            asked.append((z, x, y))
        return (x, y, answer, b"new")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    traficom_dl.init_db(con, src, "full")
    return traficom_dl.retry_errors(con, src, concurrency=1)


@pytest.mark.parametrize("answer", ["ok", "empty"])
def test_a_replay_leaves_a_held_tile_to_the_next_refresh(
        monkeypatch, archive, answer):
    """A row for a tile the archive holds is one a refresh failed on, and the
    only record that the tile may be stale. Refresh re-checks it from its date;
    a replay that cleared the row would lose that date."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    asked = []
    recovered = replay(monkeypatch, con, answer, asked)

    assert (recovered, asked) == (0, [])
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}
    con = sqlite3.connect(archive)
    assert con.execute("SELECT tile_data FROM tiles").fetchall() == [(b"tile",)]


def test_a_repair_fetches_what_is_absent_and_keeps_carried_tiles(
        monkeypatch, archive, capsys):
    """The same column and row is held at one zoom and absent at the next, so a
    match that ignored the zoom would skip the absent tile."""
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((z, x, y))
        return (x, y, "ok", b"new")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    traficom_dl.init_db(con, src, "full")
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    only = (147, 147, 73, 73)
    traficom_dl.repair(con, args, src, {8: only, 9: only}, None, [8, 9])

    assert asked == [(9, 147, 73)]
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}
    out = capsys.readouterr().out
    assert "recovered 1, 2 stored, 0 still failing" in out
    assert "1 stored tiles" in out and "--refresh" in out


def test_a_replayed_tile_the_archive_lacks_is_recovered(monkeypatch, archive):
    """The rows the download modes and --repair record themselves: tiles that
    never arrived. Fetched whole, as they always were."""
    con = make_archive(archive, [], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)])
    recovered = replay(monkeypatch, con, "ok")

    assert recovered == 1
    assert errors_in(archive) == []
    con = sqlite3.connect(archive)
    assert con.execute("SELECT zoom_level, tile_column, tile_row, tile_data "
                       "FROM tiles").fetchall() == [(8, 147, 255 - 73, b"new")]


@pytest.mark.parametrize("answer, left", [("empty", []), ("err", [(8, 147, 73)])])
def test_a_replayed_missing_tile_leaves_the_list_only_when_answered(
        monkeypatch, archive, answer, left):
    con = make_archive(archive, [], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)])

    assert replay(monkeypatch, con, answer) == 0
    assert errors_in(archive) == left


def download(monkeypatch, archive, fetch, *options):
    """A command-line run over tile 147/73 at z8 and its first child at z9."""
    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    monkeypatch.setattr(traficom_dl, "_editions", {"newest": None, "oldest": None})
    limits = {8: (147, 147, 73, 73), 9: (294, 294, 146, 146)}
    monkeypatch.setattr(traficom_dl, "parse_limits", lambda layer: limits)
    monkeypatch.setattr(traficom_dl, "bbox_limits", lambda *a: limits)
    monkeypatch.setattr(traficom_dl, "build_coverage", lambda *a: {(147, 73)})
    traficom_dl.run(traficom_dl.build_parser().parse_args(
        ["--out", str(archive), "--concurrency", "1", *options]))


ENC = ("--source", "wms", "--mode", "coverage", "--coverage-zoom", "8",
       "--minzoom", "8", "--maxzoom", "9")


def test_a_coverage_download_finishes_once_a_failing_tile_answers(
        monkeypatch, tmp_path, capsys):
    """The tile fails the first run and the second run's startup retry, then
    answers when the zoom asks for it. A row left behind for it would stop
    every later run at this zoom, and no refresh can clear it: the ENC source
    has none."""
    archive = tmp_path / "enc.mbtiles"
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((z, x, y))
        return (x, y, "err" if len(asked) <= 6 else "ok", b"new")

    download(monkeypatch, archive, fetch, *ENC)
    assert "INCOMPLETE" in capsys.readouterr().out
    download(monkeypatch, archive, fetch, *ENC)

    assert asked == [(8, 147, 73)] * 7 + [(9, 294, 146)]
    assert "unrecovered errors 0" in capsys.readouterr().out


def test_a_coverage_archive_with_a_row_for_a_stored_tile_can_finish(
        monkeypatch, tmp_path, capsys):
    """The row can be older than the tile, from a run that failed on it before
    another run stored it."""
    archive = tmp_path / "enc.mbtiles"
    con = make_archive(archive, [(8, 147, 73)])
    carry(con, [(8, 147, 73)])
    con.close()
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((z, x, y))
        return (x, y, "ok", b"new")

    download(monkeypatch, archive, fetch, *ENC)

    assert asked == [(9, 294, 146)]
    assert "unrecovered errors 0" in capsys.readouterr().out


def test_a_full_download_clears_a_failed_tile_it_goes_on_to_store(
        monkeypatch, archive):
    con = make_archive(archive, [])
    carry(con, [(8, 147, 73)])
    con.close()
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((z, x, y))
        # the startup retry asks three times before the zoom does
        return (x, y, "err" if len(asked) <= 3 else "ok", b"new")

    download(monkeypatch, archive, fetch, "--layer", "Yleiskartat 250k public",
             "--mode", "full", "--maxzoom", "8")

    assert asked == [(8, 147, 73)] * 4
    # a finished run with nothing left on the list drops it
    tables = sqlite3.connect(archive).execute(
        "SELECT name FROM sqlite_master WHERE name='_errors'").fetchall()
    assert tables == []


def test_a_full_download_does_not_count_carried_tiles_as_its_errors(
        monkeypatch, archive, capsys):
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73)], since="2026-09-01")
    con.close()

    download(monkeypatch, archive,
             lambda src, z, x, y, ims=None: (x, y, "ok", b"new"),
             "--layer", "Yleiskartat 250k public", "--mode", "full")

    out = capsys.readouterr().out
    assert "requested 1, stored 2, empty 0, unrecovered errors 0" in out
    assert "1 stored tiles" in out and "--refresh" in out
    assert carried_dates(archive) == {(8, 147, 73): "2026-09-01"}


def test_a_download_run_does_not_move_an_existing_watermark(monkeypatch, archive):
    """No download mode re-checks a tile the archive already holds -- coverage
    and full skip them, mask and fill keep what is stored -- so the end of a
    download run is not a date any held tile was checked on. Stamped as the
    refresh baseline, it would carry a tile reseded since the last refresh past
    its edition unseen."""
    monkeypatch.setattr(traficom_dl, "_editions", {"newest": None, "oldest": None})
    con = make_archive(archive, [(8, 147, 73)], downloaded="2026-11-01")
    traficom_dl.finish_run(con)
    con.commit()

    assert traficom_dl.get_meta(con, "downloaded") == "2026-11-01"


def test_a_first_download_stamps_the_watermark(monkeypatch, archive):
    monkeypatch.setattr(traficom_dl, "_editions", {"newest": None, "oldest": None})
    con = make_archive(archive, [(8, 147, 73)])
    con.execute("DELETE FROM metadata WHERE name='downloaded'")
    traficom_dl.finish_run(con)
    con.commit()

    assert traficom_dl.get_meta(con, "downloaded") == datetime.date.today().isoformat()


def test_a_reseded_tile_is_stored_and_counted(monkeypatch, archive):
    con = make_archive(archive, [(8, 147, 73)])
    counts = run_refresh(monkeypatch, con, {(147, 73): "ok"})

    assert counts["updated"] == 1 and counts["errors"] == 0
    con = sqlite3.connect(archive)
    assert con.execute("SELECT tile_data FROM tiles").fetchone()[0] == b"new"


def test_a_withdrawn_tile_is_removed(monkeypatch, archive):
    con = make_archive(archive, [(8, 147, 73)])
    counts = run_refresh(monkeypatch, con, {(147, 73): "empty"})

    assert counts["removed"] == 1 and counts["errors"] == 0
    con = sqlite3.connect(archive)
    assert con.execute("SELECT count(*) FROM tiles").fetchone()[0] == 0


def test_a_bbox_still_narrows_a_refresh(monkeypatch, archive):
    """`--bbox` selects an area to re-check. The candidates come from the
    archive now rather than from a generated rectangle, and the clamp has to
    survive that move: a flag that selects nothing and says nothing is worse
    than one that is refused."""
    con = make_archive(archive, [(8, 147, 73), (8, 200, 73)])
    asked = []

    def fetch(src, z, x, y, ims=None):
        asked.append((x, y))
        return (x, y, "notmodified", b"")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    # exactly the ground under tile (147, 73)
    bbox = (traficom_dl.x2lon(147, 8), traficom_dl.y2lat(74, 8),
            traficom_dl.x2lon(148, 8), traficom_dl.y2lat(73, 8))
    traficom_dl.refresh(con, args, src, limits={8: (0, 255, 0, 255)},
                        bbox=bbox, zooms=[8])

    assert asked == [(147, 73)]


def test_a_bbox_refresh_keeps_the_carried_tiles_outside_it(monkeypatch, archive):
    """A refresh narrowed to an area never asks about carried tiles outside it,
    so they stay carried with the date they need."""
    con = make_archive(archive, [(8, 147, 73), (8, 200, 73)], downloaded="2026-11-01")
    carry(con, [(8, 147, 73), (8, 200, 73)], since="2026-09-01")
    asked = {}

    def fetch(src, z, x, y, ims=None):
        asked[(x, y)] = ims
        return (x, y, "notmodified", b"")

    monkeypatch.setattr(traficom_dl, "fetch", fetch)
    src = traficom_dl.parse_source("wmts", "Yleiskartat 250k public")
    args = argparse.Namespace(mode="full", full_until=None, concurrency=1)
    bbox = (traficom_dl.x2lon(147, 8), traficom_dl.y2lat(74, 8),
            traficom_dl.x2lon(148, 8), traficom_dl.y2lat(73, 8))
    traficom_dl.refresh(con, args, src, limits={8: (0, 255, 0, 255)},
                        bbox=bbox, zooms=[8])

    assert asked == {(147, 73): FROM_SEP_1}
    assert carried_dates(archive) == {(8, 200, 73): "2026-09-01"}
