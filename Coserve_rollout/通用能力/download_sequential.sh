#!/usr/bin/env bash
# 用法：bash download_sequential.sh
# 可通过 PYTHON=/path/to/python3 指定 Python 解释器。
# 命令按书写顺序执行，上一条成功结束后才启动下一条；失败时停止。
# --count 表示本批新增条数；省略时沿已有断点下载到源文件末尾。
# 可直接修改、删除或追加下面的命令，调整下载数量和执行顺序。
set -euo pipefail

# 相对路径以本脚本目录为准，可从任意工作目录启动。
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PYTHON_BIN=${PYTHON:-python3}
cd -- "$SCRIPT_DIR"

trap 'printf "下载失败（脚本第 %s 行），后续任务已停止。\n" "$LINENO" >&2' ERR

# 1. 指令遵守：Chat v2；config.json 已固定为可访问的 HYUKI5 镜像版本。
echo '[1/20] chat_v2 / reasoning_off.jsonl（HYUKI5 镜像）'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset chat_v2 \
  --file data/reasoning_off.jsonl \
  --count 100000

echo '[2/20] chat_v2 / reasoning_on.jsonl（HYUKI5 镜像）'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset chat_v2 \
  --file data/reasoning_on.jsonl \
  --count 100000

# 2. 指令遵守：Chat v3
echo '[3/20] chat_v3 / chat.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset chat_v3 \
  --file data/chat.jsonl \
  --count 100000

echo '[4/20] chat_v3 / instruction_following.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset chat_v3 \
  --file data/instruction_following.jsonl \
  --count 100000

# 3. 长文本理解
echo '[5/20] long_transduction / train.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset long_transduction \
  --file data/train.jsonl \
  --count 10000

echo '[6/20] long_translation / train.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset long_translation \
  --file data/train.jsonl \
  --count 4335

# 4. 通用推理：Math v4 的 12 个分片
echo '[7/20] math_v4 / train-00000-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00000-of-00012.parquet \
  --count 10000

echo '[8/20] math_v4 / train-00001-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00001-of-00012.parquet \
  --count 10000

echo '[9/20] math_v4 / train-00002-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00002-of-00012.parquet \
  --count 10000

echo '[10/20] math_v4 / train-00003-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00003-of-00012.parquet \
  --count 10000

echo '[11/20] math_v4 / train-00004-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00004-of-00012.parquet \
  --count 10000

echo '[12/20] math_v4 / train-00005-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00005-of-00012.parquet \
  --count 10000

echo '[13/20] math_v4 / train-00006-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00006-of-00012.parquet

echo '[14/20] math_v4 / train-00007-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00007-of-00012.parquet \
  --count 10000

echo '[15/20] math_v4 / train-00008-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00008-of-00012.parquet \
  --count 10000

echo '[16/20] math_v4 / train-00009-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00009-of-00012.parquet \
  --count 10000

echo '[17/20] math_v4 / train-00010-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00010-of-00012.parquet \
  --count 10000

echo '[18/20] math_v4 / train-00011-of-00012.parquet'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset math_v4 \
  --file data/train-00011-of-00012.parquet \
  --count 10000

# 5. 通用推理：Multilingual 中文文件

echo '[19/20] multilingual_zh / super-v3_math_zh_translated_final.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset multilingual_zh \
  --file data/super-v3_math_zh_translated_final.jsonl \
  --count 70000

echo '[20/20] multilingual_zh / super-v3_stem_zh_translated_postedit_final.jsonl'
"$PYTHON_BIN" -X utf8 "$SCRIPT_DIR/download.py" \
  --dataset multilingual_zh \
  --file data/super-v3_stem_zh_translated_postedit_final.jsonl \
  --count 200000

echo '全部下载命令已按顺序执行完成。'
