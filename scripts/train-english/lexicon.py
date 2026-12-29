"""Compile stressed ARPAbet pronunciations; train a CTC fallback for unknown words."""
import gzip
import hashlib
import random
import re
import shutil
from importlib.metadata import distribution

import torch
from torch import nn

DICT_HASH = "81917843c7f44ce2b094ac63873c2c7a4cf802040792c455ba3ca406891c3d22"


def compile_dictionary(work):
    package = distribution("cmudict")
    folder = package.locate_file("cmudict/data")
    raw = (folder / "cmudict.dict").read_bytes()
    if package.version != "1.1.3" or hashlib.sha256(raw).hexdigest() != DICT_HASH:
        raise ValueError("Expected the cmudict==1.1.3 dictionary")
    entries = {}
    for line in raw.decode("utf-8").splitlines():
        parts = line.partition("#")[0].split()
        if len(parts) > 1 and re.fullmatch("[a-z]+(?:'[a-z]+)?", parts[0]):
            entries[parts[0]] = parts[1:]
    phones = ["_"] + sorted({p for seq in entries.values() for p in seq})
    index = {phone: i for i, phone in enumerate(phones)}
    with gzip.open(work / "cmu.gz", "wt", encoding="ascii") as out:
        print(*phones, file=out)
        for word, seq in entries.items():
            print(word, "".join(chr(index[p] + 33) for p in seq), file=out)
    shutil.copyfile(folder / "LICENSE", work / "CMUDICT-LICENSE")


def read_lexicon(work):
    with gzip.open(work / "cmu.gz", "rt", encoding="ascii") as source:
        phones = source.readline().split()
        lex = {word: [ord(c) - 33 for c in code] for word, code in map(str.split, source)}
    if len(phones) != 70 or len(lex) != 124082:
        raise ValueError("Unexpected lexicon; rerun lexicon with cmudict==1.1.3")
    return phones, lex


def train_g2p(work):
    from english import G2P, ids

    torch.set_num_threads(4)
    torch.manual_seed(23)
    torch.set_float32_matmul_precision("high")
    compile_dictionary(work)
    phones, lex = read_lexicon(work)
    pairs = [(ids(w), p) for w, p in lex.items() if 1 < len(w) <= 20 and len(p) <= 2 * len(w)]
    random.Random(23).shuffle(pairs)
    words, targets = zip(*pairs)

    def pad(rows):
        width = max(map(len, rows))
        return torch.tensor([s + [0] * (width - len(s)) for s in rows], device="cuda")

    x, y = pad(words), pad(targets)
    lengths = torch.tensor([2 * len(w) for w in words])
    target_lengths = torch.tensor(list(map(len, targets)))
    net = G2P(len(phones)).cuda()
    opt = torch.optim.AdamW(net.parameters(), lr=.003, fused=True)
    dev, batch, epochs = 2048, 512, 26
    schedule = torch.optim.lr_scheduler.OneCycleLR(
        opt, .004, epochs=epochs, steps_per_epoch=(len(x) - dev + batch - 1) // batch, pct_start=.07
    )
    for epoch in range(epochs):
        net.train()
        for indices in (torch.randperm(len(x) - dev) + dev).split(batch):
            opt.zero_grad(set_to_none=True)
            b = indices.cuda()
            pred = net(x[b]).log_softmax(-1).transpose(0, 1)
            loss = nn.functional.ctc_loss(
                pred, y[b], lengths[indices], target_lengths[indices], zero_infinity=True
            )
            loss.backward()
            nn.utils.clip_grad_norm_(net.parameters(), 2)
            opt.step()
            schedule.step()
        net.eval()
        with torch.no_grad():
            guess = net(x[:dev]).argmax(-1).cpu()
            matches = 0
            for i in range(dev):
                seq = guess[i, :lengths[i]].unique_consecutive()
                matches += seq[seq != 0].tolist() == targets[i]
        print(f"g2p {epoch}: exact={matches / dev:.4f}", flush=True)
    torch.save({k: v.cpu().half() for k, v in net.state_dict().items()}, work / "g2p.pt")
