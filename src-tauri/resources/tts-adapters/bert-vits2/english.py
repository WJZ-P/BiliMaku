"""Map English to pronunciation cues for the original Chinese hoyoTTS encoder."""
from __future__ import annotations

import gzip
import re
from pathlib import Path

import numpy as np
import torch
from torch import nn


# CMUdict IDs 1..69; zero is the CTC blank.
WORD = 70
MAX_PHONES = 72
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
        self.names = [phone.rstrip("012") for phone in phones]
        with torch.random.fork_rng(devices=[]), np.load(directory / "g2p.npz", allow_pickle=False) as arrays:
            self.g2p = G2P(len(phones))
            self.g2p.load_state_dict({name: torch.from_numpy(arrays[name]) for name in arrays})
            self.g2p.to(device).eval().requires_grad_(False)

    def _word(self, raw: str):
        word = raw.lower()
        if raw == "A":
            yield self.letter_a
        elif word in ALIASES:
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

    def pronunciations(self, text: str):
        """Yield short Mandarin encoder inputs and indices of consonant-only syllables."""
        for chunk in self.chunks(text):
            joined = " ".join("|" if p == WORD else self.names[p] for p in chunk)
            # Link /t/ + /juː/ across a word boundary, as in “meet you”.
            joined = joined.replace(" T | Y UW", " | CH UW")
            cues = "".join(_syllables(word.split()) for word in joined.split(" | "))
            weak = [m.start() - i - 1 for i, m in enumerate(re.finditer(r"\*", cues))]
            yield cues.replace("*", ""), weak


# ARPAbet -> Mandarin approximations. A star marks a carrier vowel that is
# removed after duration prediction, so e.g. /d/ does not add a full “de”.
VOWELS = {
    "AA": "a", "AH": "a", "AE": "ai", "AO": "ao", "AW": "ao", "AY": "ai",
    "EH": "ei", "EY": "ei", "IH": "i", "IY": "i", "OW": "ou", "UH": "u",
    "UW": "u", "OY": "oi", "ER": "er",
}
CONSONANTS = {
    "B": ("b", "布"), "CH": ("ch", "吃"), "D": ("d", "德"), "DH": ("d", "德"),
    "F": ("f", "夫"), "G": ("g", "格"), "HH": ("h", "赫"), "JH": ("j", "吉"),
    "K": ("k", "克"), "L": ("l", "尔"), "M": ("m", "姆"), "N": ("n", "恩"),
    "NG": ("n", "恩"), "P": ("p", "普"), "R": ("r", "儿"), "S": ("s", "斯"),
    "SH": ("sh", "什"), "T": ("t", "特"), "TH": ("s", "斯"), "V": ("w", "夫"),
    "W": ("w", "乌"), "Y": ("y", "伊"), "Z": ("z", "兹"), "ZH": ("zh", "日"),
}
INITIALS = "- b ch d f g h j k l m n p r s sh t w y z zh".split()
SYLLABLES = {
    final: dict(zip(INITIALS, row, strict=True))
    for final, row in {
        "a":   "啊巴查达发嘎哈加卡拉马那帕拉撒沙塔哇呀扎扎",
        "ai":  "艾拜柴呆菲盖海杰凯莱麦奈拍瑞赛晒泰外耶宰斋",
        "ao":  "奥鲍超道佛高好焦考老猫闹泡绕扫少套沃摇早招",
        "ei":  "诶贝彻德菲给嘿杰克雷眉内佩瑞塞谁特维耶贼这",
        "ou":  "欧博抽斗否狗吼就口喽某诺剖柔搜手头沃优走周",
        "i":   "伊比奇迪菲吉希吉奇里米尼皮瑞西希提维伊兹之",
        "u":   "乌布初嘟夫古呼居库路木努普如苏书兔乌优租主",
        "an":  "安班蝉丹凡甘汉简坎兰曼南潘染三山探万燕赞占",
        "ang": "昂邦昌当方刚杭江康朗芒囊胖让桑商汤王阳藏张",
        "en":  "恩本陈登分跟亨金肯棱门嫩盆人森深腾温音怎真",
        "ing": "英冰清丁芬京星静轻灵明宁平铃星星听温英精景",
        "in":  "因宾亲丁芬金欣金琴林敏您拼人欣心汀温因金真",
        "ong": "翁崩冲东风工洪炯空龙蒙农朋荣松松通翁勇总中",
    }.items()
}

# Frequent pronunciations where Mandarin syllable boundaries differ from English.
PRONUNCIATIONS = {
    "P AY M AA N": "派蒙", "HH AH L OW": "哈喽", "HH EH L OW": "哈喽",
    "G UH D": "古德*", "M AO R N IH NG": "猫宁", "N AY S": "奈斯*",
    "M AY": "麦", "N EY M": "内姆*", "IH Z": "伊兹*", "CH UW": "丘",
    "EH V R IY W AH N": "艾弗*瑞万", "W ER L D": "沃尔*德*",
    "W EH L K AH M": "维尔*卡姆*", "L AY V": "莱夫*", "S T R IY M": "斯*追姆*",
    "TH AE NG K": "三克*", "TH AE NG K S": "三克*斯*", "F AO R": "佛",
    "M AH CH": "马吃*", "K AE N": "看", "V EH R IY": "维瑞", "Y AO R": "哟尔*",
    "G UH D B AY": "古德*拜", "AE N D": "安德*", "S IY": "西", "S UW P ER": "苏珀",
    "T AH D EY": "图得", "AA R": "阿", "N UW": "牛", "Y IH R": "耶儿*",
    "CH AE T": "拆特*", "AE M": "艾姆*", "W AH N": "万", "L AH V": "拉夫*",
    "IH NG G L IH SH": "英格*力什*", "HH AE P IY": "哈皮", "Y EH S": "耶斯*",
    "D AH B AH L Y UW": "达布*溜", "EH K S": "艾克*斯*", "EY CH": "诶吃*",
}


def _syllables(word: list[str]) -> str:
    pronunciation = PRONUNCIATIONS.get(" ".join(word))
    if pronunciation:
        return pronunciation
    result = []
    i = 0
    while i < len(word):
        initial = "-"
        if word[i] in CONSONANTS:
            initial, carrier = CONSONANTS[word[i]]
            i += 1
            if i == len(word) or word[i] not in VOWELS:
                result.append(carrier + "*")
                continue
        final = VOWELS[word[i]]
        i += 1
        if (i < len(word) and word[i] in ("N", "NG")
                and (i + 1 == len(word) or word[i + 1] not in VOWELS)):
            nasal = word[i]
            i += 1
            if final in ("u", "ou"):
                final = "ong"
            elif final == "i":
                final = "i" + nasal.lower()
            elif final == "ei":
                final = "en"
            else:
                final = "a" + nasal.lower()
        if final == "er":
            result.append(("" if initial == "-" else SYLLABLES["ei"][initial]) + "尔")
        elif final == "oi":
            result.append(SYLLABLES["ou"][initial] + "伊")
        else:
            result.append(SYLLABLES[final][initial])
    return "".join(result)
