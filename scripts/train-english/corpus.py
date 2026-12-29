"""Extract complete WAV records from a verified prefix and encode them with frozen hoyoTTS."""
import bz2
import hashlib
import random
import re
import tarfile
import tempfile
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile
from scipy.signal import resample_poly

from lexicon import read_lexicon

BLOCK = 4 * 1024 * 1024
# Number of compressed 4 MiB blocks, SHA-256 of that prefix, usable utterances.
PREFIXES = {
    "first": (32, "0fc8197f52af58cec6e3f4a5594cf051f9c723e1c40edc0eeff4b8aa10487622", 537),
    "more": (92, "2e66459d90e631cda9e2349e07290aeb294d9c8e3e8aa42b1f2e812455ffbe9b", 1535),
}
SPACE, PAUSE, BOUNDARY = 70, 71, 72


def read_blocks(source, count):
    if source.is_dir():
        for i in range(count):
            yield (source / f"{i:03}.bzpart").read_bytes()
    else:
        with source.open("rb") as stream:
            for _ in range(count):
                yield stream.read(BLOCK)


def unpack(source, stage, folder):
    count, expected, _ = PREFIXES[stage]
    digest = hashlib.sha256()
    decoder = bz2.BZ2Decompressor()
    with tempfile.TemporaryFile(dir=folder) as raw:
        for block in read_blocks(source, count):
            if len(block) != BLOCK:
                raise ValueError("Incomplete LJSpeech prefix")
            digest.update(block)
            raw.write(decoder.decompress(block))
        if digest.hexdigest() != expected:
            raise ValueError("Wrong LJSpeech-1.1.tar.bz2 prefix hash")
        size = raw.tell()
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r:") as archive:
            for item in archive:
                # A prefix typically ends partway through the next recording.
                if item.offset_data + item.size > size:
                    break
                name = Path(item.name).name
                if item.isfile() and re.fullmatch(r"LJ[0-9-]+\.wav|metadata\.csv", name):
                    (folder / name).write_bytes(archive.extractfile(item).read())


def pairs(folder, lex):
    lines = (folder / "metadata.csv").read_text("utf-8").splitlines()
    text = {row[0]: row[-1].strip().lower() for row in (line.split("|") for line in lines)}
    for path in sorted(folder.glob("*.wav")):
        words = re.findall("[a-z]+(?:'[a-z]+)?|[,;:!?.]", text[path.stem])
        if any(w[0].isalpha() and w not in lex for w in words):
            continue
        phones = []
        for w in words:
            if w[0].isalpha():
                if phones and phones[-1] != PAUSE:
                    phones.append(SPACE)
                phones.extend(lex[w])
            elif phones and phones[-1] != PAUSE:
                phones.append(PAUSE)
        if phones and phones[-1] == PAUSE:
            phones.pop()
        length = path.stat().st_size // 2 // 256
        if 4 <= len(phones) and 2 * len(phones) + 5 <= length:
            yield path, length, [BOUNDARY, *phones, BOUNDARY]


def generator(model_dir):
    import models
    import utils
    from text.symbols import symbols

    cfg = utils.get_hparams_from_dir(str(model_dir))
    net = models.SynthesizerTrn(len(symbols), 1025, 32, n_speakers=cfg.data.n_speakers, **cfg.model)
    checkpoint = torch.load(
        model_dir / "G_78000.pth", map_location="cpu", weights_only=True, mmap=True
    )
    net.load_state_dict(checkpoint["model"], strict=True)
    return net.eval().requires_grad_(False).cuda()


def load_wave(path):
    sr, samples = wavfile.read(path)
    if sr != 22050 or samples.ndim != 1 or samples.dtype != np.int16:
        raise ValueError(f"Unexpected recording format: {path}")
    return torch.from_numpy(resample_poly(samples.astype(np.float32) / 32768, 2, 1))


@torch.no_grad()
def extract(work, source, model_dir, stage):
    torch.manual_seed(23)
    torch.set_num_threads(4)
    torch.set_float32_matmul_precision("high")
    torch.backends.cudnn.allow_tf32 = True
    _, lex = read_lexicon(work)
    data = []
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        unpack(source, stage, Path(tmp))
        rows = sorted(pairs(Path(tmp), lex), key=lambda row: row[1])
        if len(rows) != PREFIXES[stage][2]:
            raise ValueError(f"Unexpected number of usable recordings: {len(rows)}")
        print(f"{stage}: {len(rows)} recordings", flush=True)
        net = generator(model_dir)
        window = torch.hann_window(2048, device="cuda")
        for start in range(0, len(rows), 8):
            batch = rows[start:start + 8]
            waves = [load_wave(p) for p, _, _ in batch]
            frames = [len(w) // 512 for w in waves]
            audio = torch.nn.utils.rnn.pad_sequence(waves, batch_first=True).cuda()
            audio = torch.nn.functional.pad(audio[:, None], (768, 768), mode="reflect")[:, 0]
            spec = torch.stft(
                audio, 2048, 512, 2048, window=window, center=False, return_complex=True
            ).abs().clamp_min(1e-3)
            # Fixed source conditioning for the posterior, not the output speaker ID.
            speaker = net.emb_g.weight[150:151, :, None].expand(len(batch), -1, -1)
            z, _, _, mask = net.enc_q(spec, torch.tensor(frames, device="cuda"), g=speaker)
            prior = net.flow(z, mask, g=speaker).transpose(1, 2).contiguous().half().cpu()
            for (path, _, phones), length, latent in zip(batch, frames, prior):
                data.append((path.stem, phones, latent[:length].clone()))
    random.Random(23).shuffle(data)
    return data
