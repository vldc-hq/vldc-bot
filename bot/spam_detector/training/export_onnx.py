"""Export the text model to int8 ONNX and score every VLDC row with it."""
import json

import numpy as np
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer
from onnxruntime.quantization import quantize_dynamic, QuantType
import onnxruntime as ort
from tokenizers import Tokenizer

from paths import data_dir

ROOT = data_dir()
DATA = ROOT / 'combined'
SRC = DATA / 'text_model'
OUT = DATA / 'text_model_onnx'
OUT.mkdir(exist_ok=True)
for path in (SRC, DATA / 'text_train.jsonl', DATA / 'text_eval.jsonl'):
    if not path.exists():
        raise SystemExit(f'missing export input: {path}')

tok = AutoTokenizer.from_pretrained(SRC)
model = AutoModelForSequenceClassification.from_pretrained(SRC).eval()
dummy = tok(['тест'], return_tensors='pt', padding='max_length', truncation=True, max_length=192)
ids = dummy['input_ids']
mask = dummy['attention_mask']
path = OUT / 'model.fp32.onnx'
torch.onnx.export(model, (ids, mask), path, input_names=['input_ids', 'attention_mask'], output_names=['logits'],
                  dynamic_axes={'input_ids': {0: 'batch', 1: 'seq'}, 'attention_mask': {0: 'batch', 1: 'seq'},
                                'logits': {0: 'batch'}}, opset_version=17)
qpath = OUT / 'model.int8.onnx'
quantize_dynamic(str(path), str(qpath), weight_type=QuantType.QInt8)
sess = ort.InferenceSession(str(qpath), providers=['CPUExecutionProvider'])

# fp32 vs int8 parity on a few messages.
texts = ['привет как дела', 'срочно заработок 5000$ пиши в личку', 'куплю крипту дешево', 'обычное сообщение про rust']
enc = tok(texts, return_tensors='np', padding='max_length', truncation=True, max_length=192)
with torch.no_grad():
    ref = torch.sigmoid(model(input_ids=torch.tensor(enc['input_ids']),
                              attention_mask=torch.tensor(enc['attention_mask'])).logits.squeeze(-1)).numpy()
int8 = 1 / (1 + np.exp(-sess.run(['logits'], {'input_ids': enc['input_ids'],
                                               'attention_mask': enc['attention_mask']})[0].reshape(-1)))
maxdiff = float(np.abs(ref - int8).max())
print('sizes', path.stat().st_size, qpath.stat().st_size, 'maxdiff', maxdiff)

# Runtime tokenizer, not the transformers wrapper: this is what models.TextModel uses.
tk = Tokenizer.from_file(str(SRC / 'tokenizer.json'))
tk.enable_truncation(max_length=192)
tk.enable_padding(length=192, pad_id=tok.pad_token_id or 0, pad_token=tok.pad_token or '[PAD]')
for i, text in enumerate(texts):
    runtime_ids = tk.encode(text).ids
    print(i, list(runtime_ids) == list(enc['input_ids'][i]))


def score(texts):
    encodings = tk.encode_batch(texts)
    ids = np.asarray([e.ids for e in encodings], dtype=np.int64)
    mask = (ids != 0).astype(np.int64)
    logits = sess.run(['logits'], {'input_ids': ids, 'attention_mask': mask})[0].reshape(-1)
    return 1.0 / (1.0 + np.exp(-logits))


rows = []
for name in ('text_train.jsonl', 'text_eval.jsonl'):
    for line in (DATA / name).open():
        row = json.loads(line)
        if row.get('source') == 'vldc':
            rows.append(row)
scores = []
for start in range(0, len(rows), 256):
    scores.extend(score([r['text'] for r in rows[start:start + 256]]).tolist())
with (DATA / 'text_int8_scores.jsonl').open('w') as f:
    for row, value in zip(rows, scores):
        f.write(json.dumps(dict(id=row['id'], split=row['split'], label=row['label'],
                                source=row['source'], score=float(value)), ensure_ascii=False) + '\n')
(DATA / 'text_int8_parity.json').write_text(json.dumps(
    dict(rows=len(rows), max_abs_diff=maxdiff, examples=texts), indent=2) + '\n')
print('scored', len(rows), 'vldc rows ->', DATA / 'text_int8_scores.jsonl')
