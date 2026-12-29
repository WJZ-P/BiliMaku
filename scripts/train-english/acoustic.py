"""Learn a CTC aligner, then a duration and Gaussian prior model in hoyoTTS latent space."""
import re

import torch
from torch import nn
from torch.nn import functional as F
from english import Prior
from monotonic_align import maximum_path

from lexicon import read_lexicon

DEV, BATCH = 16, 24
REALIGN = (0, 3, 7, 13, 22, 37, 56, 78)


class Aligner(nn.Module):
    def __init__(self, classes):
        super().__init__()
        self.inp = nn.Sequential(
            nn.Conv1d(192, 192, 5, 2, 2), nn.BatchNorm1d(192), nn.SiLU(), nn.Dropout(.12),
            nn.Conv1d(192, 192, 3, 1, 1), nn.BatchNorm1d(192), nn.SiLU(), nn.Dropout(.12),
        )
        self.enc = nn.GRU(192, 128, 2, dropout=.2, batch_first=True, bidirectional=True)
        self.out = nn.Linear(256, classes)

    def forward(self, frames):
        hidden = self.inp(frames.transpose(1, 2)).transpose(1, 2)
        return self.out(self.enc(hidden)[0]).log_softmax(-1)


class Corpus:
    def __init__(self, data, work):
        phones, _ = read_lexicon(work)
        labels = [re.sub(r"\d", "", p) for p in phones + ["|", ",", "^"]]
        classes = list(dict.fromkeys(labels))
        self.classes = len(classes)
        # The aligner ignores stress. The prior retains it.
        units = [torch.tensor(ps) for _, ps, _ in data]
        frames = [z for _, _, z in data]
        self.phones = nn.utils.rnn.pad_sequence(units, batch_first=True).cuda()
        mapping = torch.tensor([classes.index(s) for s in labels], device="cuda")
        self.labels = mapping[self.phones]
        self.frames = nn.utils.rnn.pad_sequence(frames, batch_first=True).cuda().float()
        self.lengths = torch.tensor(list(map(len, units)))
        self.sizes = torch.tensor(list(map(len, frames)))

    def batches(self):
        for ids in (torch.randperm(len(self.sizes) - DEV) + DEV).split(BATCH):
            yield ids, True
        yield torch.arange(DEV), False


def optimizer(net, count, epochs, peak):
    opt = torch.optim.AdamW(net.parameters(), lr=.002, fused=True)
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        opt, peak, epochs=epochs, steps_per_epoch=(count - DEV + BATCH - 1) // BATCH, pct_start=.09
    )
    return opt, scheduler


def step(net, loss, opt, scheduler, clip):
    opt.zero_grad(set_to_none=True)
    loss.backward()
    nn.utils.clip_grad_norm_(net.parameters(), clip)
    opt.step()
    scheduler.step()


def train_aligner(data):
    torch.manual_seed(101)
    model = Aligner(data.classes).cuda()
    opt, scheduler = optimizer(model, len(data.frames), 40, .0025)
    for epoch in range(40):
        for ids, training in data.batches():
            model.train(training)
            with torch.set_grad_enabled(training):
                b = ids.cuda()
                pred = model(data.frames[b, :data.sizes[ids].max()])
                loss = F.ctc_loss(
                    pred.transpose(0, 1).contiguous(),
                    data.labels[b, :data.lengths[ids].max()].contiguous(),
                    (data.sizes[ids] + 1) // 2, data.lengths[ids], zero_infinity=True,
                )
                if training:
                    step(model, loss, opt, scheduler, 5)
        if epoch % 3 == 0:
            print(f"align {epoch}: dev CTC={loss.item():.4f}", flush=True)
    return {k: v.cpu() for k, v in model.state_dict().items()}


def interleave_blank(x):
    return torch.stack((x, torch.zeros_like(x)), 2).flatten(1)[:, :-1]


