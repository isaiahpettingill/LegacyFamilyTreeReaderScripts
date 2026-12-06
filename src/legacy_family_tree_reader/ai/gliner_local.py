"""Local GLiNER small v2.1 span inference with the publisher-compatible ONNX export."""
import itertools
import os
import re
from .settings import WEIGHTS

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

MODEL = "onnx-community/gliner_small-v2.1@8142fb00740ccea973e64b1272949ff48653df5e"
WORD = re.compile(r"\w+(?:['’]\w+)*|[^\w\s]", re.UNICODE)
LABELS = ("person", "date", "place", "street address", "occupation", "employer", "religious organization",
          "family relationship", "household role", "military unit", "school", "historical document reference",
          "disease", "medical diagnosis", "medical procedure", "cause of death", "injury", "disability",
          "hospital", "medication", "genetic finding")
MEDICAL = set(LABELS[-9:])

def cpu_session():
    options = ort.SessionOptions()
    options.intra_op_num_threads = int(os.getenv("LEGACY_AI_NER_THREADS", "4"))
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(WEIGHTS / "model.onnx"), options, providers=["CPUExecutionProvider"])


class ArcInference:
    """Reuse one static GPU graph for the fixed-size chunks in the corpus."""
    def __init__(self):
        self.compiled = None
        self.cpu = None
        self.shapes = {"input_ids":(16,320), "attention_mask":(16,320), "words_mask":(16,320),
                       "text_lengths":(16,1), "span_idx":(16,148*12,2),"span_mask":(16,148*12)}

    def infer(self, inputs):
        batch, seq = inputs["input_ids"].shape
        words = inputs["span_idx"].shape[1] // 12
        if words != 148 or seq > 320 or batch != 16:
            if self.cpu is None:
                self.cpu = cpu_session()
            return self.cpu.run(["logits"], inputs)[0]
        if self.compiled is None:
            import openvino as ov

            core = ov.Core()
            model = core.read_model(WEIGHTS / "model-fp16.onnx")
            model.reshape(self.shapes)
            cache = WEIGHTS / "openvino-cache"
            cache.mkdir(mode=0o700, exist_ok=True)
            self.compiled = core.compile_model(model, "GPU",
                {"PERFORMANCE_HINT":"LATENCY","CACHE_DIR":str(cache)})
        padded = {}
        for name, arr in inputs.items():
            pad = np.zeros(self.shapes[name],dtype=arr.dtype)
            pad[tuple(slice(0,n) for n in arr.shape)] = arr
            padded[name] = pad
        return self.compiled(padded)[self.compiled.output("logits")]


class Gliner:
    def __init__(self, device="cpu"):
        self.device = device
        if device == "gpu":
            self.model = ArcInference()
        else:
            self.model = cpu_session()
        self.tokenizer = Tokenizer.from_file(str(WEIGHTS / "tokenizer.json"))
        self.prompt = list(itertools.chain.from_iterable(("<<ENT>>", label) for label in LABELS)) + ["<<SEP>>"]
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("[PAD]"))
        self.width = 12

    def extract(self, texts):
        words = [list(WORD.finditer(t)) for t in texts]
        prepared = self.tokenizer.encode_batch(
            [self.prompt + [w.group() for w in spans] for spans in words], is_pretokenized=True
        )
        words_mask = []
        for encoding in prepared:
            last = None
            mask = []
            for w in encoding.word_ids:
                mask.append(w - len(self.prompt) + 1 if w is not None and w >= len(self.prompt) and w != last else 0)
                last = w
            words_mask.append(mask)
        counts = np.array([len(ws) for ws in words], dtype=np.int64)
        max_words = int(max(counts))
        starts = np.repeat(np.arange(max_words, dtype=np.int64), self.width)
        ends = starts + np.tile(np.arange(self.width, dtype=np.int64), max_words)
        mask = ends[None, :] < counts[:, None]
        indices = np.broadcast_to(np.stack((starts, ends), axis=-1), (len(words), len(starts), 2)).copy()
        indices[~mask] = 0
        inputs = {
            "input_ids": np.array([e.ids for e in prepared], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in prepared], dtype=np.int64),
            "words_mask": np.array(words_mask, dtype=np.int64),
            "text_lengths": counts[:, None],
            "span_idx": indices,
            "span_mask": mask,
        }
        logits = (self.model.infer(inputs) if self.device == "gpu"
                  else self.model.run(["logits"], inputs)[0])
        output = []
        for i, tokens in enumerate(words):
            spans = []
            for start, width, label in np.argwhere(logits[i, :len(tokens)] >= -0.12):
                end = start + width
                if end >= len(tokens):
                    continue
                begin, finish = tokens[start].start(), tokens[end].end()
                name = LABELS[label]
                score = float(1 / (1 + np.exp(-logits[i, start, width, label])))
                if score >= (0.48 if name in MEDICAL else 0.56):
                    spans.append((begin, finish, name, score))
            kept = []
            for entity in sorted(spans, key=lambda e: -e[3]):
                if not any(entity[2] == earlier[2] and entity[0] < earlier[1] and entity[1] > earlier[0] for earlier in kept):
                    kept.append(entity)
            output.append(sorted(kept))
        return output
