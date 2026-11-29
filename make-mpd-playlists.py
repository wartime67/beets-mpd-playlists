#!/usr/bin/env python3
"""
make-mpd-playlists.py
=====================
Lejátszási listák (.m3u) generálása a beets adatbázisából, régi listák
karbantartása és az MPD frissítése — egy lépésben.

Működés (fő lépések)
--------------------
1. A beets SQLite adatbázis (csak olvasható módon) kinyitása; az `items` és
   `albums` táblák kiolvasása.
2. Az itemek `albumartist` szerinti csoportosítása casefold-dal, tehát
   kis-/nagybetű- és ékezetfüggetlenül („System Of A Down" és
   „System of a Down" egy előadó).
3. Minden olyan előadó, akinek legalább MIN_ALBUMS (alapértelmezés: 3) albuma
   van, egy-egy .m3u listát kap a playlist-könyvtárban. A listaneve a
   leggyakoribb tag-variáns, szóközökre és specális karakterekre megtisztítva.
4. A meglévő (nem generált) playlistek validálása: soronként létezik-e a fájl
   a zenei gyökérben. AMI 0%-BAN ÉRVÉNYES, azt törli; a részlegesen érvényeseket
   csak jelzi, nem nyúl hozzájuk.
5. MPD frissítése a TCP-socketen: `update` futtatása, megvárása, majd
   `listplaylists` ellenőrzés — minden generált listának látszania kell.

Biztonság / nem nyúlunk hozzá
-----------------------------
* A beets DB-t kizárólag olvasható módon nyitjuk meg (`mode=ro`).
* A zenei fájlokhoz és tagekhez nem nyúlunk — csak a playlist-könyvtárba írunk.
* Az MPD jelszót futásidőben olvassuk ki az mpd.conf-ból; se a szkriptbe, se a
  kimenetbe nem kerül. A config formátuma:  password "jelszó@engedély"  — a
  kliens csak a `@` ELŐTTI részt küldi, és csak az érvényes (nem `#`-vel
  kezdődő) sor számít, mert a config kommentjében példa-passwordsor is áll.

Feltételezések
-------------
* A beets DB `items.path` mezője a beets `directory`-hoz RELATÍV útvonal (a
  beets így tárolja az 1.5+ verziókban); az MPD `music_directory`-ja ugyanazt
  a gyökeret mutatja (a receptben bind-mount: ~/music). Így a DB-path közvetlen
  m3u-sorként használható. Ha mégis abszolút útvonalakat találunk, a BASE
  prefixet levágjuk róluk.
* Az MPD a `listplaylists` válaszában a listaneveket `.m3u` kiterjesztés
  NÉLKÜL adja vissza — az ellenőrzésnél ezt vesszük figyelembe.

Használat
---------
    python3 make-mpd-playlists.py                 # alapértelmezett útvonalakkal
    python3 make-mpd-playlists.py --dry-run        # csak kiírja, mit tenne
    python3 make-mpd-playlists.py --min-albums 2   # szűkebb szűrés
    python3 make-mpd-playlists.py --no-mpd         # csak listagenerálás, MPD nélkül

Kilépési kód: 0 ha minden rendben (a generált listák mind látszanak az MPD-ben),
2 ha az MPD-ellenőrzés hiányt talált. A részletek a README.md-ben.

Recept: audio-curator/references/mpd-playlists.md
"""

import argparse
import collections
import os
import re
import socket
import sqlite3
import sys
import time

# --- Alapértelmezett útvonalak (mind felülírható parancssori kapcsolóval) ---
DEFAULT_BASE = "/mnt/SAS5/Zene"                                       # beets `directory`
DEFAULT_DB = os.path.expanduser("~/.config/beets/library.db")         # beets DB
DEFAULT_PLDIR = os.path.expanduser("~/.local/share/mpd/playlists/")   # MPD playlist-könyvtár
DEFAULT_MUSIC = os.path.expanduser("~/music")                         # MPD music_directory
DEFAULT_MPD_CONF = os.path.expanduser("~/.config/mpd/mpd.conf")       # MPD config
DEFAULT_MPD_HOST, DEFAULT_MPD_PORT = "localhost", 6666                # MPD TCP-cím

# Az `update` parancs aszinkron; ennyi másodpercig várjuk meg a `status` kérdezésével.
UPDATE_TIMEOUT_S = 60


