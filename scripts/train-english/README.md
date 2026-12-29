# 复训派蒙英文发音前端

这里只生成英语发音词典和词典外单词的字母转音素网络（G2P）。合成时使用原版派蒙的发音网络和音色。复训不需要录音、中文 BERT 或 hoyoTTS 权重，也不会改动已导入的模型。

## 训练与导出

在单独的 Python 3.12 环境安装 CUDA 版 PyTorch、NumPy 和 [cmudict 1.1.3](https://pypi.org/project/cmudict/1.1.3/)。从仓库根目录运行：

```powershell
python scripts/train-english/train.py --work .cache/english-retrain
```

脚本离线校验词典版本和哈希，编译 124,082 个词条，从中筛出 124,033 个训练和验证样本。使用种子 23 打乱后留出 2,048 个验证样本，训练 26 轮。每轮的 `exact` 是验证集中整词音素序列完全匹配的比例，不代表实际播报音色或可懂度。

输出位于 `.cache/english-retrain/export/`：

- `g2p.npz`：与 [G2P](../../src-tauri/resources/tts-adapters/bert-vits2/english.py) 的 `state_dict` 同名的 FP16 数组，无键名前缀。
- `cmu.gz`：首行是音素表，后续每行是一条拼写与发音的映射。
- `CMUDICT-LICENSE`：原词典许可文本，需随词典一并保留。

要更新内置资源，将这三个文件一起复制到 `src-tauri/resources/tts-adapters/bert-vits2/`，运行 `python scripts/train-english/test_adapter.py` 检查适配器，并在重新构建后试听中英文混读。

旧版独立英语声学网络的训练与校准见 [v1.0.7 训练脚本及说明](https://github.com/WJZ-P/BiliMaku/tree/v1.0.7/scripts/train-english)。
