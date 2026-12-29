# 复训 hoyoTTS 英语适配器

训练两个小模型：CMUdict 词典外单词的字母转音素网络（G2P），以及从英语音素预测时长与声学隐变量分布的网络（Prior）。两者直接复用 [english.py](../../src-tauri/resources/tts-adapters/bert-vits2/english.py) 的模型定义。原有 hoyoTTS 的编码器、流、解码器和说话人嵌入均不更新；这不是用派蒙英文录音微调声线。

## 输入

- 使用单独的 Python 3.12 CUDA 环境，安装 [适配器依赖](../../src-tauri/resources/tts-adapters/bert-vits2/requirements.txt)、CUDA 版 PyTorch 和 `cmudict==1.1.3`。本次环境为 PyTorch 2.11.0+cu128、NumPy 2.5.5、SciPy 1.18.1、Numba 0.68.1。脚本本身不联网。
- 本地 hoyoTTS 目录需有 `config.json`、`G_78000.pth`。训练不加载中文 BERT，导出时用本地 Chinese BERT 合成中文校准样本。
- 使用 [LJ Speech 1.1](https://keithito.com/LJ-Speech-Dataset/) 的[官网压缩包](https://data.keithito.com/data/speech/LJSpeech-1.1.tar.bz2)，完整文件或原始前 368 MiB 均可。也可指定保存连续 4 MiB 分片 `000.bzpart` 至 `091.bzpart` 的目录。不要解压重打包：使用的是压缩字节前缀，脚本会校验哈希。

## 运行

以下 PowerShell 命令从仓库根目录运行。将 `$model` 和 `$lj` 改成本地输入路径。工作目录应独立于模型和适配器，默认示例位于已忽略的 `.cache` 下。

```powershell
$work = ".cache/english-retrain"
$model = "path/to/hoyoTTS"
$bert = "path/to/chinese-roberta-wwm-ext-large"
$lj = "path/to/LJSpeech-1.1.tar.bz2"
$trainer = "scripts/train-english/train.py"
python $trainer --work $work lexicon
python $trainer --work $work first --model $model --lj $lj
python $trainer --work $work more  --model $model --lj $lj
python $trainer --work $work export prior_more_64.pt --model $model --bert $bert
```

1. **lexicon**：编译 124,082 个词条，筛出 124,033 条训练/验证数据，打乱后留出 2,048 条验证。以种子 23 训练 G2P 26 轮。
2. **first**：取前 32 个 4 MiB 分片，过滤词典外词及过短样本，保留 537 条。将 22.05 kHz 语音重采样至 44.1 kHz，用固定源说话人条件 150 提取隐变量；输出时仍用所选的说话人。先训练 CTC 对齐器 40 轮，再以单调路径训练 Prior 96 轮。
3. **more**：从头处理前 92 个分片（包含第一阶段），共 1,535 条，不追加重复样本。重新训练对齐器 40 轮；Prior 从第一阶段试听选出的 `prior_first_30.pt` 热启动，再训练 65 轮。从索引 13 起加入冻结对齐器的 CTC 损失。
4. 两个声学阶段分别用种子 23 提取和打乱样本，各留出前 16 条验证；对齐器和 Prior 各自重设种子 101。每 5 轮及末轮保存半精度检查点，轮次从 0 开始。两阶段验证集并非互相独立的外部测试集。CUDA 环境差异可能影响结果，建议试听后选择检查点。

本次试听后选择 `prior_more_64.pt`。导出时对同一个派蒙解码器生成的中英文问候语重新编码，取两者在流空间中均值差的 72% 校正英语输出层偏置，以减小中英文切换时的音高落差。不保存校准录音。`export` 在 `$work/export` 写出：

- `english.npz`：FP16 的 Prior 参数 1,329,025 个（`p.`）和 G2P 参数 289,228 个（`g.`）。
- `cmu.gz` 与 `CMUDICT-LICENSE`：由 [CMUdict 1.1.3](https://pypi.org/project/cmudict/1.1.3/) 生成的压缩词典及原始词典许可文本，随包一起保留。

验证后仅将这三个文件复制到 `src-tauri/resources/tts-adapters/bert-vits2/` 并重新构建应用。不要提交原始录音、压缩包、训练检查点或 hoyoTTS 权重。
