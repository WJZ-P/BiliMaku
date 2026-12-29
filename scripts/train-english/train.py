"""Train the English adapter offline, without modifying the original hoyoTTS files."""
import argparse
import gc
import os
import shutil
import sys
from pathlib import Path

ADAPTER = Path(__file__).resolve().parents[2] / "src-tauri/resources/tts-adapters/bert-vits2"
sys.path[:0] = [str(ADAPTER), str(ADAPTER / "upstream")]


def release_cuda():
    import torch

    torch.cuda.synchronize()
    gc.collect()
    torch.cuda.empty_cache()


def calibrate(out, weights, model, bert):
    """Match the English prior's mean to the Chinese voice without changing hoyoTTS."""
    import torch
    from english import EnglishAdapter
    from infer import BertVits2Engine

    os.environ["BILIMAKU_TTS_BERT_DIR"] = str(bert.resolve(strict=True))
    engine = BertVits2Engine(model)
    if not engine.supports_english:
        raise ValueError("Calibration requires the supported hoyoTTS checkpoint")
    engine.english = EnglishAdapter(out, engine.device)
    net = engine.generator
    speaker = net.emb_g.weight[129:130, :, None]

    @torch.inference_mode()
    def centroid(sentence, seed):
        torch.manual_seed(seed)
        wave = engine.synthesize_audio(sentence, "派蒙", 1.1)
        audio = torch.as_tensor(wave, device=engine.device)[None, None]
        padded = torch.nn.functional.pad(audio, (768, 768), mode="reflect")[:, 0]
        spec = torch.stft(
            padded, 2048, 512, 2048, window=torch.hann_window(2048, device=engine.device),
            center=False, return_complex=True,
        ).abs().clamp_min(1e-3)
        lengths = torch.tensor([spec.shape[-1]], device=engine.device)
        z, _, _, mask = net.enc_q(spec, lengths, g=speaker)
        return net.flow(z, mask, g=speaker)[0].mean(-1).cpu()

    zh = centroid("派蒙来啦，欢迎来到直播间！", 41)
    en = centroid("Hello everyone. Welcome to my live stream!", 42)
    # Retain some of the original English articulation; do not shift the variance.
    weights["p.out.bias"][:192] += (0.72 * (zh - en)).numpy()


def export(work, checkpoint, model, bert):
    import numpy as np
    import torch
    from english import G2P, Prior
    from lexicon import read_lexicon

    phones, _ = read_lexicon(work)
    weights = {}
    for prefix, filename, net in (("p.", checkpoint, Prior()), ("g.", "g2p.pt", G2P(len(phones)))):
        state = torch.load(work / filename, map_location="cpu", weights_only=True)
        net.load_state_dict(state, strict=True)
        for key, value in state.items():
            array = value.half().numpy()
            if not np.isfinite(array).all():
                raise ValueError(f"Non-finite tensor: {key}")
            weights[prefix + key] = array
    out = work / "export"
    out.mkdir(exist_ok=True)
    np.savez_compressed(out / "english.npz", **weights)
    for name in ("cmu.gz", "CMUDICT-LICENSE"):
        shutil.copyfile(work / name, out / name)
    calibrate(out, weights, model, bert)
    if not np.isfinite(weights["p.out.bias"]).all():
        raise ValueError("Non-finite calibration")
    np.savez_compressed(out / "english.npz", **weights)
    print("Exported:", out)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work", type=Path, required=True, help="Scratch directory outside the adapter")
    stages = cli.add_subparsers(dest="stage", required=True)
    stages.add_parser("lexicon", help="Compile CMUdict and train G2P")
    for stage in ("first", "more"):
        step = stages.add_parser(stage, help=f"Train the {stage} acoustic stage")
        step.add_argument("--model", type=Path, required=True, help="hoyoTTS model directory")
        step.add_argument("--lj", type=Path, required=True, help="LJSpeech tar.bz2 or .bzpart directory")
    step = stages.add_parser("export", help="Package a selected checkpoint")
    step.add_argument("checkpoint", help="Prior checkpoint filename in --work")
    step.add_argument("--model", type=Path, required=True)
    step.add_argument("--bert", type=Path, required=True)
    args = cli.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if args.stage == "export":
        export(work, args.checkpoint, args.model, args.bert)
        return
    import torch

    if not torch.cuda.is_available():
        cli.error("Training requires a CUDA-enabled PyTorch installation")
    if args.stage == "lexicon":
        from lexicon import train_g2p

        train_g2p(work)
        release_cuda()
    else:
        # upstream.utils resolves its model during import. Never fall back to a download.
        model = args.model.resolve(strict=True)
        os.environ["BILIMAKU_TTS_MODEL_DIR"] = str(model)
        if args.stage == "more" and not (work / "prior_first_30.pt").is_file():
            cli.error("Run first before more: prior_first_30.pt is required")
        from corpus import extract
        from acoustic import Corpus, train_aligner, train_prior

        data = extract(work, args.lj, model, args.stage)
        release_cuda()
        torch.set_num_threads(3)
        corpus = Corpus(data, work)
        del data
        weights = train_aligner(corpus)
        release_cuda()
        train_prior(corpus, weights, work, args.stage)
        del corpus
        release_cuda()


if __name__ == "__main__":
    main()
