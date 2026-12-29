"""Compile CMUdict and train the G2P fallback offline. No speech model is needed."""
import argparse
import gzip
import hashlib
import random
import re
import shutil
import sys
from importlib.metadata import distribution
from pathlib import Path

import numpy as np
import torch
from torch import nn

ADAPTER = Path(__file__).resolve().parents[2] / "src-tauri/resources/tts-adapters/bert-vits2"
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
    if len(phones) != 70 or len(entries) != 124082:
        raise ValueError("Unexpected CMUdict symbol or word count")
    index = {phone: i for i, phone in enumerate(phones)}
    lex = {word: [index[p] for p in seq] for word, seq in entries.items()}
    with gzip.open(work / "cmu.gz", "wt", encoding="ascii") as out:
        print(*phones, file=out)
        for word, seq in lex.items():
            print(word, "".join(chr(p + 33) for p in seq), file=out)
    shutil.copyfile(folder / "LICENSE", work / "CMUDICT-LICENSE")
    return phones, lex


def train_g2p(phones, lex):
    sys.path.insert(0, str(ADAPTER))
    from english import G2P, ids

    torch.set_num_threads(4)
    torch.manual_seed(23)
    torch.set_float32_matmul_precision("high")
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
    return {key: value.cpu().half().numpy() for key, value in net.state_dict().items()}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work", required=True, type=Path, help="Write resources to WORK/export")
    args = cli.parse_args()
    if not torch.cuda.is_available():
        cli.error("G2P training requires CUDA-enabled PyTorch")
    out = args.work.resolve() / "export"
    out.mkdir(parents=True, exist_ok=True)
    phones, lex = compile_dictionary(out)
    weights = train_g2p(phones, lex)
    if not all(np.isfinite(value).all() for value in weights.values()):
        raise ValueError("Non-finite G2P weights")
    np.savez_compressed(out / "g2p.npz", **weights)
    print("Exported:", out)


if __name__ == "__main__":
    main()
