"""English pronunciation and latent prior for the hoyoTTS G_78000 decoder."""
from __future__ import annotations

import gzip
import re
from pathlib import Path

import numpy as np
import torch
from torch import nn


# CMUdict phones 1..69, 0 = inter-phone blank, 71 = punctuation during training.
WORD = 70
EDGE = 72
MAX_PHONES = 128
DIGITS = "zero one two three four five six seven eight nine".split()
INITIALISMS = frozenset(
    "ai api cpu gpu gpt gg mvp npc obs pc pk qq rtx tts usb vip vr wc wcg "
    "www xp fps id ip lol ps rgb rpg diy bgm dj pv tv ui url".split()
)
ALIASES = {
    "chatgpt": "chat gpt",
    "openai": "open ai",
    "github": "git hub",
    "youtube": "you tube",
    "bilimaku": "bili maku",
    "bilibili": "bili bili",
}


def ids(word: str) -> list[int]:
    return [27 if c == "'" else ord(c) - 96 for c in word] + [28]


class G2P(nn.Module):
    """Letter-to-phoneme fallback for a word missing from CMUdict."""

    def __init__(self, nphones: int):
        super().__init__()
        self.emb = nn.Embedding(29, 64, padding_idx=0)
        self.rnn = nn.GRU(
            64, 96, num_layers=2, bidirectional=True, dropout=0.16, batch_first=True
        )
        self.out = nn.Linear(192, 2 * nphones)

    def forward(self, x):
        hidden, _ = self.rnn(self.emb(x))
        return self.out(hidden).view(len(x), x.shape[1] * 2, -1)


class Prior(nn.Module):
    """Predict Gaussian parameters and durations in the frozen model's flow space."""

    def __init__(self):
        super().__init__()
        self.inp = nn.Embedding(73, 192)
        self.layers = nn.ModuleList(
            nn.Sequential(nn.LayerNorm(192), nn.Linear(192, 192), nn.SiLU(), nn.Dropout(0.13))
            for _ in range(4)
        )
        self.conv = nn.ModuleList(nn.Conv1d(192, 192, 5, padding=2) for _ in self.layers)
        self.gru = nn.GRU(192, 96, 2, bidirectional=True, batch_first=True, dropout=0.13)
        self.norm = nn.LayerNorm(192)
        self.out = nn.Linear(192, 384)
        self.dur = nn.Sequential(nn.Linear(192, 96), nn.SiLU(), nn.Dropout(0.18), nn.Linear(96, 1))
        nn.init.zeros_(self.out.weight)
        nn.init.zeros_(self.out.bias)

    def forward(self, p, lengths):
        mask = (torch.arange(p.shape[1], device=p.device)[None, :] < lengths[:, None]).unsqueeze(-1)
        x = self.inp(p) * mask
        for layer, conv in zip(self.layers, self.conv):
            x = (x + conv((layer(x) * mask).transpose(1, 2)).transpose(1, 2)) * mask
        x = self.norm(self.gru(x)[0])
        mean, log_std = self.out(x).chunk(2, -1)
        return mean, log_std.clamp(-3, 1.2), self.dur(x.detach()).squeeze(-1)


class EnglishAdapter:
    def __init__(self, directory: Path, device: str):
        with gzip.open(directory / "cmu.gz", "rt", encoding="ascii") as stream:
            phones = stream.readline().split()
            self.lexicon = {}
            for line in stream:
                word, encoded = line.rstrip().split(" ")
                self.lexicon[word] = [ord(c) - 33 for c in encoded]

        for word, pronunciation in {
            "paimon": "P AY1 M AA0 N",
            "bili": "B IH1 L IY0",
            "maku": "M AA1 K UW0",
        }.items():
            self.lexicon[word] = [phones.index(p) for p in pronunciation.split()]
        self.letter_a = [phones.index("EY1")]
        self.device = device
        # Keep inference-only arrays pickle-free. Neither module contains speaker weights.
        with torch.random.fork_rng(devices=[]), np.load(directory / "english.npz", allow_pickle=False) as arrays:
            self.g2p = G2P(len(phones))
            self.prior = Prior()
            for prefix, module in (("g.", self.g2p), ("p.", self.prior)):
                module.load_state_dict({
                    name: torch.from_numpy(arrays[prefix + name]) for name in module.state_dict()
                })
                module.to(device).eval().requires_grad_(False)

    def _word(self, raw: str):
        word = raw.lower()
        if word in ALIASES:
            for part in ALIASES[word].split():
                yield from self._word(part)
        elif word.isdigit():
            for digit in word:
                yield self.lexicon[DIGITS[int(digit)]]
        elif word in INITIALISMS or (raw.isupper() and len(raw) <= 5 and word not in self.lexicon):
            for c in word.replace("'", ""):
                yield self.letter_a if c == "a" else self.lexicon[c]
        elif word in self.lexicon:
            yield self.lexicon[word]
        else:
            # The CTC encoder was trained on up to 20 letters plus an end marker.
            for start in range(0, len(word), 20):
                part = word[start:start + 20]
                x = torch.tensor([ids(part)], device=self.device)
                tokens = self.g2p(x)[0].argmax(-1).unique_consecutive().tolist()
                phones = [p for p in tokens if p]
                if phones:
                    yield phones
                else:
                    for c in part.replace("'", ""):
                        yield self.lexicon[c]

    def chunks(self, text: str):
        current = []
        for raw in re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?|[0-9]+", text.replace("’", "'")):
            for phones in self._word(raw):
                if current and len(current) + 1 + len(phones) > MAX_PHONES:
                    yield current
                    current = []
                if current:
                    current.append(WORD)
                current.extend(phones)
        if current:
            yield current

    def synthesize(self, text, generator, speaker, speed):
        # Reuse the selected voice embedding, inverse flow and decoder, not an external voice.
        conditioning = generator.emb_g(speaker).unsqueeze(-1)
        for phones in self.chunks(text):
            tokens = [EDGE]
            for phone in [*phones, EDGE]:
                tokens.extend((0, phone))
            x = torch.tensor([tokens], device=self.device)
            lengths = torch.tensor([len(tokens)], device=self.device)
            mean, log_std, duration = self.prior(x, lengths)
            counts = (duration[0].exp() * (1.15 / speed)).round().long().clamp(1, 32)
            frames = torch.repeat_interleave(torch.cat((mean[0], log_std[0]), 1), counts, dim=0)
            mu, sigma = frames.chunk(2, -1)
            z = (mu + torch.randn_like(mu) * sigma.exp() * 0.6).T.unsqueeze(0)
            latent = generator.flow(z, torch.ones_like(z[:, :1]), g=conditioning, reverse=True)
            yield generator.dec(latent, g=conditioning)[0, 0].float().cpu().numpy()
