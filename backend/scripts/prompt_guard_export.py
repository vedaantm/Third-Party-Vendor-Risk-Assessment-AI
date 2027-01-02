"""
Convert Llama Prompt Guard 2 to ONNX (run by scripts/prompt_guard.py).

Runs in a throwaway environment with PyTorch and transformers, never the
app's. Writes model.onnx, its weights in model.onnx.data, and reference.json:
PyTorch's score of each parity text, windowed the way the app windows it
(512 tokens, 64 shared), so the app's ONNX run can be checked against it.

The weights go in a file of their own so onnxruntime maps them from disk
instead of copying them out of one 1.1 GB protobuf: the loaded model takes
about 0.7 GB of memory, not 2.8 GB, with the same scores (ADR 0046).

    python prompt_guard_export.py <source> <output> '<json list of texts>' <index>

<index> is the logit of the injection class (MALICIOUS_INDEX in
prompt_guard.py, which checks the scores this writes).
"""

import json
import sys
from pathlib import Path

import onnx
import torch
import transformers
from tokenizers import Tokenizer
from transformers import AutoModelForSequenceClassification

MAX_TOKENS, STRIDE = 512, 64  # as app/guardrails/prompt_guard_model.py
WEIGHTS = "model.onnx.data"  # next to model.onnx; scripts/prompt_guard.py hashes it


def main() -> None:
    source, out = Path(sys.argv[1]), Path(sys.argv[2])
    texts, malicious = json.loads(sys.argv[3]), int(sys.argv[4])
    model = AutoModelForSequenceClassification.from_pretrained(source).eval()

    sample = torch.ones((1, 8), dtype=torch.long)
    torch.onnx.export(
        model,
        (sample, torch.ones_like(sample)),
        str(out / "model.onnx"),
        input_names=["input_ids", "attention_mask"],
        output_names=["logits"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "tokens"},
            "attention_mask": {0: "batch", 1: "tokens"},
            "logits": {0: "batch"},
        },
        opset_version=17,
        dynamo=False,
    )
    exported = onnx.load(str(out / "model.onnx"))
    onnx.save_model(
        exported,
        str(out / "model.onnx"),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location=WEIGHTS,
        size_threshold=1024,
    )
    onnx.checker.check_model(str(out / "model.onnx"), full_check=True)

    tokenizer = Tokenizer.from_file(str(source / "tokenizer.json"))
    tokenizer.no_padding()
    tokenizer.enable_truncation(max_length=MAX_TOKENS, stride=STRIDE)
    scores = []
    with torch.no_grad():
        for text in texts:
            encoding = tokenizer.encode(text)
            best = 0.0
            for ids in [encoding.ids] + [o.ids for o in encoding.overflowing]:
                tensor = torch.tensor([ids])
                logits = model(
                    input_ids=tensor, attention_mask=torch.ones_like(tensor)
                ).logits
                best = max(best, float(torch.softmax(logits, dim=-1)[0, malicious]))
            scores.append(best)
    versions = {
        "torch": torch.__version__,
        "transformers": transformers.__version__,
        "onnx": onnx.__version__,
    }
    (out / "reference.json").write_text(
        json.dumps({"scores": scores, "versions": versions})
    )


if __name__ == "__main__":
    main()
