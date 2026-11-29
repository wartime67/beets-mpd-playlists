# beets → MPD lejátszási listák

Egyetlen Python-szkript, amely a **beets** adatbázisból automatikusan legyártja az
MPD lejátszási listáit azoknak az előadóknak, akiknek legalább 3 albumuk van,
karbantartja a régi listákat, és frissíti az MPD-t.

```
beets library.db ──► csoportosítás albumartist szerint ──► <Előadó>.m3u ──► MPD update + ellenőrzés
```

## Miért jó?

* A beets a lemezén lévő gyűjtemény egyetlen igazforrása — az új albumok beets-import
  után **egy futtatással** megjelennek a megfelelő előadói listában is.
* Kis-/nagybetű- és ékezetfüggetlen csoportosítás (*casefold*): a „System Of A Down" és
  „System of a Down" tag-variánsok ugyanarra az előadóra esnek, nem keletkezik két lista.
* A listanevek fájlnévbiztosak (szóköz → `_`, speciális karakterek kihullanak).
* A kézzel válogatott listákat **nem bántja** — csak azokat törli, amelyek egyetlen
  létező fájlra sem mutatnak már.
* Nincs benne jelszó: az MPD jelszó futásidőben olvasódik az `mpd.conf`-ból, és soha
  nem íródik ki.

## Követelmények

* Python 3.8+ (csak standard könyvtár: `sqlite3`, `socket`, `argparse` — nincs pip-függőség)
* beets adatbázis (`library.db`), amelynek `items.path` mezője a beets `directory`-hoz
  **relatív** útvonalat tárol (a beets 1.5+ alapviselkedése)
* MPD, amelynek a `music_directory`-ja ugyanazt a gyökeret mutatja, mint a beets
  `directory` (a recept ajánlása: `~/music` bind-mount a gyűjteménygyökérre), és a
  TCP-portja engedélyezve van (alap: `localhost:6666`)
* Ha a beets mégis abszolút útvonalakat tárol, a szkript levágja róluk a `--base`
  prefixet — így a lista mindig relatív marad.

## Telepítés

```bash
install -m 755 make-mpd-playlists.py ~/.local/bin/make-mpd-playlists.py
```

A szkript alapértelmezései a szerző gépére illenek; máshol használd a kapcsolókat
(`--help`):
`--base`, `--db`, `--pldir`, `--music`, `--mpd-conf`, `--mpd-host`, `--mpd-port`, `--min-albums`.

## Használat

```bash
make-mpd-playlists.py                # generálás + régi listák validálása + MPD-frissítés
make-mpd-playlists.py --dry-run      # csak kiírja, mit tenne (semmit nem ír/töröl)
make-mpd-playlists.py --no-mpd       # csak a listagenerálás, MPD nélkül
make-mpd-playlists.py --min-albums 2 # 2 albumos előadók is listába kerüljenek
```

Kilépési kód: **0** siker esetén; **2**, ha a generált listák közül bármelyik nem
látszik az MPD `listplaylists` kimenetében; egyéb hiba esetén a Python-szokásos
kód.

Példa a kimenetre:

```
DB: 82 album, 1194 item
generalt: Aurora.m3u (51 sor, 4 album)
generalt: Dmitri_Shostakovich.m3u (88 sor, 12 album)
generalt: System_of_a_Down.m3u (38 sor, 3 album)
...
generalt listak: 9
--- regi playlistek validalasa:
  Annah Daniel.m3u: 24/24 ervenyes [REGI]
  Aurora.m3u: 51/51 ervenyes [GENERALT]
  Guardians.m3u: 0/110 ervenyes [REGI]
    -> torolve (0% ervenyes)
torolt regi listak: 1
MPD: OK MPD 0.24.0
MPD auth: OK
MPD update: updating_db: 3
OK
--- MPD listplaylists: ['Various', 'Aurora', ..., 'System_of_a_Down', ...]
GENERALT LISTAK MPD-BEN: MIND OK
```

## Hogyan működik?

| Lépés | Mit csinál |
|---|---|
| **1. DB-olvasás** | A beets DB-t *csak olvasható* módon nyitja meg (`mode=ro`), és kiolvassa az `items` és `albums` táblát. |
| **2. Csoportosítás** | Minden itemet az `albumartist` **casefold**-ja alá tesz; a csoport gyűjti az album-ID-ket, a tag-írásváltozatok gyakoriságát és a track-eket. |
| **3. Generálás** | A legalább `--min-albums` albummal rendelkező előadóknak `.m3u` íródik: a listanev a **leggyakoribb tag-variáns**, megtisztítva; a sorok a DB-beli relatív pathok `(album, disc, track)` sorrendben, deduplikálva. |
| **4. Régi listák** | A playlist-könyvtár minden `.m3u`-ját soronként ellenőrzi a `--music` gyökérben. A **REGI** (nem most generált) listák közül a **0%-ban érvényest törli**, a részlegeset csak jelzi. A most generáltakat nem bántja. |
| **5. MPD** | TCP-socketen: üdvözlés → `password` (ha van a configban) → `update` → megvárja a `status`-ban az `updating_db` eltűnését → `listplaylists` → `close`. A generált listaneveket `.m3u` nélkül hasonlítja, mert az MPD így listázza őket. |

## Az mpd.conf jelszósora

A szkript a config **érvényes** `password "jelszó@engedély"` sorából szedi a jelszót —
**kommentelt (`#`) sorokat kihagy**, mert a gyári configban közvetlenül a valódi
jelszó előtt egy `#password …` példasor áll, és arra ne illesszünk. A kliens csak az
`@` előtti részt küldi. Ha nincs jelszó, az auth-lépés kimarad.

## Mire figyeljünk?

* A `.m3u`-k tartalma **relatív** útvonal — az MPD a `music_directory`-tól értelmezi,
  ezért a beets `directory`-nak és az MPD `music_directory`-nak ugyanazt a gyökeret
  kell mutatnia (bind-mount is jó).
* A törlési szabály szigorúan **0%-ra** vonatkozik és csak **régi** listákra: egy
  kézzel szerkesztett lista, amelyben még egy érvényes sor van, megmarad.
* Futtatás előtt érdemes `--dry-run`-nal megnézni, mit tenne.

## Kapcsolódó

* Recept és helyi munkafolyamat: `audio-curator` skill, `references/mpd-playlists.md`
* beets: <https://beets.io> · MPD: <https://www.musicpd.org>
