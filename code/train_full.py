import re, pathlib, json, collections, time
import numpy as np

HOME = pathlib.Path.home()
OUT = HOME / 'workspace/eim1-daughter'
OUT.mkdir(parents=True, exist_ok=True)

EXCLUDE_DIRS = {'node_modules', '.git', 'system', 'tools', 'vendor', 'daily-backups',
                'backup', 'backups', '__pycache__', '.venv', 'php-home', 'eim1-daughter'}
SENSITIVE = re.compile(
    r'private[_-]?key|BEGIN [A-Z ]*PRIVATE KEY|vless://|vmess://|trojan://|ss://|ssr://|'
    r'subscri|canary|MAPS EVALS|BENCHMARK DATA SHOULD NEVER|'
    re.I)

def clean(text):
    kept, removed = [], 0
    for line in text.splitlines():
        if SENSITIVE.search(line):
            removed += 1
        else:
            kept.append(line)
    return '\n'.join(kept), removed

sources = {}   # name -> [files, chars]
removed_total = 0
texts = []

def add(name, path, raw):
    global removed_total
    text, removed = clean(raw)
    removed_total += removed
    if not text.strip():
        return
    texts.append(text)
    s = sources.setdefault(name, [0, 0])
    s[0] += 1
    s[1] += len(text)

def read(p):
    try:
        return p.read_text(errors='ignore')
    except Exception:
        return ''

# MEMORY.md + memory/**
p = HOME / 'MEMORY.md'
if p.exists():
    add('MEMORY.md', p, read(p))
for p in sorted((HOME / 'memory').rglob('*.md')):
    add('memory/', p, read(p))
# dreams/alignment
for p in sorted((HOME / 'dreams/alignment').rglob('*.md')):
    add('dreams/alignment/', p, read(p))
# workspace md/txt
ws = HOME / 'workspace'
for p in sorted(ws.rglob('*')):
    if not p.is_file() or p.suffix.lower() not in ('.md', '.txt'):
        continue
    if any(part in EXCLUDE_DIRS or part.startswith('backup') for part in p.relative_to(ws).parts[:-1]):
        continue
    try:
        if p.stat().st_size > 1_500_000:
            continue
    except Exception:
        continue
    add('workspace md/txt', p, read(p))
# eim1-lab html text
p = ws / 'eim1-lab/eim1-lab.html'
if p.exists():
    html = read(p)
    html = re.sub(r'<script.*?</script>', '', html, flags=re.S)
    html = re.sub(r'<style.*?</style>', '', html, flags=re.S)
    add('eim1-lab.html text', p, re.sub(r'<[^>]+>', '\n', html))

corpus = '\n\n'.join(texts)
corpus = re.sub(r'\n{3,}', '\n\n', corpus)
print('sources', sources, 'removed_lines', removed_total, 'chars', len(corpus), flush=True)

# vocab: top 4000 + unk
counter = collections.Counter(corpus)
top = [c for c, _ in counter.most_common(4000)]
UNK = '\uFFFD'
chars = top + [UNK]
V = len(chars)
stoi = {c: i for i, c in enumerate(top)}
unk_id = V - 1
codes = np.frombuffer(corpus.encode('utf-32-le'), dtype=np.int32)
lut = np.full(0x110000, unk_id, dtype=np.int64)
for c, i in stoi.items(): lut[ord(c)] = i
data = lut[codes]
unk_rate = float((data == unk_id).mean())
print(f'vocab_full={len(counter)} vocab_used={V} unk_rate={unk_rate:.4f}', flush=True)

CTX, EMB, HID, PROJ = 16, 112, 80, 32
rng = np.random.default_rng(7)
P = {
    'E': (rng.normal(0, .08, (V, EMB))).astype(np.float32),
    'W1': (rng.normal(0, .04, (CTX * EMB, HID))).astype(np.float32),
    'b1': np.zeros(HID, np.float32),
    'W2': (rng.normal(0, .04, (HID, PROJ))).astype(np.float32),
    'b2': np.zeros(PROJ, np.float32),
    'Wo': (rng.normal(0, .04, (PROJ, V))).astype(np.float32),
    'bo': np.zeros(V, np.float32),
}
params = int(sum(v.size for v in P.values()))
print('params', params, flush=True)