# --------------------------------------------------------------------------- #
# 1) Adatbázis
# --------------------------------------------------------------------------- #
def load_rows(db_path, base):
    """Visszaadja az item- és album-sorokat a beets DB-ből (csak olvasás).

    items : (album_id, albumartist, album, disc, track, path)
    albums: (id, albumartist, album)
    A `path` BLOB-ként jön (bytes); ha abszolút útvonal lenne, levágjuk róla a
    BASE prefixet, hogy a music_directory-hoz relatív maradjon.
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        items = [
            (aid, aartist, album, disc, track, _relative(path, base))
            for aid, aartist, album, disc, track, path in con.execute(
                "SELECT album_id, albumartist, album, disc, track, path FROM items"
            )
        ]
        albums = [tuple(r) for r in con.execute("SELECT id, albumartist, album FROM albums")]
    finally:
        con.close()
    return items, albums


def _relative(path, base):
    """BLOB/str path -> str, a `base` gyökeréhez relatívan (perjel nélkül kezdődik)."""
    rel = path.decode(errors="replace") if isinstance(path, (bytes, bytearray)) else str(path)
    if rel.startswith(base.rstrip("/") + "/"):
        rel = rel[len(base.rstrip("/")) + 1:]
    return rel


# --------------------------------------------------------------------------- #
# 2) Csoportosítás
# --------------------------------------------------------------------------- #
def group_by_artist(items):
    """Itemek csoportosítása albumartist szerint, casefold kulccsal.

    A csoport tartalmazza: az album-ID-k halmazát, a tag-írásmód-változatok
    gyakoriságát (a listanévhez a leggyakoribb kell) és a track-eket.
    """
    groups = collections.defaultdict(
        lambda: {"albums": set(), "variants": collections.Counter(), "tracks": []}
    )
    for aid, aartist, album, disc, track, path in items:
        g = groups[(aartist or "").casefold()]
        g["albums"].add(aid)
        g["variants"][aartist or ""] += 1
        g["tracks"].append((album, disc, track, path))
    return groups


def _num(x):
    """disc/track lehet int, számstring vagy None — rendezéshez egységesen int."""
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


def sanitize(name):
    """Előadónév -> fájlnév: szóköz `_`, minden nem-alfanumerikus karakter kiesik.

    `str.isalnum()` a magyar ékezetes betűket is megtartja (pl. „Harcsa Veronika"
    -> „Harcsa_Veronika").
    """
    return "".join("_" if ch == " " else ch for ch in name if ch == " " or ch.isalnum())


# --------------------------------------------------------------------------- #
# 3) Listagenerálás
# --------------------------------------------------------------------------- #
def write_playlists(groups, pldir, min_albums, dry_run=False):
    """3+ albumos előadóknak .m3u írása; visszaadja [(fájlnév, sorszám)].

    Sorrend: (album, disc, track); ugyanazt a path-t csak egyszer írjuk (dedup).
    """
    generated = []
    for key, g in sorted(groups.items()):
        if len(g["albums"]) < min_albums:
            continue
        name = g["variants"].most_common(1)[0][0]      # leggyakoribb tag-variáns
        fname = sanitize(name) + ".m3u"
        seen, lines = set(), []
        for album, disc, track, path in sorted(g["tracks"], key=lambda t: (t[0], _num(t[1]), _num(t[2]))):
            if path not in seen:
                seen.add(path)
                lines.append(path)
        if not dry_run:
            with open(os.path.join(pldir, fname), "w") as f:
                f.write("\n".join(lines) + "\n")
        generated.append((fname, len(lines)))
        print(f"generalt: {fname} ({len(lines)} sor, {len(g['albums'])} album){' [DRY-RUN]' if dry_run else ''}")
    return generated


# --------------------------------------------------------------------------- #
# 4) Régi playlistek validálása
# --------------------------------------------------------------------------- #
def validate_old_playlists(pldir, music, generated, dry_run=False):
    """Minden .m3u soronkénti ellenőrzése; a 0%-ban érvényes RÉGI listát törli.

    „Régi" = nem a mostani futásban generált (azokat nem bántjuk — épp mi
    írtuk őket). Visszaadja a törölt fájlok neveit.
    """
    print("--- regi playlistek validalasa:")
    generated_names = {f for f, _ in generated}
    deleted = []
    for f in sorted(os.listdir(pldir)):
        if not f.endswith(".m3u"):
            continue
        full = os.path.join(pldir, f)
        with open(full, encoding="utf-8", errors="replace") as fh:
            lines = [l.strip() for l in fh if l.strip()]
        ok = sum(1 for l in lines if os.path.isfile(os.path.join(music, l)))
        status = "GENERALT" if f in generated_names else "REGI"
        print(f"  {f}: {ok}/{len(lines)} ervenyes [{status}]")
        if lines and ok == 0 and status == "REGI":
            deleted.append(f)
            if not dry_run:
                os.remove(full)
                print("    -> torolve (0% ervenyes)")
            else:
                print("    -> torles torve [DRY-RUN]")
    return deleted


# --------------------------------------------------------------------------- #
# 5) MPD-frissítés socketen
# --------------------------------------------------------------------------- #
def read_mpd_password(conf_path):
    """Az mpd.conf érvényes `password "jelszó@engedély"` sorából a jelszó (`@` előtti rész).

    Kommentelt (#) sorokat kihagyunk — a configban példa-passwordsor is áll, és
    arra ne illesszünk. Nincs jelszó -> None (ekkor nem is próbálunk auth-olni).
    """
    try:
        with open(conf_path, encoding="utf-8", errors="replace") as fh:
            for l in fh:
                if l.lstrip().startswith("#"):
                    continue
                m = re.search(r'password\s+"([^"]+)"', l)
                if m:
                    return m.group(1).split("@", 1)[0]
    except OSError as e:
        print(f"MPD config nem olvashato ({e.__class__.__name__}): auth kihagyva")
    return None


def _recv_until_ok(sock, timeout=10):
    """Válasz olvasása a záró `OK` vagy `ACK` sorig (a válasz több chunkban jöhet)."""
    sock.settimeout(timeout)
    buf = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        if buf.startswith(b"OK MPD") and buf.endswith(b"\n"):   # üdvözlés (egyetlen sor)
            break
        tail = buf.rstrip()
        if tail.endswith(b"OK") or b"\nACK" in buf or buf.startswith(b"ACK"):
            break
    return buf.decode(errors="replace")


def mpd_refresh(conf_path, host, port, generated):
    """MPD: auth -> update (megvárva) -> listplaylists; True, ha minden generált lista látszik.

    A `listplaylists` a neveket `.m3u` nélkül adja, ezért `[f[:-4] for ...]`
    alakkal hasonlítunk — különben minden lista „hiányzónak" látszana.
    """
    pw = read_mpd_password(conf_path)
    with socket.create_connection((host, port), timeout=10) as s:
        print("MPD:", _recv_until_ok(s).strip())
        if pw:
            s.sendall(f"password {pw}\n".encode())
            print("MPD auth:", _recv_until_ok(s).strip())
        else:
            print("MPD auth: kihagyva (nincs password sor)")

        # `update` aszinkron: a `status`-ban `updating_db` szerepel, amíg fut.
        s.sendall(b"update\n")
        print("MPD update:", _recv_until_ok(s).strip())
        deadline = time.time() + UPDATE_TIMEOUT_S
        while time.time() < deadline:
            s.sendall(b"status\n")
            if "updating_db" not in _recv_until_ok(s):
                break
            time.sleep(1)

        s.sendall(b"listplaylists\n")
        resp = _recv_until_ok(s)
        pls = [l.split(": ", 1)[1] for l in resp.splitlines() if l.startswith("playlist: ")]
        s.sendall(b"close\n")
    print("--- MPD listplaylists:", pls)
    missing = [f for f, _ in generated if f[:-4] not in pls]
    print("GENERALT LISTAK MPD-BEN:", "MIND OK" if not missing else f"HINYZO: {missing}")
    return not missing


# --------------------------------------------------------------------------- #
# Parancssor + fő program
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Lejatszasi listak generalasa a beets DB-bol (3+ albumos eloadok) + MPD-frissites.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--base", default=DEFAULT_BASE, help="beets `directory` (a gyujtemeny gyokere)")
    p.add_argument("--db", default=DEFAULT_DB, help="beets adatbazis (SQLite)")
    p.add_argument("--pldir", default=DEFAULT_PLDIR, help="MPD playlist-konyvtar")
    p.add_argument("--music", default=DEFAULT_MUSIC, help="az MPD music_directory (a regi listak validalasahoz)")
    p.add_argument("--mpd-conf", default=DEFAULT_MPD_CONF, help="MPD config (a jelszo futasidoben olvasodik)")
    p.add_argument("--mpd-host", default=DEFAULT_MPD_HOST, help="MPD TCP host")
    p.add_argument("--mpd-port", type=int, default=DEFAULT_MPD_PORT, help="MPD TCP port")
    p.add_argument("--min-albums", type=int, default=3, help="legalabb ennyi albumos eloadok kerulnek listaba")
    p.add_argument("--no-mpd", action="store_true", help="MPD-frissites kihagyasa (csak listageneralas)")
    p.add_argument("--dry-run", action="store_true", help="semmi nem irhodik/torlodik, csak kiiras")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    for d, what in ((args.pldir, "playlist-konyvtar"), (args.music, "music_directory")):
        if not os.path.isdir(d):
            sys.exit(f"HIBA: a(z) {what} nem letezik: {d}")

    # 1) DB kiolvasasa
    items, albums = load_rows(args.db, args.base)
    print(f"DB: {len(albums)} album, {len(items)} item")

    # 2-3) csoportositas + generalas
    groups = group_by_artist(items)
    generated = write_playlists(groups, args.pldir, args.min_albums, dry_run=args.dry_run)
    print(f"generalt listak: {len(generated)}")

    # 4) regi listak validalasa
    deleted = validate_old_playlists(args.pldir, args.music, generated, dry_run=args.dry_run)
    print(f"torolt regi listak: {len(deleted)}")

    # 5) MPD-frissites + ellenorzes
    if args.no_mpd or args.dry_run:
        print("MPD-frissites kihagyva")
        return 0
    return 0 if mpd_refresh(args.mpd_conf, args.mpd_host, args.mpd_port, generated) else 2


if __name__ == "__main__":
    sys.exit(main())
