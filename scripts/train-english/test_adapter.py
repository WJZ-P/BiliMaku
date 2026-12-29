"""Offline regression tests. No imported voices, live account or GPU required."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ADAPTER = Path(__file__).resolve().parents[2] / "src-tauri/resources/tts-adapters/bert-vits2"
sys.path.insert(0, str(ADAPTER))

import numpy as np
import torch
from english import EnglishAdapter, MAX_PHONES, WORD
from infer import BertVits2Engine, language_runs


class EnglishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adapter = EnglishAdapter(ADAPTER, "cpu")

    def test_language_boundaries(self):
        self.assertEqual(list(language_runs("晚上好 hello ChatGPT 同学")), [
            ("ZH", "晚上好"), ("EN", "hello ChatGPT"), ("ZH", "同学"),
        ])
        self.assertEqual(list(language_runs("中文123")), [("ZH", "中文123")])
        self.assertEqual(list(language_runs("I’m OK")), [("EN", "I’m OK")])
        self.assertEqual(list(language_runs("观众ABC说：Hello")), [
            ("ZH", "观众"), ("EN", "ABC"), ("ZH", "说："), ("EN", "Hello"),
        ])

    def test_dictionary_initialisms_and_unknown_words(self):
        adapter = self.adapter
        self.assertEqual(next(adapter.chunks("hello world")),
                         [*adapter.lexicon["hello"], WORD, *adapter.lexicon["world"]])
        self.assertEqual(next(adapter.chunks("ChatGPT")), next(adapter.chunks("chat g p t")))
        self.assertEqual(next(adapter.chunks("AI")), [*adapter.letter_a, WORD, *adapter.lexicon["i"]])
        self.assertNotIn("bilimakutest", adapter.lexicon)
        chunks = list(adapter.chunks("bilimakutest 123 " * 50))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < len(chunk) <= MAX_PHONES for chunk in chunks))

    def test_approved_native_readings(self):
        for text, cues, weak in (
            ("Good morning", "古德猫宁", [1]),
            ("My name is Paimon", "麦内姆伊兹派蒙", [2, 4]),
            ("Nice to meet you", "奈斯兔米丘", [1]),
        ):
            self.assertEqual(list(self.adapter.pronunciations(text)), [(cues, weak)])

    def test_english_uses_the_chinese_encoder_and_omits_carrier_vowels(self):
        engine = BertVits2Engine.__new__(BertVits2Engine)
        engine.torch, engine.np, engine.device = torch, np, "cpu"
        engine.hps = SimpleNamespace(data=SimpleNamespace(
            spk2id={"派蒙": 129, "其他": 130}, sampling_rate=44100,
        ))
        engine.english = self.adapter
        engine.supports_english = True
        calls = []

        def prepare(cues):
            calls.append(("prepare", cues))
            length = len(cues) * 4 + 5
            return torch.zeros(1024, length), *(torch.zeros(length).long() for _ in range(3))

        def encode(phones, lengths, tones, languages, bert, g):
            self.assertEqual(g.item(), 129)
            x = torch.arange(phones.size(-1))[None, None].float()
            return x, x, torch.full_like(x, -100), torch.ones_like(x)

        def flow(latent, mask, g, reverse):
            self.assertTrue(reverse)
            self.assertEqual(g.item(), 129)
            self.assertTrue(torch.isfinite(latent).all())
            calls.append(("frames", latent.flatten().round().tolist()))
            return latent

        engine.prepare_text = prepare
        engine.generator = SimpleNamespace(
            emb_g=lambda sid: sid, flow=flow, dec=lambda x, g: x, enc_p=encode,
            dp=lambda x, *_args, **_kwargs: torch.ones_like(x),
            sdp=lambda x, *_args, **_kwargs: torch.ones_like(x),
            infer=lambda *_args, **_kwargs: (torch.ones(1, 1, 1),),
        )
        engine.synthesize_audio("Good morning", "派蒙", 1.1)
        self.assertEqual(calls[0], ("prepare", "古德猫宁"))
        # 7 is the onset of 德. Skip its trailing blank and final but keep 猫.
        self.assertEqual(set(calls[1][1]), set(range(21)) - {8, 9})
        calls.clear()
        engine.synthesize_audio("你好Hello world主播", "派蒙", 1)
        self.assertEqual([s for kind, s in calls if kind == "prepare"], ["你好", "哈喽沃尔德", "主播"])
        slow = engine.synthesize_audio("Hello world", "派蒙", 0.8)
        fast = engine.synthesize_audio("Hello world", "派蒙", 1.3)
        self.assertGreater(len(slow), len(fast))
        engine.synthesize_audio("原样Hello", "其他", 1)
        engine.supports_english = False
        engine.synthesize_audio("保持原样Hello", "派蒙", 1)
        self.assertEqual(calls[-2:], [("prepare", "原样Hello"), ("prepare", "保持原样Hello")])


if __name__ == "__main__":
    unittest.main()
