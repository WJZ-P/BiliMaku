# bilimaku Bert-VITS2 adapter

This directory belongs to bilimaku rather than to any imported model package.
`upstream/` contains the Bert-VITS2-compatible inference implementation and
`infer.py` is the stable bilimaku command entrypoint.

Inference additionally needs a Python environment containing
`requirements.txt` and a local `chinese-roberta-wwm-ext-large` BERT
directory. Importing a model does not mutate the selected directory: the Rust
adapter detects its native `config.json`, generator checkpoint, and speaker map.

The 派蒙 voice in the supported hoyoTTS G_78000 snapshot can also read
English. `english.py` uses a compact pronunciation lexicon (`cmu.gz`, see
`CMUDICT-LICENSE`) and two locally trained networks in `english.npz`.
These predict phonemes, durations and acoustic features; the imported
generator supplies the voice. Training instructions: `scripts/train-english/`.