@torch.no_grad()
def alignment(net, teacher, batch, epoch, stage):
    labels, phones, lengths, frames, sizes = batch
    time = torch.arange(frames.size(1), device="cuda")[None, :, None]
    token = torch.arange(phones.size(1), device="cuda")[None, None, :]
    valid = (time < sizes[:, None, None]) & (token < lengths[:, None, None])
    pred = teacher(frames).repeat_interleave(2, dim=1)[:, :frames.size(1)]
    score = pred.gather(2, labels[:, None].expand(-1, frames.size(1), -1)).clamp_min(-14.)
    score -= (labels[:, None] == 0) * 3.
    score -= (time / sizes[:, None, None] - token / lengths[:, None, None]).square() * 100.
    if epoch > 0 or stage == "more":
        mean, log_std, _ = net(phones, lengths)
        inv = (-2 * log_std).exp()
        likelihood = (
            (-.5 * frames.square()) @ inv.transpose(1, 2)
            + frames @ (mean * inv).transpose(1, 2)
            - (.5 * mean.square() * inv + log_std).sum(-1)[:, None]
        )
        score = likelihood + score * (1.7 if epoch < 7 and stage == "first" else .55)
    return maximum_path(score, valid.float())


def train_prior(data, weights, work, stage):
    torch.manual_seed(101)
    net = Prior().cuda()
    teacher = Aligner(data.classes).cuda()
    teacher.load_state_dict(weights)
    teacher.eval().requires_grad_(False)
    if stage == "more":
        # cuDNN must retain GRU intermediates for gradients to simulated frames.
        # Keep batch norm frozen and disable GRU dropout.
        teacher.enc.dropout = 0.
        teacher.enc.train()
        net.load_state_dict(torch.load(work / "prior_first_30.pt", map_location="cpu", weights_only=True))
    epochs, peak = (96, .002) if stage == "first" else (65, .0019)
    opt, scheduler = optimizer(net, len(data.frames), epochs, peak)
    labels = interleave_blank(data.labels)
    phones = interleave_blank(data.phones)
    lengths = data.lengths * 2 - 1
    indices = torch.zeros(data.frames.shape[:2], dtype=torch.long, device="cuda")
    durations = torch.zeros(phones.shape, device="cuda")

    def batch(ids):
        b = ids.cuda()
        width, height = int(lengths[ids].max()), int(data.sizes[ids].max())
        return (labels[b, :width], phones[b, :width], lengths[ids].cuda(),
                data.frames[b, :height], data.sizes[ids].cuda())

    for epoch in range(epochs):
        if epoch in REALIGN:
            net.eval()
            for ids in data.sizes.argsort().split(10):
                path = alignment(net, teacher, batch(ids), epoch, stage)
                indices[ids.cuda(), :path.size(1)] = path.argmax(-1)
                durations[ids.cuda(), :path.size(2)] = path.sum(1)
        for ids, training in data.batches():
            net.train(training)
            with torch.set_grad_enabled(training):
                b = ids.cuda()
                _, x, n, y, size = batch(ids)
                mean, log_std, log_dur = net(x, n)
                gather = indices[b, :y.size(1), None].expand(-1, -1, y.size(2))
                mean, log_std = mean.gather(1, gather), log_std.gather(1, gather)
                valid = torch.arange(y.size(1), device="cuda")[None] < size[:, None]
                error = log_std + .5 * (y - mean).square() * (-2 * log_std).exp()
                nll = (error.mean(-1) * valid).sum() / size.sum()
                dur = durations[b, :x.size(1)]
                reg = ((dur.clamp_min(1).log() - log_dur).square() * (dur > 0)).sum() / n.sum()
                loss = nll + reg * .10
                if stage == "more" and epoch >= 13:
                    sim = (mean + .68 * torch.randn_like(mean) * log_std.exp()) * valid[:, :, None]
                    ctc = F.ctc_loss(
                        teacher(sim).transpose(0, 1).contiguous(), data.labels[b].contiguous(),
                        (data.sizes[ids] + 1) // 2, data.lengths[ids], zero_infinity=True,
                    )
                    loss = loss + .006 * ctc
                if training:
                    step(net, loss, opt, scheduler, 2)
        if epoch % 5 == 0 or epoch == epochs - 1:
            print(f"{stage} {epoch}: dev NLL={nll.item():.5f} dur={reg.item():.4f}", flush=True)
            state = {k: v.half().cpu() for k, v in net.state_dict().items()}
            torch.save(state, work / f"prior_{stage}_{epoch}.pt")