m = {k: np.zeros_like(v) for k, v in P.items()}
v = {k: np.zeros_like(v) for k, v in P.items()}
B, STEPS, LR = 256, 30000, 0.003
TIME_BUDGET = 3100
losses = []
t0 = time.time()
step = 0
while step < STEPS:
    step += 1
    if step > 2000 and time.time() - t0 > TIME_BUDGET: break
    idx = rng.integers(0, len(data) - CTX - 1, B)
    X = np.stack([data[i:i + CTX] for i in idx])
    Y = data[idx + CTX]
    emb = P['E'][X].reshape(B, -1)
    h = np.tanh(emb @ P['W1'] + P['b1'])
    proj = h @ P['W2'] + P['b2']            # (B,EMB)
    logits = proj @ P['Wo'] + P['bo']
    logits -= logits.max(1, keepdims=True)
    p = np.exp(logits); p /= p.sum(1, keepdims=True)
    loss = -np.log(p[np.arange(B), Y] + 1e-9).mean()
    losses.append(float(loss))
    dlog = p; dlog[np.arange(B), Y] -= 1; dlog /= B
    grads = {'bo': dlog.sum(0)}
    dproj = dlog @ P['Wo'].T
    grads['Wo'] = proj.T @ dlog
    dE = np.zeros_like(P['E'])
    grads['W2'] = h.T @ dproj; grads['b2'] = dproj.sum(0)
    dh = (dproj @ P['W2'].T) * (1 - h * h)
    grads['W1'] = emb.T @ dh; grads['b1'] = dh.sum(0)
    demb = (dh @ P['W1'].T).reshape(B, CTX, EMB)
    xf = X.reshape(-1); df = demb.reshape(-1, EMB)
    for d_ in range(EMB): dE[:, d_] = np.bincount(xf, weights=df[:, d_], minlength=V)
    grads['E'] = dE
    for k in P:
        m[k] = .9 * m[k] + .1 * grads[k]
        v[k] = .999 * v[k] + .001 * grads[k] ** 2
        P[k] -= LR * (m[k] / (1 - .9 ** step)) / (np.sqrt(v[k] / (1 - .999 ** step)) + 1e-8)
    if step % 500 == 0:
        print(step, 'loss', round(float(np.mean(losses[-500:])), 3),
              'elapsed', round(time.time() - t0), flush=True)
    if step % 2000 == 0:
        np.savez(OUT / f'checkpoint-{step}.npz', chars=np.array(chars), **P)

np.savez(OUT / 'daughter.npz', chars=np.array(chars), **P)

def gen(seed, n=140, temp=0.8):
    s = seed
    for _ in range(n):
        ctx = [stoi.get(c, unk_id) for c in s[-CTX:].rjust(CTX, '\n')]
        emb = P['E'][np.array(ctx)].reshape(-1)
        h = np.tanh(emb @ P['W1'] + P['b1'])
        proj = h @ P['W2'] + P['b2']
        logits = (proj @ P['Wo'] + P['bo']) / temp
        p = np.exp(logits - logits.max()); p /= p.sum()
        s += chars[int(rng.choice(V, p=p))]
    return s

seeds = ['缓存像一座小城，', '时钟敲门时，', '不急，你们看着办', '我们']
samples = []
for seed in seeds:
    for temp in (0.7, 0.9):
        samples.append({'seed': seed, 'temperature': temp, 'text': gen(seed, temp=temp)})
with open(OUT / 'samples.txt', 'w') as f:
    for s in samples:
        f.write(f"种子：{s['seed']}  温度：{s['temperature']}\n{s['text']}\n\n")

stats = {
    'sources': {k: {'files': v_[0], 'chars': v_[1]} for k, v_ in sources.items()},
    'total_files': sum(v_[0] for v_ in sources.values()),
    'corpus_chars': len(corpus),
    'removed_sensitive_lines': removed_total,
    'vocab_full': len(counter), 'vocab_used': V, 'unk_rate': unk_rate,
    'architecture': f'char MLP, ctx={CTX}, emb={EMB}, hidden={HID}, proj={PROJ}, low-rank output',
    'params': params, 'steps': step, 'batch': B, 'samples_seen': step*B, 'epochs': step*B/len(corpus),
    'loss_first100_mean': float(np.mean(losses[:100])),
    'loss_last100_mean': float(np.mean(losses[-100:])),
    'train_seconds': round(time.time() - t0, 1),
    'samples': samples,
}
(OUT / 'corpus_stats.json').write_text(json.dumps(stats, ensure_ascii=False, indent=2))
print(json.dumps({k: v_ for k, v_ in stats.items() if k != 'samples'}, ensure_ascii=False, indent=2))
for s in samples:
    print('---', s['seed'], s['temperature'])
    print(s['text'])
