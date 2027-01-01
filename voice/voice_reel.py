"""Voice-over for the OpenFPL reels. Run from the generator repo root (needs scripts.social_reel).

  script : derive the spoken lines and captions from the same data the reel is drawn from.
  build  : re-render the reel paced to the voice, with captions and a light synthesised beat.

Every spoken number and name comes from the parsed data; there is no free text to edit.
"""
import argparse, base64, glob, hashlib, io, json, math, re, subprocess, sys, wave, zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, str(Path.cwd()))
from PIL import Image, ImageDraw  # noqa: E402
from scripts.social_reel import render as R  # noqa: E402
from scripts.social_reel.data import (differentials_from_json, parse_squad, pool_rows, ownership_from_bootstrap,  # noqa: E402
                                      differentials, with_differentials, stacks, club_short)

HERE = Path(__file__).resolve().parent
ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
SR = 44100


def words(n):
    if n < 0:
        return "minus " + words(-n)
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + (" " + ONES[n % 10] if n % 10 else "")
    return words(n // 100) + " hundred" + (" and " + words(n % 100) if n % 100 else "")


def dec(x):
    a, b = f"{x:.1f}".split(".")
    return f"{words(int(a))} point {words(int(b))}"


def pts(n):
    return "point" if n == 1 else "points"


def said(name):
    """Spoken form of an FPL web name: drop a leading initial ('N.Jackson' -> 'Jackson')."""
    return re.sub(r"^(?:\w\.\s*)+", "", name)


def N(name):
    return "{" + said(name) + "}"


def club(name):
    return {"Man Utd": "Man United", "Nott'm Forest": "Forest", "Sheffield Utd": "Sheffield United"}.get(
        club_short(name), club_short(name))


def load(a):
    payload = json.loads(Path(a.data).read_text(encoding="utf-8"))
    squad = parse_squad(payload, deadline=a.deadline)
    boot = json.loads(Path(a.bootstrap).read_text(encoding="utf-8")) if a.bootstrap else {}
    if a.mode == "preview":
        if a.pool and boot:
            pool = pool_rows(json.loads(Path(a.pool).read_text(encoding="utf-8")), payload)
            picks = differentials(pool, squad, ownership_from_bootstrap(boot)) if pool else None
            if picks:
                squad = with_differentials(squad, picks)
        return squad, None
    from scripts.social_reel.recap import attach_differentials, build_recap, gameweek_info, points_from_live
    live = json.loads(Path(a.live).read_text(encoding="utf-8"))
    rc = build_recap(squad, points_from_live(live), gameweek_info(boot, squad.gameweek))
    if a.differentials:
        d = json.loads(Path(a.differentials).read_text(encoding="utf-8"))
        picks, source, captured = differentials_from_json(d)
        if picks and int(d.get("gameweek") or squad.gameweek) == squad.gameweek:
            rc = attach_differentials(rc, picks, points_from_live(live), source, captured)
    return squad, rc


SITE = ("open F P L, dot {Kassem}, dot dev", "*openfpl.kassem.dev*")

FOLLOW = ("Subscribe and follow,|for new predictions every Gameweek!", "*Subscribe & follow*|for new predictions every Gameweek!")


def preview_lines(sq):
    L, gw = [], sq.gameweek
    add = lambda scene, say, cap, speed=1.25: L.append(dict(scene=scene, say=say, cap=cap, speed=speed))
    dl = datetime.fromisoformat(sq.deadline.replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/London")) if sq.deadline else None
    special = {(12, 26): "Boxing Day", (1, 1): "New Year's Day"}.get((dl.month, dl.day)) if dl else None
    if special:
        add("hook", f"{special} football is here!", f"*{special}* football is here!")
    else:
        t = ("The AI has picked its team!", "Fantasy managers, listen up!", "Who's getting your armband?")[gw % 3]
        add("hook", t, t.replace("AI", "*AI*"))
    add("hook", f"Gameweek {words(gw)}... let's go!", f"*Gameweek {gw}...* let's go!", 1.22)
    c, v = sq.captain, sq.vice
    add("captain", f"Your captain? It's {N(c.name)}!", f"Your captain? It's *{c.name}!*", 1.2)
    add("captain", f"{dec(c.xp)} expected points!", f"*{c.xp:.1f}* expected points!", 1.28)
    add("full15", f"{N(v.name)} is your vice-captain!", f"*{v.name}* is your vice-captain!", 1.2)
    g = stacks(sq)
    if g:
        k = len(g[0][1])
        add("full15", f"{words(k)} {club(g[0][0])} players make the fifteen!", f"*{words(k).capitalize()} {club(g[0][0])}* players make the 15!", 1.28)
    if len(g) > 1:
        k = len(g[1][1])
        add("full15", f"And {club(g[1][0])}? They bring {words(k)} more!", f"And *{club(g[1][0])}?* They bring *{words(k)}* more!", 1.22)
    t = sq.top(5)
    if {t[0].name, t[1].name} == {c.name, v.name}:
        add("top5", f"{N(t[2].name)}, {N(t[3].name)} and {N(t[4].name)}|complete the top five!",
            f"*{t[2].name}, {t[3].name}* and *{t[4].name}*|complete the *top five!*", 1.26)
    else:
        add("top5", f"Top of the list?|{N(t[0].name)}, {N(t[1].name)} and {N(t[2].name)}!",
            f"Top of the list?|*{t[0].name}, {t[1].name}* and *{t[2].name}!*", 1.26)
    if sq.differentials:
        d = max(sq.differentials, key=lambda x: x.player.xp)
        lim = int(math.floor(round(d.owned, 1))) + 1  # strictly above the ownership shown on the card
        add("differentials", "Want a differential?", "Want a *differential?*", 1.22)
        add("differentials", f"Try {N(d.player.name)}!|Under {words(lim)} percent own him!",
            f"Try *{d.player.name}!*|Under *{lim}%* own him!", 1.24)
    add("cta", "Get the full squad at|" + SITE[0] + "!", "Get the full squad at|" + SITE[1], 1.26)
    if dl:
        h = dl.hour % 12 or 12
        mins = {0: "", 15: " fifteen", 30: " thirty", 45: " forty five"}.get(dl.minute, " " + words(dl.minute))
        ap = "A M" if dl.hour < 12 else "P M"
        add("cta", f"Deadline's {dl:%A}, {words(h)}{mins} {ap}!",
            f"Deadline's *{dl:%A}, {h}{'' if not dl.minute else f':{dl.minute:02d}'} {ap.replace(' ', '')}!*", 1.24)
    add("cta", "Who's your captain?|Tell us in the comments!", "Who's *your* captain?|Tell us in the *comments!*", 1.2)
    add("cta", *FOLLOW, 1.24)
    add("cta", "Good luck!", "*Good luck!*", 1.12)
    return L


def recap_lines(rc):
    L, sq = [], rc.squad
    add = lambda scene, say, cap, speed=1.24: L.append(dict(scene=scene, say=say, cap=cap, speed=speed))
    add("hook", f"Gameweek {words(sq.gameweek)} is done!", f"*Gameweek {sq.gameweek}* is done!", 1.22)
    add("hook", "So, how did the AI squad do?", "So, how did the *AI squad* do?", 1.24)
    add("score", f"{words(rc.total)} {pts(rc.total)}!", f"*{rc.total}* {pts(rc.total)}!", 1.15)
    if rc.info.average is not None:
        d = rc.total - rc.info.average
        if d == 0:
            add("score", "Level with the average!", "Level with the average!")
        else:
            w = "above" if d > 0 else "below"
            end = "!" if d > 0 else "."
            add("score", f"That's {words(abs(d))} {w} the average{end}", f"That's *{abs(d)} {w}* the average{end}")
    if not rc.info.data_checked:
        add("score", "Provisional, for now.", "*Provisional* for now", 1.2)
    a, c = rc.armband_player, sq.captain
    p = rc.pts(a)
    if a.name == c.name:
        add("armband", f"Captain {N(c.name)}?|{words(p)} {pts(p)}, doubled to {words(2 * p)}!",
            f"Captain *{c.name}?*|*{p}* {pts(p)}, doubled to *{2 * p}!*")
        vp = rc.pts(sq.vice)
        add("armband", f"Vice-captain {N(sq.vice.name)} got {words(vp)}.", f"Vice-captain *{sq.vice.name}* got *{vp}*")
    else:
        add("armband", f"{N(c.name)} didn't play.", f"*{c.name}* didn't play")
        add("armband", f"So {N(a.name)} took the armband!|{words(p)} {pts(p)}, doubled to {words(2 * p)}!",
            f"So *{a.name}* took the armband!|*{p}* {pts(p)}, doubled to *{2 * p}!*")
    b = rc.beat_count()
    add("full15", f"{words(b)} of the fifteen beat their forecast.", f"*{b} of the 15* beat their forecast")
    h = rc.hauls(3)
    add("hauls", f"Top haul? {N(h[0].name)}, with {words(rc.pts(h[0]))}!", f"Top haul? *{h[0].name}*, with *{rc.pts(h[0])}!*", 1.2)
    add("hauls", f"{N(h[1].name)} got {words(rc.pts(h[1]))},|and {N(h[2].name)} got {words(rc.pts(h[2]))}.",
        f"*{h[1].name}* got *{rc.pts(h[1])}*|and *{h[2].name}* got *{rc.pts(h[2])}*")
    if rc.diffs:
        d = rc.diff_best(1)[0]
        add("differentials", "And the differentials?", "And the *differentials?*", 1.22)
        add("differentials", f"{N(d.player.name)} did best,|with {words(d.points)} {pts(d.points)}!",
            f"*{d.player.name}* did best|with *{d.points}* {pts(d.points)}!")
    add("cta", f"The gameweek {words(rc.cta_gameweek)} squad is live!", f"The *GW{rc.cta_gameweek}* squad is live!", 1.24)
    add("cta", "See it at|" + SITE[0] + "!", "See it at|" + SITE[1], 1.26)
    add("cta", "How many points did you get?|Tell us in the comments!", "How many points did *you* get?|Tell us in the *comments!*", 1.2)
    add("cta", *FOLLOW, 1.24)
    return L


def cmd_script(a):
    sq, rc = load(a)
    L = recap_lines(rc) if rc else preview_lines(sq)
    for i, l in enumerate(L):
        l["id"] = f"{i:02d}_{l['scene']}"
        l["say"] = l["say"][0].upper() + l["say"][1:]
        assert l["say"].count("|") == l["cap"].count("|"), l
    book = json.loads((HERE / "names.json").read_text(encoding="utf-8"))
    used = sorted({m for l in L for m in re.findall(r"\{(.+?)\}", l["say"])})
    names = {n: book.get(n, "") for n in used}
    Path(a.lines).write_text(json.dumps({"mode": a.mode, "gameweek": sq.gameweek, "names": names, "lines": L},
                                        ensure_ascii=False), encoding="utf-8")
    for l in L:
        print(f"{l['id']}: {re.sub(r'[{}|]', lambda m: ' ' if m[0] == '|' else '', l['say'])}")
    missing = [n for n, p in names.items() if not p]
    if missing:
        print("no pronunciation on file (default used):", ", ".join(missing))


# ---- build ----
def cap_img(t):
    f = R.font("black", 50)
    parts = [(x, k % 2) for k, x in enumerate(t.split("*")) if x]
    w = sum(f.getlength(x) for x, _ in parts)
    im = Image.new("RGBA", (int(w + 72), 92), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, im.width - 1, 91], 28, fill=R.INK950 + (225,))
    x = 36
    for q, hi in parts:
        d.text((x, 46), q, font=f, fill=(R.LIME if hi else R.PAPER) + (255,), anchor="lm")
        x += f.getlength(q)
    s = min(1, 980 / im.width)
    return im.resize((int(im.width * s), int(92 * s)), Image.LANCZOS) if s < 1 else im


def lift(g):
    """Livelier intonation: slightly higher, with wider pitch swings. Falls back to the plain take."""
    try:
        import parselmouth
        from parselmouth.praat import call
        x = np.concatenate([np.zeros(2205), g.astype("f8"), np.zeros(2205)])
        m = call(parselmouth.Sound(x, SR), "To Manipulation", .01, 75, 380)
        t = call(m, "Extract pitch tier")
        md = float(np.median([call(t, "Get value at index", i + 1) for i in range(int(call(t, "Get number of points")))]))
        call(t, "Formula", f"max(75,min(360,{md * 2 ** (1.3 / 12)}*(self/{md})^1.35))")
        call([t, m], "Replace pitch tier")
        y = call(m, "Get resynthesis (overlap-add)").values[0][2205:2205 + len(g)]
        return np.pad(y, (0, len(g) - len(y))).astype("f4")
    except Exception as e:  # noqa: BLE001
        print("warning: pitch lift skipped:", e, file=sys.stderr)
        return g


def beat(cuts, end, total):
    rng = np.random.default_rng(7)
    n = int(total * SR)
    mu = np.zeros(n)
    tt = lambda d: np.arange(int(d * SR)) / SR
    hp = lambda x: np.diff(x, prepend=0)

    def add(x, t, g):
        i = int(t * SR)
        if 0 <= i < n:
            x = x[:n - i]
            mu[i:i + len(x)] += g * x
    t = tt(.28); kick = np.sin(2 * np.pi * (48 * t + (110 / 28) * (1 - np.exp(-28 * t)))) * np.exp(-t * 13)
    t = tt(.16); clap = hp(rng.normal(size=len(t))) * np.exp(-t * 30)
    t = tt(.05); hat = hp(hp(rng.normal(size=len(t)))) * np.exp(-t * 90)

    def bass(f):
        t = tt(.22)
        return np.tanh(1.6 * sum(np.sin(2 * np.pi * f * k * t) / k for k in (1, 2, 3))) * np.minimum(1, t * 200) * np.exp(-t * 5)

    def stab(fs, d=.35):
        t = tt(d)
        return sum(np.sin(2 * np.pi * f * t) + .4 * np.sin(4 * np.pi * f * t) + .2 * np.sin(6 * np.pi * f * t) for f in fs) \
            * np.exp(-t * 9) * np.minimum(1, t * 300) / len(fs)
    t = tt(1.1); boom = np.sin(2 * np.pi * (38 * t + 6 * (1 - np.exp(-10 * t)))) * np.exp(-t * 4) + .18 * hp(rng.normal(size=len(t))) * np.exp(-t * 6)
    t = tt(.45); whoosh = hp(rng.normal(size=len(t))) * (t / .45) ** 3
    roots = (55.0, 43.65, 65.41, 49.0)
    ch = ((220, 261.63, 329.63), (174.61, 220, 261.63), (261.63, 329.63, 392), (196, 246.94, 293.66))
    for b in range(int(end / .5)):
        t0, bar = b * .5, (b // 4) % 4
        add(kick, t0, .9); add(hat, t0 + .25, .16); add(hat, t0 + .125, .06); add(hat, t0 + .375, .06)
        if b % 2:
            add(clap, t0, .28)
        for o in (0, .25, .375):
            add(bass(roots[bar]), t0 + o, .26)
        if b % 4 in (0, 2):
            add(stab(ch[bar]), t0 + (0 if b % 4 == 0 else .25), .2)
    for x in cuts:
        add(boom, x, .7)
        if x:
            add(whoosh, x - .45, .3)
    add(boom, end, .9); add(stab(ch[0], .9), end, .35)
    k = int(.5 * SR)
    mu[-k:] *= np.linspace(1, 0, k)
    return mu * .8 / np.abs(mu).max()


def save(path, x):
    w = wave.open(str(path), "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes((x.clip(-1, 1) * 32767).astype("<i2").tobytes()); w.close()


def ff(*c):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, c)], check=True)


