"""Speak lines.json with Kokoro-82M (Apache-2.0), voice bm_fable. Runs in the Composio sandbox.

  python3 tts.py run   lines.json   # one process per line: the sandbox only has 1 GB of memory
  python3 tts.py chunk K            # print chunk K of the finished bundle
"""
import base64, hashlib, io, json, os, re, subprocess, sys, zipfile
OUT = "out"; SR = 24000; SIZE = 39000
EDGE = re.compile(r"^([\s.,!?…-]*)(.*?)([\s.,!?…]*)$", re.S)


def phon(k, text, names):
    out = ""
    for part in re.split(r"(\{.+?\})", text):
        if part.startswith("{"):
            n = part[1:-1]
            out += names.get(n) or k.tokenizer.phonemize(n, "en-gb").strip()
        else:
            a, core, b = EDGE.match(part).groups()
            if core:
                core = k.tokenizer.phonemize(core, "en-gb").strip()
            out += a + core + b
    return out.replace("ɐ ˈɛm", "ˈeɪ ˈɛm")


def one(path, lid, model):
    import numpy as np, soundfile as sf
    from kokoro_onnx import Kokoro
    d = json.load(open(path, encoding="utf-8")); l = [x for x in d["lines"] if x["id"] == lid][0]
    k = Kokoro(model, "voices-v1.0.bin")
    ps = [phon(k, s, d["names"]) for s in l["say"].split("|")]
    s, sr = k.create(" ".join(ps), voice="bm_fable", speed=l["speed"], is_phonemes=True, trim=True)
    w = 240; r = np.array([np.sqrt((s[i:i + w] ** 2).mean()) for i in range(0, len(s) - w, w)])
    on = np.where(r > r.max() * .03)[0]; s = s[max(0, on[0] * w - 240):(on[-1] + 1) * w + 720]
    offs = [0.0]; tot = sum(map(len, ps))
    for i in range(1, len(ps)):
        c = int(sum(map(len, ps[:i])) / tot * len(s) / w); lo = max(1, c - 25)
        seg = r[on[0]:][lo:c + 25]
        offs.append(round((lo + int(np.argmin(seg))) * w / SR + .03, 3) if len(seg) else round(c * w / SR, 3))
    sf.write(f"{OUT}/{lid}.wav", s, SR); json.dump(dict(dur=round(len(s) / SR, 4), offs=offs, ph=" ".join(ps)), open(f"{OUT}/{lid}.json", "w"))


def run(path):
    subprocess.run(["rm", "-rf", OUT]); os.makedirs(OUT)
    d = json.load(open(path, encoding="utf-8"))
    for l in d["lines"]:
        for model in ["kokoro-v1.0.onnx"] * 4 + ["kokoro-v1.0.fp16.onnx"] * 2 + ["kokoro-v1.0.int8.onnx"] * 3:
            if os.path.exists(model):
                p = subprocess.run([sys.executable, __file__, "one", path, l["id"], model], capture_output=True, text=True)
                if os.path.exists(f"{OUT}/{l['id']}.json"):
                    print("ok", l["id"], model, open(f"{OUT}/{l['id']}.json").read(), flush=True); break
        else:
            print("FAILED", l["id"], p.returncode, p.stderr[-300:], flush=True); sys.exit(1)
    subprocess.run([sys.executable, __file__, "pack", path], check=True)
    subprocess.run([sys.executable, __file__, "listen", path])
    print("DONE", flush=True)


def pack(path):
    import av, numpy as np, soundfile as sf
    d = json.load(open(path, encoding="utf-8")); idx = {}; out = []; pos = 0
    for l in d["lines"]:
        s, _ = sf.read(f"{OUT}/{l['id']}.wav", dtype="float32"); m = json.load(open(f"{OUT}/{l['id']}.json"))
        idx[l["id"]] = dict(pos=round(pos / SR, 5), dur=m["dur"], offs=m["offs"])
        g = np.zeros(int(SR * .3), "f4"); out += [s, g]; pos += len(s) + len(g)
    a = (np.concatenate(out).clip(-1, 1) * 32767).astype("int16")
    c = av.open(f"{OUT}/voice.ogg", "w"); st = c.add_stream("libopus", rate=SR); st.codec_context.bit_rate = 36000; st.codec_context.layout = "mono"
    for i in range(0, len(a), 960):
        f = av.AudioFrame.from_ndarray(np.ascontiguousarray(a[i:i + 960]).reshape(1, -1), format="s16", layout="mono"); f.sample_rate = SR; f.pts = i
        for p in st.encode(f): c.mux(p)
    for p in st.encode(None): c.mux(p)
    c.close()
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("index.json", json.dumps(dict(lines=idx, lines_sha=hashlib.sha256(open(path, "rb").read()).hexdigest()))); z.write(f"{OUT}/voice.ogg", "voice.ogg")
    raw = b.getvalue(); t = base64.b64encode(raw).decode(); sha = hashlib.sha256(raw).hexdigest()
    json.dump(dict(sha=sha, b64=t), open(f"{OUT}/bundle.json", "w"))
    print(f"BUNDLE sha256={sha} chunks={-(-len(t) // SIZE)}", flush=True)


def listen(path):
    """Read every line back with speech recognition, so mispronounced or missing words show up."""
    import numpy as np, soundfile as sf
    from faster_whisper import WhisperModel
    m = WhisperModel("base.en", compute_type="int8", cpu_threads=1)
    for l in json.load(open(path, encoding="utf-8"))["lines"]:
        s, _ = sf.read(f"{OUT}/{l['id']}.wav"); x = np.interp(np.arange(0, len(s), 1.5), np.arange(len(s)), s).astype("float32")
        print("HEARD", l["id"], "|", re.sub(r"[{}]", "", l["say"]).replace("|", " "), "=>", " ".join(q.text.strip() for q in m.transcribe(x, beam_size=3)[0]), flush=True)


c = sys.argv[1]
if c == "one": one(*sys.argv[2:5])
elif c == "run": run(sys.argv[2])
elif c == "pack": pack(sys.argv[2])
elif c == "listen": listen(sys.argv[2])
elif c == "chunk":
    j = json.load(open(f"{OUT}/bundle.json")); i = int(sys.argv[2]); print(f"V{j['sha'][:8]}_{i:02d}:{j['b64'][i * SIZE:(i + 1) * SIZE]}:END")