MIN = dict(hook=3.0, captain=3.5, armband=3.5, score=3.5, full15=5.0, top5=3.0, hauls=3.5, differentials=3.5, cta=5.0)


def cmd_build(a):
    spec = json.loads(Path(a.lines).read_text(encoding="utf-8"))
    parts = {}
    for f in glob.glob(str(Path(a.chunks) / "*")):
        for m in re.finditer(rf"V{a.sha[:8]}_(\d\d):([A-Za-z0-9+/=]+):END", Path(f).read_text(errors="ignore")):
            parts[m[1]] = m[2]
    raw = base64.b64decode("".join(parts[k] for k in sorted(parts)) or "")
    if hashlib.sha256(raw).hexdigest() != a.sha:
        sys.exit(f"error: voice bundle incomplete or damaged ({len(parts)} chunks found)")
    z = zipfile.ZipFile(io.BytesIO(raw))
    idx = json.loads(z.read("index.json"))
    if idx["lines_sha"] != hashlib.sha256(Path(a.lines).read_bytes()).hexdigest():
        sys.exit("error: this voice was made from a different script")
    out = Path(a.out); tmp = out / "voice_work"; tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "voice.ogg").write_bytes(z.read("voice.ogg"))
    pcm = np.frombuffer(subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp / "voice.ogg"), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                                       capture_output=True, check=True).stdout, "<f4")
    for e in idx["lines"].values():  # drop the quiet tail so the pauses are ours, not the model's
        g = pcm[int(e["pos"] * SR):int((e["pos"] + e["dur"]) * SR)]
        r = np.array([np.sqrt((g[i:i + 441] ** 2).mean()) for i in range(0, len(g) - 441, 441)])
        e["dur"] = min(e["dur"], (np.where(r > r.max() * .1)[0][-1] + 1) * .01 + .05)
    sq, rc = load(a)
    if rc:
        from scripts.social_reel.recap_render import RecapReel
        reel, stem = RecapReel(rc), f"openfpl_gw{sq.gameweek:02d}_recap"
    else:
        reel, stem = R.Reel(sq), f"openfpl_gw{sq.gameweek:02d}_preview"
    order = [s[0] for s in reel.scenes]
    unknown = {l["scene"] for l in spec["lines"]} - set(order)
    if unknown or spec["gameweek"] != sq.gameweek or spec["mode"] != a.mode:
        sys.exit(f"error: script does not match this reel {unknown}")
    # pace the scenes to the voice, cutting on the beat (0.5 s grid)
    cuts, at, t = [], {}, 0.0
    for name in order:
        cuts.append(t)
        x = t + (.15 if not t else .1)
        for l in [l for l in spec["lines"] if l["scene"] == name]:
            at[l["id"]] = x
            x += idx["lines"][l["id"]]["dur"] + .18
        hold = .1 if name == order[-1] else 0
        t = max(t + MIN.get(name, 3.5), math.ceil((x - .1 + hold) * 2) / 2)
    end, total = t, t + 1.0
    reel.scenes = [(n, f, cuts[i], cuts[i + 1] if i + 1 < len(cuts) else total) for i, (n, f, _, _) in enumerate(reel.scenes)]
    reel.duration = total
    voice = np.zeros(int(total * SR), "f4"); caps = []
    for l in spec["lines"]:
        e = idx["lines"][l["id"]]
        g = pcm[max(0, int((e["pos"] - .02) * SR)):int((e["pos"] + e["dur"] + .06) * SR)].copy()
        g = lift(g); n = int(.012 * SR)
        g[:n] *= np.linspace(0, 1, n); g[-3 * n:] *= np.linspace(1, 0, 3 * n)
        i = int((at[l["id"]] - (.02 if e["pos"] else 0)) * SR)
        voice[i:i + len(g)] += g[:len(voice) - i]
        for off, text in zip(e["offs"], l["cap"].split("|")):
            caps.append([at[l["id"]] + off, at[l["id"]] + e["dur"] + .35, text])
    for p, q in zip(caps, caps[1:]):
        p[1] = min(p[1], q[0])
    imgs = [cap_img(c[2]) for c in caps]

    def frame(T):
        im = reel.frame(T).convert("RGBA")
        for (s, e, _), c in zip(caps, imgs):
            if s - .04 <= T < e:
                p = R.cl((T - s + .04) / .14)
                R.paste(im, c, R.W / 2, 1622, p, scale=.9 + .1 * R.eo(p))
        return im.convert("RGB")
    mids = [(s + min(e, s + 2) * 1.0) / 2 for s, e, _ in caps]
    cols = 6; rows = math.ceil(len(mids) / cols)
    sheet = Image.new("RGB", (cols * 270, rows * 480))
    for i, T in enumerate(mids):
        sheet.paste(frame(max(caps[i][0] + .2, min(T, caps[i][1] - .02))).resize((270, 480)), (i % cols * 270, i // cols * 480))
    sheet.save(out / "voice_check.png")
    save(tmp / "v.wav", voice); save(tmp / "b.wav", beat(cuts, end, total))
    ff("-i", tmp / "v.wav", "-af", "highpass=f=80,equalizer=f=190:t=q:w=1:g=1.5,equalizer=f=3200:t=q:w=1:g=2,acompressor=threshold=-22dB:ratio=3.5:attack=5:release=90:makeup=3,aecho=0.9:0.9:17|29:0.05|0.03,loudnorm=I=-14:TP=-1.5:LRA=5,aresample=44100", tmp / "voice.wav")
    ff("-i", tmp / "voice.wav", "-i", tmp / "b.wav", "-filter_complex", f"[0:a]asplit[v][k];[1:a]highpass=f=35,volume={a.music}dB[m];[m][k]sidechaincompress=threshold=0.05:ratio=1.45:attack=8:release=180[d];[v][d]amix=inputs=2:normalize=0,volume=0.8dB,alimiter=limit=0.84:level=false,aformat=channel_layouts=stereo[o]", "-map", "[o]", "-ar", "44100", tmp / "mix.wav")
    final, work = out / f"{stem}_reel.mp4", tmp / "reel.mp4"
    p = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{R.W}x{R.H}", "-r", str(R.FPS), "-i", "-", "-i", str(tmp / "mix.wav"), "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-profile:v", "high", "-c:a", "aac", "-b:a", "192k", "-t", str(total), "-movflags", "+faststart", str(work)], stdin=subprocess.PIPE)
    for i in range(int(round(total * R.FPS))):
        p.stdin.write(frame(i / R.FPS).tobytes())
    p.stdin.close()
    if p.wait():
        sys.exit("error: ffmpeg failed")
    work.replace(final)  # only now does the voiced reel replace the silent one
    info = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(final), "-af", "ebur128=peak=true:framelog=quiet", "-vn", "-f", "null", "-"], capture_output=True, text=True).stderr
    lufs = re.findall(r"I:\s+(-?[\d.]+) LUFS", info)
    print(f"voiced reel: {final}\nlength {total:.1f} s · loudness {lufs[-1] if lufs else '?'} LUFS (expect about -14) · scenes {dict(zip(order, cuts))}\ncheck sheet: {out / 'voice_check.png'}")


ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
sub = ap.add_subparsers(dest="cmd", required=True)
for name, fn in (("script", cmd_script), ("build", cmd_build)):
    s = sub.add_parser(name); s.set_defaults(fn=fn)
    s.add_argument("--mode", choices=("preview", "recap"), required=True)
    s.add_argument("--data", required=True); s.add_argument("--lines", required=True)
    for o in ("deadline", "pool", "bootstrap", "live", "differentials"):
        s.add_argument("--" + o)
    if name == "build":
        s.add_argument("--chunks", required=True, help="folder holding the saved tool results")
        s.add_argument("--sha", required=True, help="bundle sha256 printed by tts.py")
        s.add_argument("--out", required=True)
        s.add_argument("--music", type=float, default=-18, help="level of the beat in dB (-2 was the original, lower is quieter)")
args = ap.parse_args()
args.fn(args)
